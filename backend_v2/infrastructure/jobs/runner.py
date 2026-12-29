"""管理一个任务族的候选队列、领取和执行。

主动通知直接入队，公共轮询器定时补查。停机时先拒绝通知，等待在途扫描
结束后再由应用释放数据库，避免中途取消建连操作。
"""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Generic

from shared.jobs import JOB_RUNNER_STOPPED, Job, JobCandidate, JobExecutor, JobSource

from ..polling import PollingWorker
from .pool import JobPool


logger = logging.getLogger("rna_companion.jobs")


class JobResources:
    """同一版执行器共享的资源，切换后由最后退出的任务释放。"""

    def __init__(self) -> None:
        """资源由装配方登记，任务只在执行期间持有引用。"""
        self.stack = AsyncExitStack()
        self._users = 0
        self._retired = False

    @asynccontextmanager
    async def use(self):
        """固定本次任务的资源，异常和取消时也归还。"""
        self._users += 1
        try:
            yield
        finally:
            self._users -= 1
            if self._retired and not self._users:
                await self.stack.aclose()

    async def retire(self) -> None:
        """停止分配后调用，不等待在途任务。"""
        self._retired = True
        if not self._users:
            await self.stack.aclose()


class JobRunner(Generic[Job]):
    """派发器：把任务族报上来的候选派发到执行。

    它只认识 JobSource 和 JobExecutor 两个接口，不认识任何一张表——
    表怎么读怎么写是任务族的事。内部三件事分开：队列负责"有活"的信号，
    监听协程负责取和领，消费槽负责执行。信号可以丢（满了丢、进程重启就没了），
    正确性由领取的原子更新和兜底扫描保证。

    Args:
        source: 任务来源：扫描与领取。
        executor: 执行者：把领到的任务干完。
        pool: 这个族从哪个池子领并发额度；不给时按 worker_slots 自建一个。
        queue_size: 队列上限；满了丢通知，不阻塞生产者。
        worker_slots: 自建池子时同时执行几条任务；给了 pool 就忽略。
        per_key_limit: 同一个串行键最多几条在途；默认 2，让被顶掉的旧任务
            还在收尾时，新任务已经能开工。
        polling_interval: 兜底轮询间隔，秒。
    """

    def __init__(
        self,
        source: JobSource[Job],
        executor: JobExecutor[Job],
        *,
        pool: JobPool | None = None,
        queue_size: int = 256,
        worker_slots: int = 4,
        per_key_limit: int = 2,
        polling_interval: float = 5.0,
    ) -> None:
        """准备派发队列、执行槽与定期补查候选的轮询器。"""
        self._source = source
        self._executor = executor
        self._resources: JobResources | None = None
        self._queue: asyncio.Queue[JobCandidate] = asyncio.Queue(maxsize=queue_size)
        self._pool = pool or JobPool("jobs", worker_slots)
        # 每个串行键同时有几条在途。默认 2：一条正在被作废、一条新的要立刻开工。
        self._active: dict[str, int] = {}
        self._per_key_limit = per_key_limit
        # 达到上限时被挡住的候选按串行键留最新一条，等这个键腾出位置再放回队列。
        self._deferred: dict[str, JobCandidate] = {}
        self._polling_worker = PollingWorker(
            self._scan_jobs, polling_interval=polling_interval, name="jobs.polling",
        )
        self._dispatch_task: asyncio.Task[None] | None = None
        self._running: set[asyncio.Task[None]] = set()
        self._dispatch_stopped = False

    def notify(self, candidate: JobCandidate) -> bool:
        """告诉派发器"这里可能有一条活"。

        非阻塞：队列满时丢掉这条通知并返回 False。丢掉的交给扫描补，
        因为让收消息的请求等队列，等于把队列长度变成用户可见的延迟。

        Args:
            candidate: 候选任务。

        Returns:
            通知是否进入队列；已经停下的派发器一律返回 False。
        """
        if self._dispatch_stopped:
            return False
        try:
            self._queue.put_nowait(candidate)
        except asyncio.QueueFull:
            logger.debug("jobs.notify_dropped job_id=%s", candidate.job_id)
            return False
        return True

    async def start(self) -> None:
        """启动轮询器与监听协程，立即补查上次未完成的任务。"""
        await self._polling_worker.start()
        self._dispatch_task = asyncio.create_task(self._dispatch(), name="jobs.dispatch")

    async def stop(self) -> None:
        """停止派发，取消执行中的任务，等待本轮扫描完成。

        取消不会把任务改回待领：那条任务还带着租约，停机时不做补偿写入，
        留给下次启动时由任务族的启动流程无条件收回。

        停下之后 notify 一律拒绝：队列里残留的候选只是提示，没有人消费也不会
        丢掉活——真正的状态在库里，下次启动的扫描会重新发现它们。
        """
        # 先关闭派发入口，轮询器仍可完成正在进行的查询。
        self._dispatch_stopped = True
        if self._dispatch_task is not None:
            self._dispatch_task.cancel()
            await asyncio.gather(self._dispatch_task, return_exceptions=True)
            self._dispatch_task = None

        pending = list(self._running)
        for task in pending:
            task.cancel(JOB_RUNNER_STOPPED)
        # 扫描可能正在建立数据库连接。让它走完当前操作，避免连接线程晚于事件循环退出。
        await asyncio.gather(self._polling_worker.stop(), *pending, return_exceptions=True)
        self._running.clear()

    async def _dispatch(self) -> None:
        """从队列取钥匙，领取成功就交给消费槽执行。
        """
        while not self._dispatch_stopped:
            candidate = await self._queue.get()
            try:
                # 同一个串行键上的在途数到了上限：不排队等它结束，否则队列会
                # 堆满同一个键的重复通知。
                if self._active.get(candidate.serial_key, 0) >= self._per_key_limit:
                    # 这个键已经到上限：记住最新那条，等腾出位置再补回队列。
                    # 直接丢弃的话，它要等下一次兜底扫描才开工。
                    logger.debug("jobs.serial_key_busy job_id=%s", candidate.job_id)
                    self._deferred[candidate.serial_key] = candidate
                    continue

                # 先占槽再领取：领取成功就一定会被执行，不会出现
                # "领了但排队等槽"导致租约空转。
                await self._pool.acquire()
                # 借出的槽只有一个归还点：没交出去就自己还，交出去了归 _execute。
                # 标记写在交出之后：在那之前无论怎么离开都算没交接。
                handed_off = False
                try:
                    claimed = await self._source.claim(candidate)
                    if claimed is None or self._dispatch_stopped:
                        continue

                    task = asyncio.create_task(
                        self._execute(claimed, candidate.serial_key),
                        name=f"jobs.execute.{candidate.job_id}",
                    )
                    handed_off = True
                    self._active[candidate.serial_key] = self._active.get(candidate.serial_key, 0) + 1
                    self._running.add(task)
                    task.add_done_callback(self._running.discard)
                finally:
                    if not handed_off:
                        self._pool.release()
            except Exception:
                # 领取是一次数据库调用，它失败不该带走整条派发循环：任务还在库里，
                # 下一轮兜底扫描会重新发现它。取消不算失败，它不是 Exception。
                logger.exception("jobs.dispatch_failed job_id=%s", candidate.job_id)
            finally:
                self._queue.task_done()

    def use_executor(self, resources: JobResources, executor: JobExecutor[Job] | None = None) -> None:
        """只影响随后开始的任务，队列、租约和扫描循环继续使用原实例。"""
        if executor is not None:
            self._executor = executor
        self._resources = resources

    async def _execute(self, job: Job, serial_key: str) -> None:
        """跑一条任务，结束后释放串行键和消费槽。
        """
        try:
            executor = self._executor
            if self._resources is None:
                await executor.execute(job)
            else:
                async with self._resources.use():
                    await executor.execute(job)
        except asyncio.CancelledError:
            raise
        except Exception:
            # 失败是任务族自己的事：它负责把任务标成失败或留在待重试。
            # 派发循环不能因为一条任务出错就停下来。
            logger.exception("jobs.execute_failed serial_key=%s", serial_key)
        finally:
            # 第一件事是记账：这条任务结束了，这个键还剩几条在途。
            remaining = self._active.get(serial_key, 1) - 1
            if remaining > 0:
                self._active[serial_key] = remaining
            else:
                # 归零就把键删掉，别在表里留一个 0。
                self._active.pop(serial_key, None)
            self._pool.release()
            # 第二件事是放行：低于上限说明这个键腾出了位置，把被挡住的最新候选补回去。
            if remaining < self._per_key_limit:
                deferred = self._deferred.pop(serial_key, None)
                if deferred is not None:
                    # 放回队列；队列满就丢，那一轮的兜底扫描会补上。
                    self.notify(deferred)

    async def _scan_jobs(self) -> None:
        """补查一批候选，停机时跳过新查询并丢弃在途查询的结果。"""
        if self._dispatch_stopped:
            return
        candidates = await self._source.scan(self._queue.maxsize)
        # 查询期间开始停机时，notify 会统一拒绝入队。
        for candidate in candidates:
            self.notify(candidate)
