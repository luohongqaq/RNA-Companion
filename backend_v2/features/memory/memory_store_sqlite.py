"""为记忆任务、登记记录与正式日记开启 SQLite 会话及事务。

派发器用只读会话扫描候选，写入一律走写事务。登记、领取、阶段推进、
失败收尾和重开都复用同一套脚本，事务边界在这里，业务规则在 domain。
"""

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any


from contracts.memory import (
    DailyMemoryDetail, DailyMemoryListItem, EventCardMemoryDetail,
    EventCardMemoryListItem, DateFilterKind, MemoryDocumentKind,
    MemorySnapshotCoverage, MemorySnapshotVersion,
    SnapshotCleanupResult, TopicDayBlockMatch,
    TopicMemoryDetail, TopicMemoryListItem, TopicOverview,
    UserProfileCategory, UserProfileDetail, UserProfileListItem,
    WindowMemoryState,
)
from infrastructure.sqlite import SQLiteDatabase
from shared.jobs import BACKGROUND_LEASE, JobCandidate, JobFailure
from shared.time import BackendTime

from .domain.daily.document import PublishedDaily
from .domain.event.card import CardState, PublishedEventCard
from .domain.event.delta import EventDelta
from .domain.job import ClaimedMemoryJob, MemoryTask, MemoryTaskKind, StageCommitResult
from .domain.job_progress import MemoryJobProgress
from .domain.llm_progress import LlmSample
from .domain.retrieval import SnapshotIndexVersions
from .domain.event.retention import EventCardCoolingResult
from .domain.profile.review import PublishedUserProfile
from .domain.registration import MemoryChain, MemoryRegistration, RegistrationStatus
from .domain.topic.generation import PublishedTopic
from .domain.event.retrieval import StoredEventCardRecord
from .memory_store import MemoryStore
from .store.index_version_reader import IndexVersionReader
from .store.daily.list_dailies import DailyMemoryListing
from .store.daily.read_daily_detail import DailyMemoryDetailReading
from .store.daily.read_published_daily import PublishedDailyReading
from .store.event.list_indexable_cards import IndexableEventCardListing
from .store.event.read_cards_by_ids import EventCardReading
from .store.event.read_deltas_by_ids import EventDeltaReading
from .store.event.read_same_day_cards import SameDayEventCardsReading
from .store.topic.list_indexable_topics import IndexableTopicListing
from .store.topic.list_topics import TopicMemoryListing
from .store.topic.read_topic_detail import TopicMemoryDetailReading
from .store.topic.read_topics_by_ids import TopicReading
from .store.job.append_memory_usage import MemoryUsageAppending
from .store.job.claim_memory_job import MemoryJobClaiming
from .store.job.complete_memory_stage import MemoryStageCompletion
from .store.job.fail_memory_job import MemoryJobFailure
from .store.job.read_pending_windows import PendingWindowReading
from .store.profile.read_active_user_profiles import ActiveUserProfilesReading
from .store.registration.read_registered_windows import RegisteredWindowReading
from .store.registration.register_window_tasks import WindowTaskRegistration
from .store.topic.register_topic_job import TopicTaskRegistration
from .store.topic.read_window_completion import WindowTopicCompletionReading
from .store.job.reserve_index_revisions import IndexRevisionReservation
from .store.job.renew_memory_lease import MemoryLeaseRenewal
from .store.job.reopen_memory_job import MemoryJobReopening
from .store.job.read_window_status import WindowStatusReading
from .store.job.retry_window_jobs import WindowJobRetrying
from .store.job.memory_job_resetter import MemoryJobResetter
from .store.job.scan_memory_jobs import MemoryJobScanning
from .store.retention import (
    EventCardCooling,
    ExpiredEventCardListing,
    RetentionCharacterListing,
)
from .store.snapshot.cleanup_snapshot_history import SnapshotHistoryCleanup
from .store.snapshot.list_snapshot_characters import SnapshotCharacterListing
from .store.snapshot.list_snapshot_dailies import SnapshotDailyListing
from .store.snapshot.list_snapshot_daily_details import SnapshotDailyDetailListing
from .store.snapshot.list_snapshot_event_cards import SnapshotEventCardListing
from .store.snapshot.list_snapshot_user_profiles import SnapshotUserProfileListing
from .store.snapshot.list_snapshot_topic_overviews import SnapshotTopicOverviewListing
from .store.snapshot.list_snapshot_topics import SnapshotTopicListing
from .store.snapshot.read_snapshot_coverage import SnapshotCoverageReading
from .store.snapshot.read_snapshot_daily import SnapshotDailyDetailReading
from .store.snapshot.read_snapshot_daily_by_date import SnapshotDailyByDateReading
from .store.snapshot.read_snapshot_event_card import SnapshotEventCardDetailReading
from .store.snapshot.read_snapshot_user_profile import SnapshotUserProfileDetailReading
from .store.snapshot.read_snapshot_topic import SnapshotTopicDetailReading
from .store.snapshot.search_snapshot_dailies import SnapshotDailySearching
from .store.snapshot.search_snapshot_event_cards import SnapshotEventCardSearching
from .store.snapshot.search_snapshot_topic_day_blocks import SnapshotTopicDayBlockSearching
from .store.snapshot.snapshot_reader import SnapshotReader


