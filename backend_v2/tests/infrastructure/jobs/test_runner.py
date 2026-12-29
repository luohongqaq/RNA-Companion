"""验证监听派发、队列背压、同键互斥和故障恢复。"""

import asyncio

from infrastructure.jobs import JobResources, JobRunner
from shared.jobs import JobCandidate, JobExecutor, JobSource
from tests.support.wait_until import wait_until


class FakeJobs(JobSource[str], JobExecutor[str]):
    """测试用的来源加执行者：一个对象同时扮演两半。

    真正的实现会拆成两个类（一个是 SQL，一个是生成），测试里没必要。

    Args:
        keys: 任务标识到串行键的映射。
        failing: 执行时抛异常的任务标识。
    """

    def __init__(self, keys, failing=()):
        self._pending = {job_id: JobCandidate(job_id, key) for job_id, key in keys.items()}
        self._failing = set(failing)
        self.claimed = []
        self.executed = []
        self.hold = None

    async def scan(self, limit):
        """列出还没被领走的候选。
        """
        return list(self._pending.values())[:limit]

    def add(self, job_id, key):
        """补一条候选；用来避开启动时那一次扫描。

        Args:
            job_id: 任务标识。
            key: 串行键。
        """
        self._pending[job_id] = JobCandidate(job_id, key)

    async def claim(self, candidate):
        """领走候选，领过或不存在时返回 None。
        """
        if self._pending.pop(candidate.job_id, None) is None:
            return None
        self.claimed.append(candidate.job_id)
        return candidate.job_id

    async def execute(self, job):
        """记下执行；settle 没放行前一直等着。
        """
        if self.hold is not None:
            await self.hold.wait()
        if job in self._failing:
            raise RuntimeError("执行失败")
        self.executed.append(job)


async def test_switch_does_not_interrupt_old_execution():
    old = FakeJobs({"first": "a"})
    old.hold = asyncio.Event()
    new = FakeJobs({})
    previous, current = JobResources(), JobResources()
    closed = asyncio.Event()
    previous.stack.callback(closed.set)
    runner = JobRunner(old, old)
    runner.use_executor(previous)
    await runner.start()
    try:
        await wait_until(lambda: previous._users == 1)
        runner.use_executor(current, new)
        await previous.retire()
        old.add("next", "b")
        runner.notify(JobCandidate("next", "b"))
        await wait_until(lambda: new.executed == ["next"])
        assert not closed.is_set()
        old.hold.set()
        await asyncio.wait_for(closed.wait(), 2)
        assert old.executed == ["first"]
    finally:
        await runner.stop()
        await current.retire()


async def test_notify_wakes_the_loop_and_executes():
    first_scan = asyncio.Event()

    class EmptySource(FakeJobs):
        async def scan(self, limit):
            first_scan.set()
            return []

    jobs = EmptySource({"job-1": "c1"})
    runner = JobRunner(jobs, jobs, polling_interval=60)
    await runner.start()
    try:
        await asyncio.wait_for(first_scan.wait(), timeout=2)
        assert runner.notify(JobCandidate("job-1", "c1")) is True
        await wait_until(lambda: jobs.executed == ["job-1"])
    finally:
        await runner.stop()


async def test_polling_recovers_after_scan_failure():
    """首次补查异常后，下一轮仍能从任务来源发现候选并执行。"""
    class FlakySource(FakeJobs):
        calls = 0

        async def scan(self, limit):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("临时读取失败")
            return await super().scan(limit)

    jobs = FlakySource({"job-1": "c1"})
    runner = JobRunner(jobs, jobs, polling_interval=0.01)
    await runner.start()
    try:
        await wait_until(lambda: jobs.executed == ["job-1"])
        assert jobs.calls >= 2
    finally:
        await runner.stop()


async def test_stop_drains_current_scan_and_discards_its_candidates():
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    class BlockingSource(FakeJobs):
        async def scan(self, limit):
            started.set()
            await release.wait()
            finished.set()
            return await super().scan(limit)

    jobs = BlockingSource({"late": "c1"})
    runner = JobRunner(jobs, jobs, polling_interval=60)
    await runner.start()
    async with asyncio.timeout(2):
        await started.wait()
        stopping = asyncio.create_task(runner.stop())
        try:
            await wait_until(lambda: runner._dispatch_stopped)
            assert not stopping.done()
            assert not runner.notify(JobCandidate("late", "c1"))
        finally:
            release.set()
            await stopping

    assert finished.is_set()
    assert jobs.claimed == []
    assert runner._queue.empty()


async def test_stop_wakes_idle_scan_without_starting_another_round():
    scanned = asyncio.Event()
    calls = []

    class IdleSource(FakeJobs):
        async def scan(self, limit):
            calls.append(limit)
            scanned.set()
            return []

    jobs = IdleSource({})
    runner = JobRunner(jobs, jobs, polling_interval=60)
    await runner.start()
    async with asyncio.timeout(2):
        await scanned.wait()
        await runner.stop()
    assert len(calls) == 1


async def test_stop_finishes_when_scan_cleanup_consumes_cancellation():
    polling_task = asyncio.get_running_loop().create_future()

    class CleaningSource(FakeJobs):
        async def scan(self, limit):
            polling_task.set_result(asyncio.current_task())
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return []

    jobs = CleaningSource({})
    runner = JobRunner(jobs, jobs, polling_interval=60)
    await runner.start()
    scanning = await asyncio.wait_for(polling_task, timeout=2)
    # 外部取消与停机重叠，即使来源吞掉取消也不能再等 60 秒或启动下一轮。
    stopping = asyncio.create_task(runner.stop())
    await wait_until(lambda: runner._dispatch_stopped)
    scanning.cancel()
    await asyncio.wait_for(stopping, timeout=2)


