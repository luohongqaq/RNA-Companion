"""管理记忆任务类型、进度恢复与阶段转移。

三种生产任务各自选择进度类和阶段序列，共用同一组运行态和事件。转移写成数据，
执行器只查表；链与链之间的约束（前驱是否结算、同角色能否并行）留在各自的
领取与发布脚本里，不写进转移表。
"""

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import StrEnum

from shared.errors import StoredPayloadError
from shared.ids import IdGenerator
from shared.jobs import JobEvent, Phase, RetryPolicy, TransitionTable

from .daily.progress import DailyJobProgress
from .event.progress import EventJobProgress
from .job_progress import JobProgressRecord, MemoryJobProgress
from .llm_progress import LlmCallProgress
from .profile.progress import UserProfileJobProgress
from .topic.progress import TopicJobProgress


# 阶段内已经完成输出纠错，仓储保留失败记录，不再叠加后台重试。
LLM_OUTPUT_ATTEMPTS_EXHAUSTED = "LlmOutputAttemptsExhausted"


class StageCommitResult(StrEnum):
    """阶段提交结果，只有提交成功才允许继续执行下一阶段。"""

    COMMITTED = "committed"  # 当前阶段已提交，整个任务可能还有后续阶段。
    LEASE_LOST = "lease_lost"  # 任务不存在、已离开运行态或已由新代次接手。
    SOURCE_CHANGED = "source_changed"  # 本次产物已过期，仓储已将任务重新排队。


class MemoryTaskKind(StrEnum):
    """日记、事件卡、主题和用户画像各自使用一条完整的生产链。"""

    CREATE_DAILY = "create_daily"  # 每窗按归属日拆分，首次生成和同日续写共用此类型。
    EXTRACT_EVENTS = "extract_events"  # 每窗按获知日拆分，同角色同日串行，跨日可并行。
    CONSOLIDATE_TOPIC = "consolidate_topic"  # 同角色串行，按本次选取的增量整合并发布。
    EXTRACT_PROFILE = "extract_profile"  # 同角色串行，后窗可接管退避或失败的前窗。

    def restore_progress(self, value: object) -> MemoryJobProgress:
        """按任务类型还原版本化结果中的业务进度。

        Args:
            value: 数据库任务行的结果字段。

        Returns:
            当前任务专用的进度对象。
        """
        return _PROGRESS_TYPES[self].from_json(JobProgressRecord.from_json(value).progress)

    def result_for_update(self, current: object) -> JobProgressRecord:
        """写入前检查原有进度，防止覆盖或继续传播未知字段。

        Args:
            current: 写事务中读取的任务结果。

        Returns:
            保留原有进度与用量的任务结果。
        """
        result = JobProgressRecord.from_json(current)
        if self is MemoryTaskKind.CONSOLIDATE_TOPIC and "pending" in result.progress:
            return replace(result, progress=TopicJobProgress.from_json(result.progress).to_json())
        _PROGRESS_TYPES[self].check_fields(result.progress)
        return result

    def store_progress(self, progress: MemoryJobProgress, current: object = None) -> dict[str, object]:
        """写入完整业务进度，沿用事务中最新的模型用量。

        Args:
            progress: 新登记或阶段执行后的进度。
            current: 任务行原有的结果，新任务为空。

        Returns:
            可写入数据库的当前版本结果。

        Raises:
            StoredPayloadError: 结果版本不受支持或进度类型不匹配。
        """
        if not isinstance(progress, _PROGRESS_TYPES[self]):
            raise StoredPayloadError(f"任务 {self.value} 的进度类型不匹配")
        # 阶段提交或底稿变化时清除本阶段调用快照，保留事务内最新用量。
        result = self.result_for_update(current)
        return JobProgressRecord(progress.to_json(), result.usage).to_json()


_PROGRESS_TYPES = {
    MemoryTaskKind.CREATE_DAILY: DailyJobProgress,
    MemoryTaskKind.EXTRACT_EVENTS: EventJobProgress,
    MemoryTaskKind.CONSOLIDATE_TOPIC: TopicJobProgress,
    MemoryTaskKind.EXTRACT_PROFILE: UserProfileJobProgress,
}


# 所有记忆任务按累计失败次数选档。每档从本次失败算起，表示再次可领取前的等待时间。
# 前几次尽快恢复，持续故障时降低请求频率。注释说明设计目的，实际选档不依赖错误码。
MEMORY_RETRY = RetryPolicy(delays=(
    5,           # 第 1 次重试等 5 秒，尽快从短暂断连中恢复。
    15,          # 第 2 次等 15 秒，给连续的网络抖动留出缓冲。
    60,          # 第 3 次等 1 分钟，避开短期限流。
    5 * 60,      # 第 4 次等 5 分钟，服务拥堵时减少重复请求。
    15 * 60,     # 第 5 次等 15 分钟，给短时服务中断留出恢复时间。
    60 * 60,     # 第 6 次等 1 小时，持续故障时改为低频重试。
    3 * 3600,    # 第 7 次等 3 小时，覆盖较长的服务维护时段。
    6 * 3600,    # 第 8 次等 6 小时，最后补试一次，仍失败则停止自动重试。
))


