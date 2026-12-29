"""记忆任务、登记记录与正式日记的持久化端口。

登记器把一窗一链的任务和登记行一次提交；派发器统一扫描和领取启用的任务；执行器按领
取代次保存阶段结果、用量和失败。数据库事务由具体实现管理，调用方只传业务
参数，因此这些方法可以直接当派发器的回调使用。
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any

from contracts.memory import (
    DailyMemoryDetail, DailyMemoryListItem, EventCardMemoryDetail,
    EventCardMemoryListItem, DateFilterKind, MemoryDocumentKind,
    MemorySnapshotCoverage,
    MemorySnapshotVersion, SnapshotCleanupResult,
    TopicDayBlockMatch, TopicMemoryDetail, TopicMemoryListItem,
    TopicOverview, UserProfileCategory, UserProfileDetail,
    UserProfileListItem, WindowMemoryState,
)
from shared.jobs import JobCandidate, JobFailure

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


class MemoryStore(ABC):
    """管理记忆任务、登记记录与正式日记。"""

    @abstractmethod
    async def reserve_index_revisions(self, job_id: str, attempt: int) -> MemoryJobProgress | None:
        """给索引阶段的候选持久化分配版本号，丢失租约时返回空值。"""

    @abstractmethod
    async def read_event_versions(
        self, character_id: str, state: CardState, pools: Sequence[str],
    ) -> tuple[str, ...]:
        """按角色及事件卡状态与冷热池读取正式版本键。"""

    @abstractmethod
    async def read_topic_versions(
        self, character_id: str, pools: Sequence[str],
    ) -> tuple[str, ...]:
        """按角色及主题冷热池读取正式版本键。"""

    @abstractmethod
    async def read_pending_daily_windows(self, job_id: str) -> tuple[str, ...]:
        """读取截至当前任务的同日未发布窗口。

        Args:
            job_id: 确定归属日和取材截止位置的日记任务标识。

        Returns:
            按封存顺序排列的窗口标识，最后一项为当前窗口。
        """

    @abstractmethod
    async def read_published_daily(
        self, character_id: str, memory_date: date,
    ) -> PublishedDaily | None:
        """按角色和归属日读取正式底稿，仅在尚未发布时返回 None。

        Args:
            character_id: 日记所属角色的标识。
            memory_date: 日记归属日，省略时保留整窗完整轮。

        Returns:
            正文及其当前版本标识和指纹，尚未发布时返回 None。

        Raises:
            StoredPayloadError: 当前版本缺失或正文与登记信息不一致。
        """

    @abstractmethod
    async def read_pending_event_windows(self, job_id: str) -> tuple[str, ...]:
        """读取截至当前任务的同获知日未完成事件窗口。

        Args:
            job_id: 确定获知日和取材截止位置的事件任务标识。

        Returns:
            按封存顺序排列的窗口标识，最后一项为当前窗口。
        """

    @abstractmethod
    async def read_pending_user_profile_windows(self, job_id: str) -> tuple[str, ...]:
        """读取同角色截至当前任务尚未处理的画像窗口。

        Args:
            job_id: 确定角色与封存截止位置的画像任务标识。

        Returns:
            按封存顺序排列的窗口标识，允许跨日。
        """

    @abstractmethod
    async def read_active_user_profiles(
        self,
        character_id: str,
        *,
        categories: Sequence[UserProfileCategory] | None = None,
    ) -> tuple[PublishedUserProfile, ...]:
        """在同一只读会话内读取指定角色全部（或指定栏目下）有效用户画像及当前版本号。

        Args:
            character_id: 所属角色标识。
            categories: 可选限定的栏目序列；省略时读取全部 7 个栏目。

        Returns:
            已通过归属与指纹校验的当前有效用户画像元组；零画像时返回空元组。
        """

    @abstractmethod
    async def read_same_day_event_cards(
        self, character_id: str, acquire_date: date,
    ) -> tuple[PublishedEventCard, ...]:
        """按角色和获知日读取当天已发布的正式事件卡。

        Args:
            character_id: 事件所属角色标识。
            acquire_date: 事件获知日。

        Returns:
            已通过指纹校验的正式事件卡元组。
        """

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
    async def read_registered_windows(
        self, chain: MemoryChain, window_ids: Sequence[str],
    ) -> set[str]:
        """查这些窗口里哪些已经在该链登记过。

        扫描器按页拿到窗口事实后用它批量排除，不逐窗回表。

        Args:
            chain: 登记链。
            window_ids: 本页窗口标识。

        Returns:
            已经登记过的窗口标识。
        """

    @abstractmethod
    async def register_window_tasks(
        self, registration: MemoryRegistration, tasks: Sequence[MemoryTask],
    ) -> RegistrationStatus:
        """登记一个窗口在这一链上的全部任务。

        登记行与任务在同一事务提交：要么都在，要么都不在。日记允许同日跨窗排队，
        扫描与领取时才检查队首。

        Args:
            registration: 登记记录。
            tasks: 这一窗这一链要产出的任务；可以为空，空结果同样登记。

        Returns:
            新登记返回 CREATED，重复登记返回 EXISTS，非日记目标被占用时返回 BUSY。
        """

    @abstractmethod
    async def is_window_topic_complete(self, window_id: str) -> bool:
        """检查窗口各日事件是否已覆盖且实际来源增量均已结算。

        Args:
            window_id: 封存窗口标识。

        Returns:
            已覆盖且无未结算增量时返回 True，包含零卡窗口。
        """

    @abstractmethod
    async def list_characters_with_pending_event_deltas(self) -> tuple[str, ...]:
        """列出存在待结算事件增量的角色。

        Returns:
            按角色标识升序排列的角色元组。
        """

    @abstractmethod
    async def register_topic_job(self, character_id: str) -> str | None:
        """为有新事件或结算后仍有积压的角色登记主题任务。

        Args:
            character_id: 所属角色标识。

        Returns:
            新创建的任务标识；无需登记或无可选增量时返回 None。
        """

    @abstractmethod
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

    @abstractmethod
    async def claim_memory_job(
        self, job_id: str, kinds: frozenset[MemoryTaskKind],
    ) -> ClaimedMemoryJob | None:
        """领取一条任务并盖上租约。

        链的独占条件在这里核对：同角色已有同类任务在跑时领不到。

        Args:
            job_id: 任务标识。
            kinds: 本次派发允许领取的任务类型。

        Returns:
            执行需要的数据；被领走、没到期或独占条件不满足时返回 None。
        """

    @abstractmethod
    async def renew_memory_lease(self, job_id: str, attempt: int) -> bool:
        """给正在执行的任务续租。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。

        Returns:
            还在这次领取名下时为 True。
        """

    @abstractmethod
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

    @abstractmethod
    async def fail_memory_job(
        self, job_id: str, attempt: int, failure: JobFailure,
    ) -> bool:
        """收尾一次失败：排进重试，或转成终态。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。
            failure: 含重试分类的失败记录。

        Returns:
            是否还会重试。
        """

    @abstractmethod
    async def save_llm_feedback(self, job_id: str, attempt: int, sample: LlmSample) -> bool:
        """在下一次请求前保存本份采样的纠错反馈，领取代次失效时返回假。"""

    @abstractmethod
    async def append_memory_usage(
        self, job_id: str, attempt: int, usage: Mapping[str, Any], sample: LlmSample | None = None,
    ) -> bool:
        """追加一次模型调用的用量。

        同一次领取、同一阶段、同一调用序号只记一次，重放不会重复计量。

        Args:
            job_id: 任务标识。
            attempt: 领取时拿到的代次。
            usage: 链、阶段、模型、输入输出 token 等字段。
            sample: 与用量一同保存的模型响应快照。

        Returns:
            写入或已经记过时为 True；不在这次领取名下时为 False。
        """

    @abstractmethod
    async def read_window_status(self, window_id: str, kinds: frozenset[MemoryTaskKind]) -> WindowMemoryState:
        """按启用链读取窗口的汇总状态。"""

    @abstractmethod
    async def retry_failed_window(self, window_id: str, kinds: frozenset[MemoryTaskKind]) -> list[JobCandidate]:
        """原子重开本窗仍需人工处理的任务，返回实际重开的派发候选。"""

    @abstractmethod
    async def reopen_memory_job(self, job_id: str, reason: str) -> bool:
        """把一条失败的任务重新开放为待领。

        只有 failed 允许重开；保留原任务标识、阶段和恢复数据，清租约、重置
        重试预算，领取代次不回退。

        Args:
            job_id: 任务标识。
            reason: 重开原因，写进任务行供排查。

        Returns:
            是否重开；状态不允许或任务不存在时为 False。
        """

    @abstractmethod
    async def reset_expired_memory_jobs(self) -> int:
        """把租约过期的任务收回待领。

        Returns:
            收回了多少条。
        """

    @abstractmethod
    async def reset_interrupted_memory_jobs(self) -> int:
        """把上次进程停下时还在执行的任务收回待领。

        保留领取代次和失败次数，已经在退避的待领任务维持原定时间。

        Returns:
            收回了多少条。
        """

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
    async def read_daily_memory_detail(self, character_id: str, document_id: str) -> DailyMemoryDetail:
        """读取指定角色下某篇正式日记的公开详情。

        Args:
            character_id: 所属角色标识。
            document_id: 正式日记标识。

        Returns:
            已通过指纹校验并过滤内部证据的日记详情。
        """

    @abstractmethod
    async def read_topic_memory_detail(self, character_id: str, document_id: str) -> TopicMemoryDetail:
        """读取指定角色下某个正式主题的公开详情。

        Args:
            character_id: 所属角色标识。
            document_id: 正式主题标识。

        Returns:
            已通过指纹校验并过滤内部证据的主题详情。
        """

    @abstractmethod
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

    @abstractmethod
    async def list_indexable_event_cards(
        self, character_id: str | None = None,
    ) -> tuple[PublishedEventCard, ...]:
        """读取可用于向量索引重建的正式事件卡。

        Args:
            character_id: 指定角色时仅读取该角色，省略时读取全库。

        Returns:
            已核对内容指纹的未废弃正式事件卡元组。
        """

    @abstractmethod
    async def list_indexable_topics(
        self, character_id: str | None = None,
    ) -> tuple[PublishedTopic, ...]:
        """读取可用于向量索引重建的正式主题。

        Args:
            character_id: 指定角色时仅读取该角色，省略时读取全库。

        Returns:
            已核对内容指纹的正式主题元组。
        """

    @abstractmethod
    async def read_snapshot_index_versions(
        self, character_id: str, snapshot_version: int,
    ) -> SnapshotIndexVersions:
        """读取指定角色在固定目录版本下的两路向量检索范围。

        Args:
            character_id: 本轮角色。
            snapshot_version: 已固定的目录版本。

        Returns:
            独立事件卡与正式主题的可见版本键。
        """

    @abstractmethod
    async def read_snapshot_version(self, character_id: str) -> MemorySnapshotVersion:
        """读取角色当前目录快照版本与最早可读下限，空角色返回版本 0。

        Args:
            character_id: 所属角色标识。

        Returns:
            角色的目录版本水位与最早可读下限。
        """

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
    async def count_user_profiles_by_category(
        self, character_id: str, snapshot_version: int,
    ) -> dict[UserProfileCategory, int]:
        """按快照中的历史分类汇总有效画像数量。"""

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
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

    @abstractmethod
    async def list_character_ids_with_snapshots(self) -> tuple[str, ...]:
        """列出所有已有目录版本记录的角色标识，供后台定期清理遍历。

        Returns:
            按角色标识升序排列的角色标识元组。
        """

    @abstractmethod
    async def read_snapshot_coverage(
        self, character_id: str, snapshot_version: int,
    ) -> MemorySnapshotCoverage:
        """在指定目录快照版本下聚合统计角色三类正式记忆的数量与日期覆盖范围。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 固定的目录快照版本号。

        Returns:
            三类正式记忆的数量与日期覆盖摘要。
        """

    @abstractmethod
    async def list_retention_character_ids(self) -> tuple[str, ...]:
        """列出当前存在可遗忘热池独立事件卡的角色标识。

        Returns:
            去重且升序排列的角色标识元组。
        """

    @abstractmethod
    async def list_expired_forgettable_event_card_ids(
        self, character_id: str, *, cutoff_date: date,
    ) -> tuple[str, ...]:
        """按临界活跃日精准查询热池中已跨过冷却线的可遗忘独立事件卡标识。

        Args:
            character_id: 所属角色标识。
            cutoff_date: 最近第 24 个用户活跃日（后端当地日期）。

        Returns:
            按卡片标识升序排列的到期候选标识元组。
        """

    @abstractmethod
    async def cool_event_cards(
        self,
        character_id: str,
        card_ids: Sequence[str],
        now: datetime,
    ) -> EventCardCoolingResult:
        """在同一写事务内将到期事件卡移入冷池并从活跃目录快照移除。

        Args:
            character_id: 所属角色标识。
            card_ids: 确认应冷却的事件卡标识序列。
            now: 本次冷却的统一 UTC 时间。

        Returns:
            本次实际冷却卡片标识及推进后的目录快照版本号。
        """
