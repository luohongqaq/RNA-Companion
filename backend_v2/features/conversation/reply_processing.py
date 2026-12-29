"""回复任务在 conversation 这一侧的两个角色：从库里找活，把领到的活干完。

两者共享同一个 store，但只有执行那半需要回复服务、事件通知器和作废信号。
派发器把它们当成两个插槽用，对应 `JobSource` 和 `JobExecutor` 两个抽象。
"""

import asyncio
import logging
import time

from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Literal, TypeVar
from datetime import datetime

from shared.errors import PermanentFailure, StoredPayloadError
from shared.jobs import JOB_RUNNER_STOPPED, REPLY_LEASE, JobCandidate, JobExecutor, JobFailure, JobSource
from shared.signals import KeyedNotifier
from shared.time import BackendTime, render_message_time
from shared.tokens import TokenCounter
from shared.usage import bind_usage_character

from contracts.recall import RecallRequest
from contracts.reply import ReplyRequest
from features.reply import ReplyService

from .domain.reply_job import ClaimedReplyJob, ReplyStage
from .recall import RunRecall
from .reply_job_store import ReplyJobStore


logger = logging.getLogger("rna_companion.reply")


_StageResult = TypeVar("_StageResult")


class ReplyJobSource(JobSource[ClaimedReplyJob]):
    """从 conversation 的表里找活、领活，由任务派发循环调用。

    只实现"从哪来"；"怎么干"是同文件的 ReplyJobExecutor。

    Args:
        store: 对话的持久化入口。
    """

    def __init__(self, store: ReplyJobStore) -> None:
        """接入扫描和领取回复任务共用的仓储。"""
        self._store = store

    async def scan(self, limit: int) -> list[JobCandidate]:
        """先收回租约过期的任务，再列出可以领取的任务。

        收回放在扫描前面而不是只在启动时做：重启那一刻租约通常还没过期，
        只做一次重置会让那条任务一直卡到下次重启。每次扫描都扫一遍，
        最坏等待时间就变成租约时长。

        Args:
            limit: 最多返回几条。

        Returns:
            候选任务。
        """
        now = BackendTime.now()
        await self._store.reset_expired_reply_jobs(now)
        return await self._store.scan_reply_jobs(now, limit)

    async def claim(self, candidate: JobCandidate) -> ClaimedReplyJob | None:
        """领取一条任务。

        Args:
            candidate: 队列里拿到的钥匙。

        Returns:
            领取成功时返回执行需要的数据；领不到时返回 None。
        """
        now = BackendTime.now()
        return await self._store.claim_reply_job(candidate.job_id, now, REPLY_LEASE.deadline(now))