class MemoryTaskStateMachine:
    """按任务类型管理阶段顺序和状态转移。

    执行器和仓储共享同一套规则。每条任务的进度留在任务记录中，
    状态机只根据当前阶段、运行态和事件计算下一步。
    """

    # 阶段名是恢复点：失败与租约回收都退回本阶段，重启后从这里继续。
    _STAGES: dict[MemoryTaskKind, tuple[str, ...]] = {
        # 日记只有驳回才进入 revise，生成和修改成功后都要审核。
        MemoryTaskKind.CREATE_DAILY: ("generate", "revise", "review", "publish"),
        # 同一批候选只审核一次，审核通过后才允许建立索引。
        MemoryTaskKind.EXTRACT_EVENTS: ("generate", "review", "index", "activate"),
        # 同一任务持有角色执行权直到激活和结算一起提交。
        MemoryTaskKind.CONSOLIDATE_TOPIC: ("generate", "review", "segment", "index", "activate"),
        # 单窗画像提取：若全部采样无候选，在 generate 后直接短路完成，跳过审核与发布。
        MemoryTaskKind.EXTRACT_PROFILE: ("generate", "review", "publish"),
    }

    def __init__(self) -> None:
        """为每种任务构建一张转移表。"""
        self._transitions = {
            kind: self._build_transitions(kind, stages) for kind, stages in self._STAGES.items()
        }

    @staticmethod
    def _build_transitions(kind: MemoryTaskKind, stages: tuple[str, ...]) -> TransitionTable:
        """为一种任务的阶段序列生成转移表。

        每个阶段成功进下一阶段并留在 running，最后一段成功才转 done；失败、过期
        退回本阶段的 ready，永久失败落到本阶段的 failed，旧结果被替代转 obsolete。

        Args:
            kind: 决定哪些阶段允许因来源变化重新取材。
            stages: 按执行顺序排列的阶段名。

        Returns:
            这种任务的转移表。
        """

        table: dict[tuple[str, Phase, JobEvent], tuple[str, Phase]] = {}
        for index, stage in enumerate(stages):
            last = index == len(stages) - 1
            following = stage if last else stages[index + 1]
            table[(stage, Phase.READY, JobEvent.CLAIMED)] = (stage, Phase.RUNNING)
            table[(stage, Phase.RUNNING, JobEvent.DONE)] = (
                (stage, Phase.DONE) if last else (following, Phase.RUNNING)
            )
            table[(stage, Phase.RUNNING, JobEvent.FAILED)] = (stage, Phase.READY)
            table[(stage, Phase.RUNNING, JobEvent.PERMANENT)] = (stage, Phase.FAILED)
            table[(stage, Phase.RUNNING, JobEvent.EXPIRED)] = (stage, Phase.READY)
            table[(stage, Phase.READY, JobEvent.SUPERSEDED)] = (stage, Phase.OBSOLETE)
            table[(stage, Phase.RUNNING, JobEvent.SUPERSEDED)] = (stage, Phase.OBSOLETE)
            # 只有失败且还能恢复的任务允许重开；obsolete 表示来源已被替代，不回退。
            table[(stage, Phase.FAILED, JobEvent.REOPENED)] = (stage, Phase.READY)
            if kind in (
                MemoryTaskKind.EXTRACT_EVENTS, MemoryTaskKind.CONSOLIDATE_TOPIC, MemoryTaskKind.EXTRACT_PROFILE,
            ):
                table[(stage, Phase.RUNNING, JobEvent.SOURCE_CHANGED)] = ("generate", Phase.READY)
        if kind == MemoryTaskKind.CONSOLIDATE_TOPIC:
            table[("review", Phase.RUNNING, JobEvent.REJECTED)] = ("generate", Phase.RUNNING)
        # 日记底稿过期时也重新生成，不消耗模型故障的退避次数。
        if kind == MemoryTaskKind.CREATE_DAILY:
            # 首次生成跳过修改，驳回后才走 revise → review。
            table[("generate", Phase.RUNNING, JobEvent.DONE)] = ("review", Phase.RUNNING)
            table[("review", Phase.RUNNING, JobEvent.REJECTED)] = ("revise", Phase.RUNNING)
            table[("revise", Phase.RUNNING, JobEvent.SOURCE_CHANGED)] = ("generate", Phase.READY)
            table[("generate", Phase.RUNNING, JobEvent.SOURCE_CHANGED)] = ("generate", Phase.READY)
            table[("publish", Phase.RUNNING, JobEvent.SOURCE_CHANGED)] = ("generate", Phase.READY)
        return TransitionTable(table)

    def after_stage(
        self, kind: str | MemoryTaskKind, stage: str, progress: MemoryJobProgress,
    ) -> tuple[str, Phase]:
        """让仓储与执行器按同一份阶段产物确定下一步。

        Args:
            kind: 当前任务类型。
            stage: 已执行的阶段。
            progress: 即将提交或刚提交的进度。

        Returns:
            下一阶段和运行状态。审核驳回时沿用当前领取代次。
        """
        event = JobEvent.DONE
        if stage == "generate" and isinstance(progress, UserProfileJobProgress) and not progress.has_candidates:
            return stage, Phase.DONE
        if stage == "review" and isinstance(progress, DailyJobProgress) and progress.review_summary:
            event = JobEvent.REJECTED
        if stage == "review" and isinstance(progress, TopicJobProgress) and progress.review_feedback:
            event = JobEvent.REJECTED
        return self.next_state(kind, stage, Phase.RUNNING, event)

    def stages_for(self, kind: MemoryTaskKind) -> tuple[str, ...]:
        """列出派发前需要核对的生成器阶段。

        Args:
            kind: 待核对的记忆任务类型。

        Returns:
            该类任务的全部阶段名，包含可选分支。
        """
        return self._STAGES[kind]

    def initial_stage(self, kind: MemoryTaskKind) -> str:
        """取得新任务的起始阶段。

        Args:
            kind: 记忆任务类型。

        Returns:
            该类任务的第一个阶段名。
        """
        return self.stages_for(kind)[0]

    def next_state(
        self, kind: str | MemoryTaskKind, stage: str, phase: str | Phase, event: str | JobEvent,
    ) -> tuple[str, Phase]:
        """根据当前阶段、运行态和事件计算下一阶段和运行态。

        Args:
            kind: 记忆任务类型。
            stage: 当前业务阶段。
            phase: 当前任务运行状态。
            event: 本次触发状态转移的任务事件。

        Returns:
            事件发生后的阶段名和运行状态。

        Raises:
            ValueError: 任务类型不存在。
            KeyError: 当前阶段和运行态不允许该事件。
        """
        return self._transitions[MemoryTaskKind(kind)].next(stage, phase, event)