async def test_full_queue_drops_instead_of_blocking():
    jobs = FakeJobs({"a": "c1", "b": "c2"})
    # 没人消费队列，所以第二条通知一定放不进去。
    runner = JobRunner(jobs, jobs, queue_size=1, polling_interval=60)

    assert runner.notify(JobCandidate("a", "c1")) is True
    assert runner.notify(JobCandidate("b", "c2")) is False


async def test_same_serial_key_allows_one_overlap_then_defers_the_third():
    # 扫描关到 60 秒：第三条能在前两条结束后立刻跑，说明是补回队列，不是扫描捡到的。
    jobs = FakeJobs({"first": "c1"})
    jobs.hold = asyncio.Event()
    runner = JobRunner(jobs, jobs, queue_size=8, polling_interval=60)
    await runner.start()
    try:
        await wait_until(lambda: jobs.claimed == ["first"])

        # 同一键允许一条重叠：旧的那条正在被作废，新的这条要立刻开工。
        jobs.add("second", "c1")
        runner.notify(JobCandidate("second", "c1"))
        await wait_until(lambda: jobs.claimed == ["first", "second"])

        # 第三条到上限：被记下来，等这个键腾出位置。
        jobs.add("third", "c1")
        runner.notify(JobCandidate("third", "c1"))
        # 等"被记下来"这个状态出现，而不是等一个固定时长。
        await wait_until(lambda: "c1" in runner._deferred)
        assert jobs.claimed == ["first", "second"]

        jobs.hold.set()
        await wait_until(lambda: sorted(jobs.executed) == ["first", "second", "third"])
    finally:
        await runner.stop()


async def test_stale_candidate_releases_the_slot():
    jobs = FakeJobs({"stale": "c1", "fresh": "c2"})
    # 模拟另一个执行者已经把它领走：claim 会返回 None。
    await jobs.claim(JobCandidate("stale", "c1"))

    runner = JobRunner(jobs, jobs, worker_slots=1, polling_interval=60)
    await runner.start()
    try:
        runner.notify(JobCandidate("stale", "c1"))
        runner.notify(JobCandidate("fresh", "c2"))

        # 只有一条消费槽：领失败那条如果没把槽还回来，后面这条永远跑不了。
        await wait_until(lambda: jobs.executed == ["fresh"])
    finally:
        await runner.stop()


async def test_scan_recovers_dropped_notifications():
    jobs = FakeJobs({"a": "c1", "b": "c2"})
    runner = JobRunner(jobs, jobs, queue_size=1, polling_interval=0.05)
    await runner.start()
    try:
        runner.notify(JobCandidate("a", "c1"))
        runner.notify(JobCandidate("b", "c2"))   # 可能被丢，扫描会补
        await wait_until(lambda: sorted(jobs.executed) == ["a", "b"])
    finally:
        await runner.stop()


async def test_failure_does_not_stop_the_loop():
    jobs = FakeJobs({"bad": "c1", "good": "c2"}, failing={"bad"})
    runner = JobRunner(jobs, jobs, polling_interval=60)
    await runner.start()
    try:
        runner.notify(JobCandidate("bad", "c1"))
        runner.notify(JobCandidate("good", "c2"))
        await wait_until(lambda: jobs.executed == ["good"])
    finally:
        await runner.stop()


class FlakyClaimJobs(FakeJobs):
    """第一次领取抛异常，之后正常。

    模拟领取时的数据库抖动：不是"领不到"（那返回 None），是"领取本身炸了"。

    Args:
        keys: 任务标识到串行键的映射。
    """

    def __init__(self, keys):
        super().__init__(keys)
        self.fail_next_claim = True

    async def claim(self, candidate):
        """第一次领取抛异常。
        """
        if self.fail_next_claim:
            self.fail_next_claim = False
            raise RuntimeError("领取失败")
        return await super().claim(candidate)


async def test_claim_failure_keeps_the_loop_and_the_slot():
    jobs = FlakyClaimJobs({})
    runner = JobRunner(jobs, jobs, worker_slots=1, polling_interval=60)
    await runner.start()
    try:
        # 启动时那次扫描是空的，这两条只从队列来。
        jobs.add("first", "c1")
        jobs.add("second", "c2")
        runner.notify(JobCandidate("first", "c1"))
        runner.notify(JobCandidate("second", "c2"))

        # 只有一条消费槽：第一次领取抛异常时如果没把槽还回来，后面这条永远跑不了。
        await wait_until(lambda: jobs.executed)

        # 循环还活着：异常之后补进来的候选照样能执行。
        jobs.add("third", "c3")
        runner.notify(JobCandidate("third", "c3"))
        await wait_until(lambda: "third" in jobs.executed)
    finally:
        await runner.stop()


async def test_notify_after_stop_is_refused():
    jobs = FakeJobs({"a": "c1"})
    runner = JobRunner(jobs, jobs, polling_interval=60)
    await runner.start()
    await runner.stop()

    assert runner.notify(JobCandidate("a", "c1")) is False
    assert jobs.claimed == []


async def test_stop_is_idempotent():
    jobs = FakeJobs({"a": "c1"})
    runner = JobRunner(jobs, jobs, polling_interval=60)
    await runner.start()
    await runner.stop()
    await runner.stop()

    assert jobs.executed == []