class ReplyJobExecutor(JobExecutor[ClaimedReplyJob]):
    """把一条任务变成一条被采用的回复，由任务派发循环调用。

    任务分四段：召回 → 组装 → 生成 → 采用。每段做完就把任务推进到下一段并留在
    执行中，不回到待领；失败时停在当前段，重试只做没做成的那一段。采用只从
    冻结输入和模型原文重放，不再调模型。召回、组装、生成都在租约下跑，期间按
    心跳续租；采用是一笔短事务，不再另开租约。等外部结果的时候手里没有写锁，
    否则整个后端会被一次模型调用冻住。

    Args:
        store: 对话回复任务与消息采用的持久化仓储。
        reply: 回复服务，负责组装冻结回复输入、生成与解析回复。
        counter: 统计一轮写进对话的 token 数；不给时回合不记账。
        run_recall: 回复组装前触发在线记忆召回的回调；不给时跳过召回阶段。
        events: 采用提交后通知等待中的 SSE 连接；不给时只靠轮询。
        invalidation: 用户追加消息或取消时的作废信号；不给时只靠心跳发现。
        timeout_seconds: 单次回复生成的预算；超时按失败收尾并进入重试。None 表示不设上限。
        on_turn_adopted: 完整回合采用之后的回调；不给时不做自动窗口交接。
    """

    def __init__(
        self,
        store: ReplyJobStore,
        reply: ReplyService,
        *,
        counter: TokenCounter | None = None,
        run_recall: RunRecall | None = None,
        events: KeyedNotifier | None = None,
        invalidation: KeyedNotifier | None = None,
        timeout_seconds: float | None = None,
        on_turn_adopted: Callable[[str], Awaitable[None]] | None = None,
        on_reply_adopted: Callable[[str], None] | None = None,
    ) -> None:
        """注入回复任务执行所需的仓储、服务与运行期协作回调。"""
        self._store = store
        self._reply = reply
        self._counter = counter
        self._run_recall_callback = run_recall
        self._events = events
        self._invalidation = invalidation
        self._timeout_seconds = timeout_seconds
        self._on_turn_adopted = on_turn_adopted
        self._on_reply_adopted = on_reply_adopted

    async def execute(self, job: ClaimedReplyJob) -> None:
        """执行一条已经领取的任务。

        从任务上的阶段开始，一路推进到采用；每段成功后把下一段写回库里再继续。

        Args:
            job: 领取时拿到的数据。
        """
        started_at = time.monotonic()
        deadline = (
            None if self._timeout_seconds is None
            else started_at + self._timeout_seconds
        )
        stage = job.stage
        logger.info(
            "reply.job_started job_id=%s turn_id=%s stage=%s attempt=%s",
            job.job_id, job.turn_id, job.stage, job.retry_count,
        )
        try:
            # 组装可能几秒，租约只有十几秒：先续一次，否则组装期间租约到期。
            if not await self._renew_lease(job):
                logger.warning("reply.lease_lost job_id=%s stage=%s", job.job_id, stage)
                return
            stage = self._read_stage(job)
            with bind_usage_character(job.character_id):
                while True:
                    next_stage = await self._run_stage(job, stage, deadline, job_started_at=started_at)
                    if next_stage is None:
                        return
                    stage = next_stage
        except Exception as exc:
            # 只有解析失败才保留原文，单独写入受领取代次保护的字段。
            await self._record_raw_output(job, self._reply.extract_raw_output(exc))
            failure = JobFailure.from_execution_error(
                exc, kind="reply", stage=stage, attempt=job.retry_count,
            )
            outcome = await self._store.fail_reply_job(
                job.job_id, job.retry_count, failure, BackendTime.now(),
            )
            # 重试期间不广播失败。终态事件和任务状态在同一事务中写入。
            if outcome.event is not None and self._events is not None:
                self._events.publish(job.conversation_id)
            if not failure.is_permanent:
                raise
            logger.warning("reply.permanent_failure job_id=%s error=%s", job.job_id, failure.error)

    @staticmethod
    def _read_stage(job: ClaimedReplyJob) -> ReplyStage:
        """读出这条任务要跑哪一段。

        Args:
            job: 领取时拿到的数据。

        Returns:
            任务上的阶段。

        Raises:
            PermanentFailure: 库里的阶段名不认识；重试也不会变好。
        """
        try:
            return ReplyStage(job.stage)
        except ValueError as exc:
            raise PermanentFailure(f"回复任务上的阶段不认识：{job.stage}") from exc

    async def _run_stage(
        self,
        job: ClaimedReplyJob,
        stage: ReplyStage,
        deadline: float | None,
        *,
        job_started_at: float,
    ) -> ReplyStage | None:
        """跑当前阶段。

        Args:
            job: 领取时拿到的数据。
            stage: 当前阶段。
            deadline: 生成的截止时刻；None 表示不设上限。
            job_started_at: 整条回复任务开始执行的单调时钟起点。

        Returns:
            下一阶段；任务换手或已经结束时返回 None。
        """
        if stage is ReplyStage.RECALL:
            return await self._run_recall(job)
        if stage is ReplyStage.PREPARE:
            return await self._run_prepare(job)
        if stage is ReplyStage.GENERATE:
            return await self._run_generate(job, deadline)
        await self._run_adopt(job, job_started_at=job_started_at)
        return None

    async def _run_recall(self, job: ClaimedReplyJob) -> ReplyStage | None:
        """跑一次召回；召回可能是一串工具调用，期间按心跳续租。

        Args:
            job: 领取时拿到的数据。

        Returns:
            下一阶段；任务换手时返回 None。
        """
        stage_started_at = time.monotonic()
        recall_id: str | None = None
        if self._run_recall_callback is not None:
            request = RecallRequest(
                conversation_id=job.conversation_id,
                turn_id=job.turn_id,
                input_version=job.expected_input_version,
                job_id=job.job_id,
                retry_count=job.retry_count,
            )
            finished, recall_result = await self._run_under_lease(
                job, self._run_recall_callback(request),
            )
            if not finished:
                logger.warning("reply.lease_lost job_id=%s stage=recall", job.job_id)
                return None
            recall_id = getattr(recall_result, "recall_id", None)
        next_stage = await self._advance(job, ReplyStage.RECALL)
        duration_ms = (time.monotonic() - stage_started_at) * 1000
        logger.info(
            "reply.stage_done job_id=%s stage=recall recall_id=%s persisted=%s duration_ms=%.0f",
            job.job_id, recall_id, next_stage is not None, duration_ms,
        )
        return next_stage

    async def _run_prepare(self, job: ClaimedReplyJob) -> ReplyStage | None:
        """读材料、组装、校验预算并冻结输入；已经冻结过就直接用。

        Args:
            job: 领取时拿到的数据。

        Returns:
            下一阶段；任务换手时返回 None。
        """
        stage_started_at = time.monotonic()
        finished, prompt = await self._run_under_lease(job, self._get_or_freeze_prompt(job))
        if not finished or prompt is None:
            logger.warning("reply.lease_lost job_id=%s stage=prepare", job.job_id)
            return None
        next_stage = await self._advance(job, ReplyStage.PREPARE)
        duration_ms = (time.monotonic() - stage_started_at) * 1000
        logger.info(
            "reply.stage_done job_id=%s stage=prepare frozen_chars=%s persisted=%s duration_ms=%.0f",
            job.job_id, len(prompt), next_stage is not None, duration_ms,
        )
        return next_stage

    async def _run_generate(
        self, job: ClaimedReplyJob, deadline: float | None,
    ) -> ReplyStage | None:
        """调模型生成，带心跳与超时；产物只有模型原文。

        Args:
            job: 领取时拿到的数据。
            deadline: 这次生成的截止时刻；None 表示不设上限。

        Returns:
            下一阶段；租约丢失时返回 None。
        """
        stage_started_at = time.monotonic()
        prompt = await self._get_or_freeze_prompt(job)
        if prompt is None:
            return None
        finished, draft = await self._run_under_lease(
            job, self._reply.produce_reply(prompt), deadline,
        )
        if not finished:
            # 租约被别人接手了：这份结果不用写，也不该继续跑。
            logger.warning("reply.lease_lost job_id=%s stage=generate", job.job_id)
            return None
        if draft.raw_output is None:
            raise StoredPayloadError("生成阶段没有留下模型原文。")
        # 原文和采用阶段一起提交，崩溃恢复时才能从已保存的原文继续。
        next_stage = await self._advance(job, ReplyStage.GENERATE, raw_output=draft.raw_output)
        duration_ms = (time.monotonic() - stage_started_at) * 1000
        logger.info(
            "reply.stage_done job_id=%s stage=generate output_chars=%s persisted=%s duration_ms=%.0f",
            job.job_id, len(draft.raw_output), next_stage is not None, duration_ms,
        )
        return next_stage

    async def _run_adopt(self, job: ClaimedReplyJob, *, job_started_at: float) -> None:
        """重放采用：从冻结输入和原文解析，量 token、采用、通知、检查交接。

        采用失败再重试时走的是同一条路：原文已经是产物，不再调模型。

        Args:
            job: 领取时拿到的数据。
            job_started_at: 整条回复任务开始执行的单调时钟起点。

        Raises:
            StoredPayloadError: 任务上缺冻结输入或模型原文。
        """
        prompt = await self._store.get_frozen_reply_input(job.job_id)
        raw = await self._store.read_raw_output(job.job_id)
        if prompt is None or raw is None:
            raise StoredPayloadError("采用阶段缺少冻结输入或模型原文。")
        draft = self._reply.parse_reply(prompt, raw)
        now = BackendTime.now()
        # 这一轮写进对话的 token 数一起落库，窗口用量以后按它累加。
        turn_tokens = await self._measure_turn(job, draft.content, now)
        adopted = await self._store.adopt_reply(
            job,
            draft.content,
            draft.pose_name,
            draft.expression_name,
            now,
            turn_tokens,
            response_ja=draft.response_ja,
        )
        total_duration_ms = (time.monotonic() - job_started_at) * 1000
        logger.info(
            "reply.adopted job_id=%s turn_id=%s reply_id=%s turn_tokens=%s persisted=%s total_duration_ms=%.0f",
            job.job_id,
            job.turn_id,
            adopted.message_id if adopted is not None else None,
            turn_tokens,
            adopted is not None,
            total_duration_ms,
        )
        # 和任务通知一样：提交之后才通知，回滚了就不会唤醒订阅者。
        if adopted is not None and self._events is not None:
            self._events.publish(job.conversation_id)
        # 通知订阅者有新回复落库（如语音合成后台预热），异常绝不影响文字回复主链路。
        if adopted is not None and self._on_reply_adopted is not None:
            try:
                self._on_reply_adopted(adopted.message_id)
            except Exception:
                logger.exception("reply.on_reply_adopted_failed message_id=%s", adopted.message_id)
        # 完整轮已落库，用更新后的窗口用量检查是否要登记摘要。
        if adopted is not None and self._on_turn_adopted is not None:
            await self._on_turn_adopted(adopted.window_id)

    async def _advance(
        self, job: ClaimedReplyJob, stage: ReplyStage, *, raw_output: str | None = None,
    ) -> ReplyStage | None:
        """把做完的阶段推进到下一段。

        Args:
            job: 领取时拿到的数据。
            stage: 刚做完的阶段。
            raw_output: 生成阶段成功时交给采用阶段的原文。

        Returns:
            下一阶段；任务换手时返回 None。
        """
        next_stage = await self._store.advance_reply_stage(
            job.job_id, job.retry_count, stage.value, BackendTime.now(), raw_output=raw_output,
        )
        return None if next_stage is None else ReplyStage(next_stage)

    async def _measure_turn(self, job: ClaimedReplyJob, reply: str, now: datetime) -> int:
        """量这一轮写进对话的 token 数。

        口径是"这一轮的用户消息 + 这条台词"，按消息协议计入每条的开销，并且带上
        下一轮历史里会有的时间前缀：窗口额度量的是历史真正占用的空间。没配计数器
        时记 0，窗口用量从 0 开始偏小。

        Args:
            job: 领取到的任务。
            reply: 这条台词。
            now: 这条台词的落库时间。

        Returns:
            这一轮的 token 数。
        """
        if self._counter is None:
            return 0
        messages = await self._store.read_turn_messages(job.turn_id)
        # 库里的角色名和模型协议不同：角色回复在协议里叫 assistant。
        pairs = tuple(
            (
                "assistant" if role == "character" else role,
                render_message_time(created_at) + content,
            )
            for role, content, created_at in messages
        )
        return self._counter.count_messages(
            (*pairs, ("assistant", render_message_time(now) + reply))
        )

    async def _record_raw_output(self, job: ClaimedReplyJob, raw: str | None) -> None:
        """失败收尾时尽力记下模型写了什么，失败只记日志。

        这条路只服务排查：任务已经要失败了，原文写不进去不该盖掉真正的失败原因。
        生成成功时原文走必写路径，见 `_run_generate`。

        Args:
            job: 领取时拿到的数据。
            raw: 模型原文；没有就什么都不写。
        """
        try:
            await self._store.record_raw_output(
                job.job_id, job.retry_count, raw, BackendTime.now(),
            )
        except Exception:
            logger.exception("reply.raw_output_failed job_id=%s", job.job_id)

    async def _renew_lease(self, job: ClaimedReplyJob) -> bool:
        """续一次租，确认这条任务还在自己手里。

        数据库抖动按"还在自己手里"处理：一次瞬断不该把跑了很久的生成取消掉。
        真被收回时，采用那一步会因为代次对不上而落空，不会写脏数据。

        Args:
            job: 领取时拿到的数据。

        Returns:
            任务是否还在自己手里。
        """
        try:
            now = BackendTime.now()
            return await self._store.renew_reply_lease(
                job.job_id, job.retry_count, now, REPLY_LEASE.deadline(now),
            )
        except Exception:
            logger.exception("reply.renew_failed job_id=%s", job.job_id)
            return True

    async def _get_or_freeze_prompt(self, job: ClaimedReplyJob) -> str | None:
        """取这次生成要用的提示词：有冻结的就用冻结的，没有就现组一份并冻上。

        Args:
            job: 领取时拿到的数据。

        Returns:
            提示词文本；任务已经不归这次执行时返回 None。

        Raises:
            InvalidStateError: 冻结的内容不是认识的格式。
            ReplyContextTooLarge: 整份输入超过配置的上限。
        """

        prompt = await self._store.get_frozen_reply_input(job.job_id)
        if prompt is not None:
            return prompt
        request = ReplyRequest(
            conversation_id=job.conversation_id,
            turn_id=job.turn_id,
            input_version=job.expected_input_version,
        )
        prompt = await self._reply.compose_prompt(request)
        written = await self._store.freeze_reply_input(
            job.job_id, job.retry_count, prompt, BackendTime.now(),
        )
        return prompt if written else None

    async def _run_under_lease(
        self, job: ClaimedReplyJob, operation: Coroutine[Any, Any, _StageResult],
        deadline: float | None = None,
    ) -> tuple[Literal[True], _StageResult] | tuple[Literal[False], None]:
        """在租约下跑一段等外部结果的工作，期间按心跳续租。

        召回是一串工具调用、生成是一次模型调用，两段都可能比租约长。等它们的时候
        同时等两件事：工作本身，和这个键的输入变化。前者先回来就返回结果；后者先
        回来就回库里续一次租——续不动说明任务已经被别人领走，取消这段工作。

        Args:
            job: 领取时拿到的数据。
            operation: 要等的那件事，用协程表示。
            deadline: 这段工作的截止时刻；None 表示不设上限。

        Returns:
            (是否跑完, 工作的结果)；租约丢失时第一项是 False。
        """
        running = asyncio.create_task(operation, name=f"reply.stage.{job.job_id}")
        # 和这段工作同时等的第二件事：这个键的输入变了就立刻醒，不用等满一个心跳。
        wake = asyncio.create_task(self._wait_for_change(job.conversation_id))
        cancel_reason = None
        try:
            while True:
                done, _ = await asyncio.wait({running, wake}, return_when=asyncio.FIRST_COMPLETED)
                if running in done:
                    return True, running.result()

                # 到预算了就不再续租：取消这段工作并抛异常，让它走失败收尾和重试。
                if deadline is not None and time.monotonic() >= deadline:
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
                    raise TimeoutError(f"超过预算 {self._timeout_seconds:.0f} 秒")

                # 被叫醒或心跳到点，都回库里确认一次：作废了就停，没作废就续租。
                if not await self._renew_lease(job):
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
                    return False, None
                wake = asyncio.create_task(self._wait_for_change(job.conversation_id))
        except asyncio.CancelledError as exc:
            # asyncio.wait 不会把外层停机信号传给独立的阶段任务。
            if exc.args == (JOB_RUNNER_STOPPED,):
                cancel_reason = JOB_RUNNER_STOPPED
            raise
        finally:
            wake.cancel()
            if not running.done():
                running.cancel(cancel_reason)
                await asyncio.gather(running, return_exceptions=True)

    async def _wait_for_change(self, serial_key: str) -> None:
        """等这个键的输入变化；没有接信号时退化成等一个心跳。

        Args:
            serial_key: 串行键，在 conversation 里是对话标识。
        """
        if self._invalidation is None:
            await asyncio.sleep(REPLY_LEASE.heartbeat)
        else:
            await self._invalidation.wait(serial_key, REPLY_LEASE.heartbeat)