memory_task_state_machine = MemoryTaskStateMachine()


@dataclass(frozen=True)
class ClaimedMemoryJob:
    """领取到的一条记忆任务。

    Attributes:
        job_id: 任务标识。
        kind: 任务类型。
        character_id: 角色标识。
        window_id: 来源窗口。
        stage: 领取时所在的阶段。
        attempt: 领取代次，每次领取 +1。
        progress: 领取时已恢复的业务进度。
        llm_call_progress: 当前阶段尚未提交的模型调用快照。
    """

    job_id: str
    kind: MemoryTaskKind
    character_id: str
    window_id: str
    stage: str
    attempt: int
    progress: MemoryJobProgress
    llm_call_progress: LlmCallProgress | None = None

    @property
    def daily_progress(self) -> DailyJobProgress:
        """取得日记专用进度，拒绝跨类型取材。

        Returns:
            已校验的日记任务进度。

        Raises:
            StoredPayloadError: 当前任务进度不是日记类型。
        """
        if not isinstance(self.progress, DailyJobProgress):
            raise StoredPayloadError("日记任务进度类型错误")
        return self.progress

    @property
    def event_progress(self) -> EventJobProgress:
        """取得事件专用进度，拒绝跨类型取材。

        Returns:
            已校验的事件任务进度。

        Raises:
            StoredPayloadError: 当前任务进度不是事件类型。
        """
        if not isinstance(self.progress, EventJobProgress):
            raise StoredPayloadError("事件任务进度类型错误")
        return self.progress

    @property
    def topic_progress(self) -> TopicJobProgress:
        """取得主题批次专用进度，拒绝跨类型取材。

        Returns:
            已校验的主题批次任务进度。

        Raises:
            StoredPayloadError: 当前任务进度不是主题批次类型。
        """
        if not isinstance(self.progress, TopicJobProgress):
            raise StoredPayloadError("主题批次任务进度类型错误")
        return self.progress

    @property
    def user_profile_progress(self) -> UserProfileJobProgress:
        """取得用户画像专用进度，拒绝跨类型取材。

        Returns:
            已校验的用户画像任务进度。

        Raises:
            StoredPayloadError: 当前任务进度不是用户画像类型。
        """
        if not isinstance(self.progress, UserProfileJobProgress):
            raise StoredPayloadError("用户画像任务进度类型错误")
        return self.progress