class SQLiteMemoryStore(MemoryStore):
    """记忆任务与登记记录的 SQLite 实现。

    Args:
        database: 应用启动时打开的 SQLite。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        """绑定管理记忆查询和写事务的业务库。

        Args:
            database: 已打开的业务数据库。
        """
        self._database = database

    async def reserve_index_revisions(self, job_id: str, attempt: int) -> MemoryJobProgress | None:
        """在同一写事务内登记随机版本号并保存本次候选的版本清单。"""
        async with self._database.transaction() as session:
            return await IndexRevisionReservation(session).run(job_id, attempt)

    async def read_event_versions(
        self, character_id: str, state: CardState, pools: Sequence[str],
    ) -> tuple[str, ...]:
        """按角色及事件卡状态与冷热池读取正式版本键。

        Args:
            character_id: 事件卡所属角色。
            state: 本次检索的事件卡状态。
            pools: 允许参与召回的记忆池。

        Returns:
            向量检索允许命中的事件卡版本键。
        """
        async with self._database.db_session() as session:
            return await IndexVersionReader(session).events(character_id, state, pools)

    async def read_topic_versions(
        self, character_id: str, pools: Sequence[str],
    ) -> tuple[str, ...]:
        """按角色及主题冷热池读取正式版本键。

        Args:
            character_id: 主题所属角色。
            pools: 允许参与召回的记忆池。

        Returns:
            向量检索允许命中的主题版本键。
        """
        async with self._database.db_session() as session:
            return await IndexVersionReader(session).topics(character_id, pools)

    async def read_pending_daily_windows(self, job_id: str) -> tuple[str, ...]:
        """在生成取材时读取同日未发布窗口，返回后释放读会话。

        Args:
            job_id: 当前日记任务标识。

        Returns:
            截至当前任务需要取材的窗口标识，按封存顺序排列。
        """
        async with self._database.db_session() as session:
            return await PendingWindowReading(session).run(
                job_id, MemoryTaskKind.CREATE_DAILY, MemoryChain.DAILY,
            )

    async def read_pending_event_windows(self, job_id: str) -> tuple[str, ...]:
        """在事件取材时读取同获知日未完成窗口，返回后释放读会话。

        Args:
            job_id: 当前事件任务标识。

        Returns:
            截至当前任务需要取材的窗口标识，按封存顺序排列。
        """
        async with self._database.db_session() as session:
            return await PendingWindowReading(session).run(
                job_id, MemoryTaskKind.EXTRACT_EVENTS, MemoryChain.EVENT,
            )

    async def read_pending_user_profile_windows(self, job_id: str) -> tuple[str, ...]:
        """为画像提取读取尚未覆盖的封存窗口。

        Args:
            job_id: 本次领取的画像任务标识。

        Returns:
            同角色截至当前任务的未完成窗口，按封存顺序排列。
        """
        async with self._database.db_session() as session:
            return await PendingWindowReading(session).run(
                job_id, MemoryTaskKind.EXTRACT_PROFILE, MemoryChain.PROFILE,
            )

    async def read_active_user_profiles(
        self,
        character_id: str,
        *,
        categories: Sequence[UserProfileCategory] | None = None,
    ) -> tuple[PublishedUserProfile, ...]:
        """在同一只读会话内读取指定角色全部（或指定栏目下）有效用户画像及版本号。

        Args:
            character_id: 所属角色标识。
            categories: 可选限定的栏目序列；省略时读取全部 7 个栏目。

        Returns:
            通过指纹核对的有效画像元组；零画像时返回空元组。
        """
        async with self._database.db_session() as session:
            return await ActiveUserProfilesReading(session).run(character_id, categories=categories)

    async def read_same_day_event_cards(
        self, character_id: str, acquire_date: date,
    ) -> tuple[PublishedEventCard, ...]:
        """按角色和获知日读取同日已发布的正式事件卡。

        Args:
            character_id: 事件所属角色标识。
            acquire_date: 事件获知日。

        Returns:
            通过指纹核对的正式事件卡元组。
        """
        async with self._database.db_session() as session:
            return await SameDayEventCardsReading(session).run(character_id, acquire_date)

    async def read_event_cards_by_ids(
        self, character_id: str, card_ids: Sequence[str],
    ) -> dict[str, StoredEventCardRecord]:
        """按卡片标识批量回表核对正式事件卡的当前版本与状态。

        Args:
            character_id: 事件所属角色标识。
            card_ids: 待核对的事件卡标识列表。

        Returns:
            以 card_id 为键的正式事件卡记录映射。
        """
        async with self._database.db_session() as session:
            return await EventCardReading(session).run(character_id, card_ids)

    async def read_topics_by_ids(
        self, character_id: str, topic_ids: Sequence[str],
    ) -> dict[str, PublishedTopic]:
        """按主题标识批量回表核对正式主题的当前版本与正文。

        Args:
            character_id: 主题所属角色标识。
            topic_ids: 待读取的主题标识列表。

        Returns:
            以 topic_id 为键的正式主题映射。
        """
        async with self._database.db_session() as session:
            return await TopicReading(session).run(character_id, topic_ids)

    async def read_event_deltas_by_ids(
        self, character_id: str, delta_ids: Sequence[str],
    ) -> tuple[EventDelta, ...]:
        """按增量标识批量读取事件增量详情。

        Args:
            character_id: 增量所属角色标识。
            delta_ids: 领取阶段固定的增量标识清单。

        Returns:
            按创建时间排序的事件增量元组。
        """
        async with self._database.db_session() as session:
            return await EventDeltaReading(session).run(character_id, delta_ids)

    async def read_published_daily(
        self, character_id: str, memory_date: date,
    ) -> PublishedDaily | None:
        """在同一次查询中取得日记当前版本和对应正文。

        Args:
            character_id: 日记所属角色的标识。
            memory_date: 日记归属日，省略时保留整窗完整轮。

        Returns:
            正文及其当前版本标识和指纹，尚未发布时返回 None。

        Raises:
            StoredPayloadError: 当前版本缺失或底稿未通过一致性校验。
        """
        async with self._database.db_session() as session:
            return await PublishedDailyReading(session).run(character_id, memory_date)

    async def read_registered_windows(
        self, chain: MemoryChain, window_ids: Sequence[str],
    ) -> set[str]:
        """查这些窗口里哪些已经在该链登记过。

        Args:
            chain: 登记链。
            window_ids: 本页窗口标识。

        Returns:
            已经登记过的窗口标识。
        """
        async with self._database.db_session() as session:
            return await RegisteredWindowReading(session).run(chain, window_ids)

    async def is_window_topic_complete(self, window_id: str) -> bool:
        """在同一读会话中检查事件覆盖和主题结算。

        Args:
            window_id: 封存窗口标识。

        Returns:
            是否已完成本窗口的主题处理。
        """
        async with self._database.db_session() as session:
            return await WindowTopicCompletionReading(session).run(window_id)

    async def list_characters_with_pending_event_deltas(self) -> tuple[str, ...]:
        """列出存在待结算事件增量的角色，返回后释放读会话。

        Returns:
            按角色标识升序排列的角色元组。
        """
        async with self._database.db_session() as session:
            return await TopicTaskRegistration(session).list_pending_characters()

    async def register_topic_job(self, character_id: str) -> str | None:
        """在写事务内检查触发来源并登记角色的主题任务。

        Args:
            character_id: 所属角色标识。

        Returns:
            新创建的任务标识；无需登记或无可选增量时返回 None。
        """
        async with self._database.transaction() as session:
            return await TopicTaskRegistration(session).run(character_id, BackendTime.now())

    async def register_window_tasks(
        self, registration: MemoryRegistration, tasks: Sequence[MemoryTask],
    ) -> RegistrationStatus:
        """登记一窗一链的任务与登记行。

        Args:
            registration: 登记记录。
            tasks: 要产出的任务；可以为空。

        Returns:
            新登记返回 CREATED，重复登记返回 EXISTS，非日记目标被占用时返回 BUSY。

        Raises:
            IntegrityError: 这一批任务和库里的数据撞了唯一约束，例如同一窗写了两条
                去重键相同的任务。调用方按单窗失败处理，下一轮重试。
        """

        async with self._database.transaction() as session:
            return await WindowTaskRegistration(session).run(
                registration, tasks, BackendTime.now(),
            )

    async def scan_memory_jobs(
        self, kinds: frozenset[MemoryTaskKind], limit: int,
    ) -> list[JobCandidate]:
        """列出所有启用类型中可以领取的任务。

        Args:
            kinds: 已启用的任务类型。
            limit: 最多返回几条。

        Returns:
            候选任务及其串行键。
        """
        async with self._database.db_session() as session:
            return await MemoryJobScanning(session).run(kinds, BackendTime.now(), limit)

    async def claim_memory_job(
        self, job_id: str, kinds: frozenset[MemoryTaskKind],
    ) -> ClaimedMemoryJob | None:
        """领取一条任务并盖上租约。

        Args:
            job_id: 任务标识。
            kinds: 本次派发允许领取的任务类型。

        Returns:
            执行需要的数据；领不到时返回 None。
        """
        async with self._database.transaction() as session:
            return await MemoryJobClaiming(session).run(
                job_id, kinds, BackendTime.now(), BACKGROUND_LEASE,
            )

    async def renew_memory_lease(self, job_id: str, attempt: int) -> bool:
        """给正在执行的任务续租。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。

        Returns:
            还在这次领取名下时为 True。
        """
        async with self._database.transaction() as session:
            return await MemoryLeaseRenewal(session).run(
                job_id, attempt, BackendTime.now(), BACKGROUND_LEASE,
            )

    async def complete_memory_stage(
        self, job_id: str, attempt: int, progress: MemoryJobProgress,
    ) -> StageCommitResult:
        """保存本阶段产物并推进到下一阶段。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。
            progress: 完整替换本阶段的业务进度，保留独立追加的用量。

        Returns:
            提交成功、领取失效或来源变化。来源变化时任务已重新待领。
        """
        async with self._database.transaction() as session:
            return await MemoryStageCompletion(session).run(
                job_id, attempt, progress, BackendTime.now(),
            )

    async def fail_memory_job(
        self, job_id: str, attempt: int, failure: JobFailure,
    ) -> bool:
        """收尾一次失败。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。
            failure: 含重试分类的失败记录。

        Returns:
            是否还会重试。
        """
        async with self._database.transaction() as session:
            return await MemoryJobFailure(session).run(
                job_id, attempt, failure, BackendTime.now(),
            )

    async def save_llm_feedback(self, job_id: str, attempt: int, sample: LlmSample) -> bool:
        """按领取代次保存反馈，写事务结束后才允许下一次模型调用。"""
        async with self._database.transaction() as session:
            return await MemoryUsageAppending(session).run(job_id, attempt, None, BackendTime.now(), sample)

    async def append_memory_usage(
        self, job_id: str, attempt: int, usage: Mapping[str, Any], sample: LlmSample | None = None,
    ) -> bool:
        """追加一次模型调用的用量。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。
            usage: 用量字段。
            sample: 与用量一同保存的模型响应快照。

        Returns:
            写入或已经记过时为 True。
        """
        async with self._database.transaction() as session:
            return await MemoryUsageAppending(session).run(
                job_id, attempt, usage, BackendTime.now(), sample,
            )

    async def read_window_status(self, window_id: str, kinds: frozenset[MemoryTaskKind]) -> WindowMemoryState:
        """在同一读会话内汇总已启用链的进度。

        Args:
            window_id: 已封存的来源窗口。
            kinds: 当前派发器实际启用的任务类型。

        Returns:
            窗口整体生产状态，已被后窗补写的任务按完成处理。
        """
        async with self._database.db_session() as session:
            return await WindowStatusReading(session).run(window_id, kinds)

    async def retry_failed_window(self, window_id: str, kinds: frozenset[MemoryTaskKind]) -> list[JobCandidate]:
        """在同一写事务内筛选和重开任务，防止重复点击或并发补写。"""
        async with self._database.transaction() as session:
            return await WindowJobRetrying(session).run(window_id, kinds)

    async def reopen_memory_job(self, job_id: str, reason: str) -> bool:
        """把一条失败的任务重新开放为待领。

        Args:
            job_id: 任务标识。
            reason: 重开原因。

        Returns:
            是否重开。
        """
        async with self._database.transaction() as session:
            return await MemoryJobReopening(session).run(
                job_id, reason, BackendTime.now(),
            )

    async def reset_expired_memory_jobs(self) -> int:
        """把租约过期的任务收回待领。

        Returns:
            收回了多少条。
        """
        async with self._database.transaction() as session:
            return await MemoryJobResetter(session).expired(BackendTime.now())

    async def reset_interrupted_memory_jobs(self) -> int:
        """把上次进程停下时还在执行的任务收回待领。

        Returns:
            收回了多少条。
        """
        async with self._database.transaction() as session:
            return await MemoryJobResetter(session).interrupted(BackendTime.now())

    async def list_daily_memories(
        self,
        character_id: str,
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
    ) -> tuple[tuple[DailyMemoryListItem, ...], bool]:
        """按归属日期从晚到早分页列出角色的正式日记。

        Args:
            character_id: 所属角色标识。
            limit: 本页最多返回的日记数。
            cursor: 上一页末条 `(memory_date, document_id)`。

        Returns:
            `(本页日记摘要元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await DailyMemoryListing(session).run(character_id, limit, cursor=cursor)

    async def list_topic_memories(
        self,
        character_id: str,
        limit: int,
        *,
        cursor: tuple[datetime, str] | None = None,
    ) -> tuple[tuple[TopicMemoryListItem, ...], bool]:
        """按更新时间从新到旧分页列出角色的正式主题。

        Args:
            character_id: 所属角色标识。
            limit: 本页最多返回的主题数。
            cursor: 上一页末条 `(updated_at, topic_id)`。

        Returns:
            `(本页主题摘要元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await TopicMemoryListing(session).run(character_id, limit, cursor=cursor)

    async def read_daily_memory_detail(self, character_id: str, document_id: str) -> DailyMemoryDetail:
        """读取指定角色下某篇正式日记的公开详情。

        Args:
            character_id: 所属角色标识。
            document_id: 正式日记标识。

        Returns:
            已通过指纹校验并过滤内部证据的日记详情。
        """
        async with self._database.db_session() as session:
            return await DailyMemoryDetailReading(session).run(character_id, document_id)

    async def read_topic_memory_detail(self, character_id: str, document_id: str) -> TopicMemoryDetail:
        """读取指定角色下某个正式主题的公开详情。

        Args:
            character_id: 所属角色标识。
            document_id: 正式主题标识。

        Returns:
            已通过指纹校验并过滤内部证据的主题详情。
        """
        async with self._database.db_session() as session:
            return await TopicMemoryDetailReading(session).run(character_id, document_id)

    async def read_memory_revision(
        self, character_id: str, kind: MemoryDocumentKind, document_id: str,
    ) -> int:
        """读取指定角色下某篇正式记忆的当前版本号。

        Args:
            character_id: 所属角色标识。
            kind: 文档类型（daily 或 topic）。
            document_id: 正式文档标识。

        Returns:
            当前正式版本号。
        """
        async with self._database.db_session() as session:
            if kind is MemoryDocumentKind.DAILY:
                return await DailyMemoryDetailReading(session).read_revision(character_id, document_id)
            return await TopicMemoryDetailReading(session).read_revision(character_id, document_id)

    async def list_indexable_event_cards(
        self, character_id: str | None = None,
    ) -> tuple[PublishedEventCard, ...]:
        """读取可用于向量索引重建的正式事件卡。

        Args:
            character_id: 指定角色时仅读取该角色，省略时读取全库。

        Returns:
            已核对内容指纹的未废弃正式事件卡元组。
        """
        async with self._database.db_session() as session:
            return await IndexableEventCardListing(session).run(character_id)

    async def list_indexable_topics(
        self, character_id: str | None = None,
    ) -> tuple[PublishedTopic, ...]:
        """读取可用于向量索引重建的正式主题。

        Args:
            character_id: 指定角色时仅读取该角色，省略时读取全库。

        Returns:
            已核对内容指纹的正式主题元组。
        """
        async with self._database.db_session() as session:
            return await IndexableTopicListing(session).run(character_id)

    async def read_snapshot_index_versions(
        self, character_id: str, snapshot_version: int,
    ) -> SnapshotIndexVersions:
        """在同一读会话内读取两路版本键，向量查询前释放会话。

        Args:
            character_id: 本轮角色。
            snapshot_version: 已固定的目录版本。

        Returns:
            独立事件卡与正式主题的可见版本键。
        """
        async with self._database.db_session() as session:
            return await SnapshotReader(session).read_index_versions(character_id, snapshot_version)

    async def read_snapshot_version(self, character_id: str) -> MemorySnapshotVersion:
        """读取角色当前目录快照版本与最早可读下限，空角色返回版本 0。

        Args:
            character_id: 所属角色标识。

        Returns:
            角色的目录版本水位与最早可读下限。
        """
        async with self._database.db_session() as session:
            return await SnapshotReader(session).read_version(character_id)

    async def list_snapshot_dailies(
        self,
        character_id: str,
        snapshot_version: int,
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[tuple[DailyMemoryListItem, ...], bool]:
        """在固定目录快照下按日记日期倒序分页列出正式日记摘要。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            limit: 本页最多返回的日记篇数。
            cursor: 上一页末条 `(memory_date, document_id)`。
            start_date: 可选最早归属日（含当天）。
            end_date: 可选最晚归属日（含当天）。

        Returns:
            `(本页日记摘要元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await SnapshotDailyListing(session).run(
                character_id, snapshot_version, limit,
                cursor=cursor, start_date=start_date, end_date=end_date,
            )

    async def list_snapshot_event_cards(
        self,
        character_id: str,
        snapshot_version: int,
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[tuple[EventCardMemoryListItem, ...], bool]:
        """在固定目录快照下按获知日期倒序分页列出独立事件卡摘要。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            limit: 本页最多返回的事件卡数量。
            cursor: 上一页末条 `(acquire_date, card_id)`。
            start_date: 可选最早获知日（含当天）。
            end_date: 可选最晚获知日（含当天）。

        Returns:
            `(本页独立事件卡摘要元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await SnapshotEventCardListing(session).run(
                character_id, snapshot_version, limit,
                cursor=cursor, start_date=start_date, end_date=end_date,
            )

    async def list_snapshot_topics(
        self,
        character_id: str,
        snapshot_version: int,
        limit: int,
        *,
        cursor: tuple[datetime, str] | None = None,
    ) -> tuple[tuple[TopicMemoryListItem, ...], bool]:
        """在固定目录快照下按更新时间倒序分页列出正式主题摘要。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            limit: 本页最多返回的主题数量。
            cursor: 上一页末条 `(updated_at, topic_id)`。

        Returns:
            `(本页主题摘要元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await SnapshotTopicListing(session).run(
                character_id, snapshot_version, limit, cursor=cursor,
            )

    async def read_snapshot_daily_detail(
        self, character_id: str, snapshot_version: int, document_id: str,
    ) -> DailyMemoryDetail:
        """在固定目录快照下按锁定版本读取一篇正式日记详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            document_id: 正式日记文档标识。

        Returns:
            不含内部来源与证据原话的日记公开详情。
        """
        async with self._database.db_session() as session:
            return await SnapshotDailyDetailReading(session).run(
                character_id, snapshot_version, document_id,
            )

    async def read_snapshot_daily_by_date(
        self, character_id: str, snapshot_version: int, memory_date: date,
    ) -> DailyMemoryDetail | None:
        """在固定目录快照下按确切归属日期读取单篇正式日记详情，当天无日记返回 None。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            memory_date: 目标日记归属日期。

        Returns:
            当天的日记公开详情；该日无日记时返回 None。
        """
        async with self._database.db_session() as session:
            return await SnapshotDailyByDateReading(session).run(
                character_id, snapshot_version, memory_date,
            )

    async def list_snapshot_daily_details(
        self,
        character_id: str,
        snapshot_version: int,
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[tuple[DailyMemoryDetail, ...], bool]:
        """在固定目录快照下按日期倒序分页列出完整正式日记详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            limit: 本页最多返回的日记篇数。
            cursor: 上一页末条 `(memory_date, document_id)`。
            start_date: 可选最早归属日（含当天）。
            end_date: 可选最晚归属日（含当天）。

        Returns:
            `(本页完整日记详情元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await SnapshotDailyDetailListing(session).run(
                character_id,
                snapshot_version,
                limit,
                cursor=cursor,
                start_date=start_date,
                end_date=end_date,
            )

    async def search_snapshot_dailies(
        self,
        character_id: str,
        snapshot_version: int,
        literal_terms: Sequence[str],
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[tuple[DailyMemoryDetail, ...], bool]:
        """在固定目录快照下按日期范围和关键词倒序检索正式日记详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            literal_terms: 已规范化的非空关键词序列。
            limit: 本页最多返回的命中日记篇数。
            cursor: 上一页末条命中日记 `(memory_date, document_id)`。
            start_date: 可选最早归属日（含当天）。
            end_date: 可选最晚归属日（含当天）。

        Returns:
            `(本页命中日记详情元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await SnapshotDailySearching(session).run(
                character_id,
                snapshot_version,
                literal_terms,
                limit,
                cursor=cursor,
                start_date=start_date,
                end_date=end_date,
            )

    async def read_snapshot_event_card_detail(
        self, character_id: str, snapshot_version: int, card_id: str,
    ) -> EventCardMemoryDetail:
        """在固定目录快照下按锁定版本读取一张独立事件卡详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            card_id: 正式事件卡标识。

        Returns:
            不含内部来源与证据原话的独立事件卡公开详情。
        """
        async with self._database.db_session() as session:
            return await SnapshotEventCardDetailReading(session).run(
                character_id, snapshot_version, card_id,
            )

    async def read_snapshot_topic_detail(
        self, character_id: str, snapshot_version: int, topic_id: str,
    ) -> TopicMemoryDetail:
        """在固定目录快照下按锁定版本读取一个正式主题详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            topic_id: 正式主题标识。

        Returns:
            仅含有效可见条目与可见分段的主题公开详情。
        """
        async with self._database.db_session() as session:
            return await SnapshotTopicDetailReading(session).run(
                character_id, snapshot_version, topic_id,
            )

    async def search_snapshot_event_cards(
        self,
        character_id: str,
        snapshot_version: int,
        limit: int,
        *,
        literal_terms: Sequence[str] = (),
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        date_basis: DateFilterKind = DateFilterKind.ACQUIRE,
    ) -> tuple[tuple[EventCardMemoryDetail, ...], bool]:
        """在固定目录快照下按日期口径与关键词倒序检索独立事件卡。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            limit: 本页最多返回的事件卡数量。
            literal_terms: 可选已规范化的关键词序列。
            cursor: 上一页末条命中卡片 `(acquire_date, card_id)`。
            start_date: 可选起始日期（含当天）。
            end_date: 可选结束日期（含当天）。
            date_basis: 日期筛选口径（获知日或发生日）。

        Returns:
            `(本页命中事件卡详情元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await SnapshotEventCardSearching(session).run(
                character_id,
                snapshot_version,
                limit,
                literal_terms=literal_terms,
                cursor=cursor,
                start_date=start_date,
                end_date=end_date,
                date_basis=date_basis,
            )

    async def list_snapshot_topic_overviews(
        self,
        character_id: str,
        snapshot_version: int,
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        date_basis: DateFilterKind = DateFilterKind.ACQUIRE,
    ) -> tuple[tuple[TopicOverview, ...], bool]:
        """在固定目录快照下按日期范围与口径盘点有进展的主题概览。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            limit: 本页最多返回的主题概览数量。
            cursor: 上一页末条 `(latest_progress_date, topic_id)`。
            start_date: 可选起始日期（含当天）。
            end_date: 可选结束日期（含当天）。
            date_basis: 日期筛选口径（获知日或发生日）。

        Returns:
            `(本页主题概览元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await SnapshotTopicOverviewListing(session).run(
                character_id,
                snapshot_version,
                limit,
                cursor=cursor,
                start_date=start_date,
                end_date=end_date,
                date_basis=date_basis,
            )

    async def search_snapshot_topic_day_blocks(
        self,
        character_id: str,
        snapshot_version: int,
        literal_terms: Sequence[str],
        limit: int,
        *,
        cursor: tuple[date, str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        date_basis: DateFilterKind = DateFilterKind.ACQUIRE,
    ) -> tuple[tuple[TopicDayBlockMatch, ...], bool]:
        """在固定目录快照下按日期口径与关键词倒序检索主题日块。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            literal_terms: 已规范化的非空关键词序列。
            limit: 本页最多返回的命中日块数。
            cursor: 上一页末条命中日块 `(acquire_date, topic_id)`。
            start_date: 可选起始日期（含当天）。
            end_date: 可选结束日期（含当天）。
            date_basis: 日期筛选口径（获知日或发生日）。

        Returns:
            `(本页命中主题日块元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await SnapshotTopicDayBlockSearching(session).run(
                character_id,
                snapshot_version,
                literal_terms,
                limit,
                cursor=cursor,
                start_date=start_date,
                end_date=end_date,
                date_basis=date_basis,
            )

    async def count_user_profiles_by_category(
        self, character_id: str, snapshot_version: int,
    ) -> dict[UserProfileCategory, int]:
        """在只读会话里统计快照各栏目数量，无需构造画像正文对象。"""
        async with self._database.db_session() as session:
            return await SnapshotReader(session).count_user_profiles_by_category(
                character_id, snapshot_version,
            )

    async def list_snapshot_user_profiles(
        self,
        character_id: str,
        snapshot_version: int,
        limit: int,
        *,
        cursor: tuple[datetime, str] | None = None,
        category: UserProfileCategory | None = None,
    ) -> tuple[tuple[UserProfileListItem, ...], bool]:
        """在固定目录快照下按栏目分页列出当前有效的用户画像摘要。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            limit: 本页最多返回的用户画像数量。
            cursor: 上一页末条 `(updated_at, fact_id)`。
            category: 可选限定 7 大栏目之一；None 表示全部栏目。

        Returns:
            `(本页有效用户画像目录项元组, 是否还有下一页)`。
        """
        async with self._database.db_session() as session:
            return await SnapshotUserProfileListing(session).run(
                character_id,
                snapshot_version,
                limit,
                cursor=cursor,
                category=category,
            )

    async def read_snapshot_user_profile_detail(
        self, character_id: str, snapshot_version: int, fact_id: str,
    ) -> UserProfileDetail:
        """在固定目录快照下按锁定版本读取单条用户画像详情。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。
            fact_id: 用户画像文档标识。

        Returns:
            通过指纹校验的用户画像公开详情。
        """
        async with self._database.db_session() as session:
            return await SnapshotUserProfileDetailReading(session).run(
                character_id, snapshot_version, fact_id,
            )

    async def cleanup_snapshot_history(
        self,
        character_id: str,
        *,
        safe_version_bound: int,
        now: datetime,
        retention: timedelta,
        batch_size: int = 500,
    ) -> SnapshotCleanupResult:
        """分批清理角色已失效且超过保留窗口的目录历史区间，并推进可读下限。

        Args:
            character_id: 所属角色标识。
            safe_version_bound: 允许清理的最大结束版本边界。
            now: 当前 UTC 时间。
            retention: 失效后的最小保留时长。
            batch_size: 单次最多删除的区间行数。

        Returns:
            本次清理删除行数及更新后的最早可读版本。
        """
        async with self._database.transaction() as session:
            return await SnapshotHistoryCleanup(session).run(
                character_id,
                safe_version_bound=safe_version_bound,
                now=now,
                retention=retention,
                batch_size=batch_size,
            )

    async def list_character_ids_with_snapshots(self) -> tuple[str, ...]:
        """在只读会话内列出所有已存在目录版本记录的角色标识。

        Returns:
            按角色标识升序排列的角色标识元组。
        """
        async with self._database.db_session() as session:
            return await SnapshotCharacterListing(session).run()

    async def read_snapshot_coverage(
        self, character_id: str, snapshot_version: int,
    ) -> MemorySnapshotCoverage:
        """在只读会话内读取指定目录快照版本下三类正式记忆的数量与日期覆盖范围。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。

        Returns:
            三类正式记忆的数量与日期覆盖摘要。
        """
        async with self._database.db_session() as session:
            return await SnapshotCoverageReading(session).run(character_id, snapshot_version)

    async def list_retention_character_ids(self) -> tuple[str, ...]:
        """在只读会话内列出拥有可遗忘热池独立事件卡的角色标识。

        Returns:
            去重且升序排列的角色标识元组。
        """
        async with self._database.db_session() as session:
            return await RetentionCharacterListing(session).run()

    async def list_expired_forgettable_event_card_ids(
        self, character_id: str, *, cutoff_date: date,
    ) -> tuple[str, ...]:
        """在只读会话内按临界活跃日精准查询热池中已跨过冷却线的可遗忘独立事件卡标识。

        Args:
            character_id: 所属角色标识。
            cutoff_date: 最近第 24 个用户活跃日（后端当地日期）。

        Returns:
            按卡片标识升序排列的到期候选标识元组。
        """
        async with self._database.db_session() as session:
            return await ExpiredEventCardListing(session).run(
                character_id, cutoff_date=cutoff_date,
            )

    async def cool_event_cards(
        self,
        character_id: str,
        card_ids: Sequence[str],
        now: datetime,
    ) -> EventCardCoolingResult:
        """在单笔写事务内将到期独立事件卡转入冷池并关闭其活跃快照区间。

        Args:
            character_id: 所属角色标识。
            card_ids: 确认应冷却的事件卡标识序列。
            now: 本次冷却的统一 UTC 时间。

        Returns:
            本次实际冷却卡片标识及推进后的目录快照版本号。
        """
        async with self._database.transaction() as session:
            return await EventCardCooling(session).run(character_id, card_ids, now)
