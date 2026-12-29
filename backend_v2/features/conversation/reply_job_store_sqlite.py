"""为对话模块的回复任务开启 SQLite 会话及事务。

执行器与消息服务通过此实现读写回复任务。事务脚本使用仓储提供的会话，
任务变更和相应事件一起提交，进程内通知由调用方在提交后发送。
"""

from datetime import datetime

from infrastructure.sqlite import SQLiteDatabase
from shared.jobs import JobCandidate, JobFailure

from contracts.conversation import ConversationEvent, ReplyStatusView
from .domain.reply_job import AdoptedReply, ClaimedReplyJob, ReplyFailure
from .reply_job_store import ReplyJobStore
from .store.reply.adopt_reply import ReplyAdoption
from .store.reply.advance_reply_stage import ReplyJobAdvancement
from .store.reply.cancel_reply import ReplyCancellation
from .store.reply.claim_reply_job import ReplyJobClaiming
from .store.reply.fail_reply_job import ReplyJobFailure
from .store.reply.freeze_reply_input import FrozenInputLoading, ReplyInputFreezing
from .store.reply.read_raw_output import RawOutputLoading
from .store.reply.reclaim_reply_jobs import ReplyJobReclaiming
from .store.reply.record_raw_output import RawOutputRecording
from .store.reply.renew_reply_lease import ReplyJobLeaseRenewal
from .store.reply.reset_reply_jobs import ReplyJobResetting
from .store.reply.read_reply_status import ReplyStatusReading
from .store.reply.retry_reply import ReplyRetry
from .store.reply.scan_reply_jobs import ReplyJobScanning
from .store.reply.turn_messages import TurnMessagesReading