@dataclass(frozen=True)
class MemoryTask:
    """一条待登记的记忆任务。

    Attributes:
        kind: 任务类型。
        stage: 起始阶段。
        dedupe_key: 同一窗口、同类型内的去重键，例如归属日期或批次号。
        target_key: 业务目标。日记允许多个窗口排队，同一目标一次只执行一条。
        serial_key: 派发串行键，通常是角色或窗口。
        scope: 普通生产还是编辑重放；两者各自去重。
        priority: 数字越大越先领取。
        job_id: 登记入库和提交后通知共用的标识。
        progress: 这一阶段开始时就能固定的输入，例如日期、批次对象。
    """

    kind: MemoryTaskKind
    stage: str
    dedupe_key: str
    target_key: str
    serial_key: str
    progress: MemoryJobProgress
    scope: str = "production"
    priority: int = 0
    job_id: str = field(default_factory=lambda: IdGenerator.new("memory_job"), init=False, compare=False)

    @classmethod
    def create_daily(
        cls, *, window_id: str, character_id: str, memory_date: date,
    ) -> "MemoryTask":
        """排一条日记任务。

        一个窗口的一天一条；去重键是日期，目标键是角色加日期，同角色同一天可排队，
        一次只执行一条。不同日期之间不加角色级总锁。

        Args:
            window_id: 归属窗口。
            character_id: 角色标识。
            memory_date: 整轮归属的本地日期。

        Returns:
            尚未登记的日记任务。
        """

        day = memory_date.isoformat()
        # 同一角色同一天的多个窗口共用排队目标，避免并发续写同一篇日记。
        target = f"{character_id}:{day}"
        return cls(
            kind=MemoryTaskKind.CREATE_DAILY,
            stage=memory_task_state_machine.initial_stage(MemoryTaskKind.CREATE_DAILY),
            dedupe_key=day,
            target_key=target,
            serial_key=target,
            progress=DailyJobProgress(memory_date),
        )

    @classmethod
    def extract_events(
        cls, *, window_id: str, character_id: str, acquire_date: date | None = None,
    ) -> "MemoryTask":
        """排一条事件提取任务。

        指定获知日时按「角色 + 获知日」排队串行，跨日可并行；
        未指定时保留旧测试使用的整窗占位键。

        Args:
            window_id: 来源窗口。
            character_id: 角色标识。
            acquire_date: 整轮首条用户消息归属的本地日期。

        Returns:
            尚未登记的事件任务。
        """
        if acquire_date is not None:
            day = acquire_date.isoformat()
            target = f"{character_id}:{day}"
            return cls(
                kind=MemoryTaskKind.EXTRACT_EVENTS,
                stage=memory_task_state_machine.initial_stage(MemoryTaskKind.EXTRACT_EVENTS),
                dedupe_key=day,
                target_key=target,
                serial_key=target,
                progress=EventJobProgress(acquire_date=acquire_date),
            )
        return cls(
            kind=MemoryTaskKind.EXTRACT_EVENTS,
            stage=memory_task_state_machine.initial_stage(MemoryTaskKind.EXTRACT_EVENTS),
            dedupe_key=window_id,
            target_key=character_id,
            serial_key=character_id,
            progress=EventJobProgress(),
        )

    @classmethod
    def consolidate_topic(
        cls,
        *,
        character_id: str,
        trigger_id: str,
    ) -> "MemoryTask":
        """按角色登记主题整合任务，领取时再选择尚未结算的卡片。

        Args:
            character_id: 所属角色标识。
            trigger_id: 事件发布任务标识或上次结算后的续跑标识。

        Returns:
            尚未落库的主题批次任务。
        """
        return cls(
            kind=MemoryTaskKind.CONSOLIDATE_TOPIC,
            stage=memory_task_state_machine.initial_stage(MemoryTaskKind.CONSOLIDATE_TOPIC),
            dedupe_key=trigger_id,
            target_key=character_id,
            serial_key=character_id,
            progress=TopicJobProgress(),
        )

    @classmethod
    def extract_profile(
        cls,
        *,
        window_id: str,
        character_id: str,
    ) -> "MemoryTask":
        """按封存窗口登记用户画像任务，同角色串行，允许后窗接管退避的前窗。

        Args:
            window_id: 来源封存窗口标识。
            character_id: 所属角色标识。

        Returns:
            尚未落库的用户画像提取任务。
        """
        return cls(
            kind=MemoryTaskKind.EXTRACT_PROFILE,
            stage=memory_task_state_machine.initial_stage(MemoryTaskKind.EXTRACT_PROFILE),
            dedupe_key=window_id,
            target_key=character_id,
            serial_key=character_id,
            progress=UserProfileJobProgress(),
        )