class SQLiteReplyJobStore(ReplyJobStore):
    """为对话模块的回复任务开启 SQLite 会话及事务。"""

    def __init__(self, database: SQLiteDatabase) -> None:
        """绑定已经打开的业务库。

        Args:
            database: 应用启动时打开的 SQLite。
        """
        self._database = database

    async def scan_reply_jobs(self, now: datetime, limit: int) -> list[JobCandidate]:
        """列出当前可以领取的回复任务。

        只读：扫描会被定时调用，不该占写锁。

        Args:
            now: 当前时间。
            limit: 最多返回几条。

        Returns:
            候选任务，串行键是对话标识。
        """
        async with self._database.db_session() as session:
            return await ReplyJobScanning(session).run(now, limit)

    async def claim_reply_job(
        self, job_id: str, now: datetime, lease_until: datetime,
    ) -> ClaimedReplyJob | None:
        """领取一条回复任务。

        Args:
            job_id: 任务标识。
            now: 领取时间。
            lease_until: 租约到期时间。

        Returns:
            领取成功时返回执行需要的数据；领不到时返回 None。
        """
        async with self._database.transaction() as session:
            return await ReplyJobClaiming(session).run(job_id, now, lease_until)

    async def reset_expired_reply_jobs(self, now: datetime) -> int:
        """把租约过期的任务收回待领。

        Args:
            now: 当前时间。

        Returns:
            收回了多少条。
        """
        async with self._database.transaction() as session:
            return await ReplyJobResetting(session).run(now)

    async def renew_reply_lease(
        self, job_id: str, retry_count: int, now: datetime, lease_until: datetime,
    ) -> bool:
        """给一条正在执行的任务续租。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            now: 当前时间。
            lease_until: 新的租约到期时间。

        Returns:
            是否续成功；任务已被别人接管时返回 False。
        """
        async with self._database.transaction() as session:
            return await ReplyJobLeaseRenewal(session).run(job_id, retry_count, now, lease_until)

    async def adopt_reply(
        self,
        claimed: ClaimedReplyJob,
        content: str,
        pose_name: str | None,
        expression_name: str | None,
        now: datetime,
        turn_tokens: int = 0,
        *,
        response_ja: str | None = None,
    ) -> AdoptedReply | None:
        """采用一条回复：写消息、结束回合、收尾任务、写事件。

        Args:
            claimed: 领取时拿到的数据，含两个代次。
            content: 回复正文。
            pose_name: 模型选的姿势名；没有可用选项时为 None。
            expression_name: 模型选的表情名；没有可用选项时为 None。
            now: 采用时间。
            turn_tokens: 这一轮写进对话的 token 数，窗口用量按它累加。
            response_ja: 可选的日语配音台词。

        Returns:
            被采用的结果；任务已被接管或输入已变化时返回 None。
        """
        async with self._database.transaction() as session:
            return await ReplyAdoption(session).run(
                claimed,
                content,
                pose_name,
                expression_name,
                now,
                turn_tokens,
                response_ja=response_ja,
            )

    async def fail_reply_job(
        self, job_id: str, retry_count: int, failure: JobFailure, now: datetime,
    ) -> ReplyFailure:
        """收尾一次执行失败：还会重试就放回待领，到上限才转终态。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            failure: 失败信息。
            now: 失败时间。

        Returns:
            收尾结果；任务已被接管时两项都是"没有"。
        """
        async with self._database.transaction() as session:
            return await ReplyJobFailure(session).run(
                job_id, retry_count, failure, now,
            )

    async def retry_reply(self, conversation_id: str, now: datetime, job_id: str | None = None) -> str | None:
        """重开当前失败或取消的回复。

        Args:
            conversation_id: 对话标识。
            now: 重试时间。
            job_id: 可选的目标任务。

        Returns:
            被放回的任务标识；没有可重试的任务时返回 None。
        """
        async with self._database.transaction() as session:
            return await ReplyRetry(session).run(conversation_id, now, job_id)

    async def read_reply_status(self, conversation_id: str, now: datetime) -> ReplyStatusView:
        """用只读会话读取当前回复。"""
        async with self._database.db_session() as session:
            return await ReplyStatusReading(session).run(conversation_id, now)

    async def cancel_reply(self, conversation_id: str, now: datetime, job_id: str | None = None) -> ConversationEvent | None:
        """取消当前回合还没落地的回复，并写一条事件。

        Args:
            conversation_id: 对话标识。
            now: 取消时间。
            job_id: 可选的目标任务。

        Returns:
            写下的事件；没有可取消的任务时返回 None。
        """
        async with self._database.transaction() as session:
            return await ReplyCancellation(session).run(conversation_id, now, job_id)

    async def advance_reply_stage(
        self, job_id: str, retry_count: int, stage: str, now: datetime,
        *, raw_output: str | None = None,
    ) -> str | None:
        """把一条任务推进到下一阶段。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            stage: 刚做完的阶段。
            now: 推进时间。
            raw_output: 生成阶段必须随阶段一起提交的原文，其他阶段留空。

        Returns:
            下一阶段；任务已经不归这次执行时为 None。
        """
        async with self._database.transaction() as session:
            return await ReplyJobAdvancement(session).run(
                job_id, retry_count, stage, now, raw_output=raw_output,
            )

    async def freeze_reply_input(
        self, job_id: str, retry_count: int, payload: str, now: datetime,
    ) -> bool:
        """把一次生成要用的输入冻结到任务上。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            payload: 冻结内容本身。
            now: 写入时间。

        Returns:
            写成功或已经冻结过同样内容时为 True；任务已经不归这次执行时为 False。
        """

        async with self._database.transaction() as session:
            return await ReplyInputFreezing(session).run(job_id, retry_count, payload, now)

    async def get_frozen_reply_input(self, job_id: str) -> str | None:
        """读回一条任务上冻结的输入。

        Args:
            job_id: 任务标识。

        Returns:
            冻结内容；还没冻结过时为 None。
        """

        async with self._database.db_session() as session:
            return await FrozenInputLoading(session).run(job_id)

    async def record_raw_output(
        self, job_id: str, retry_count: int, raw: str | None, now: datetime,
    ) -> None:
        """把模型返回的原文记在当前领取代次上。

        Args:
            job_id: 任务标识。
            retry_count: 领取时拿到的领取代次。
            raw: 模型返回的原文；没有时跳过。
            now: 写入时间。
        """

        async with self._database.transaction() as session:
            await RawOutputRecording(session).run(job_id, retry_count, raw, now)

    async def read_raw_output(self, job_id: str) -> str | None:
        """读回一条任务上记下的模型原文。

        Args:
            job_id: 任务标识。

        Returns:
            模型原文；还没写过时为 None。
        """
        async with self._database.db_session() as session:
            return await RawOutputLoading(session).run(job_id)

    async def reclaim_running_reply_jobs(self, now: datetime) -> int:
        """收回所有执行中的任务。

        调用方必须保证此刻没有别的执行者（例如刚拿到数据目录独占锁）。

        Args:
            now: 当前时间。

        Returns:
            收回了多少条。
        """
        async with self._database.transaction() as session:
            return await ReplyJobReclaiming(session).run(now)

    async def read_turn_messages(self, turn_id: str) -> tuple[tuple[str, str, datetime], ...]:
        """读一个回合里已经写进对话的消息。

        Args:
            turn_id: 回合标识。

        Returns:
            (角色, 正文, 落库时间) 序列，按写入顺序。
        """
        async with self._database.db_session() as session:
            return await TurnMessagesReading(session).run(turn_id)
