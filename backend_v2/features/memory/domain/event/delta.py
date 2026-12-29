"""定义事件卡片增量（EventDelta）及其结算状态。

每次事件卡正式发布都会写入一条增量记录，即使仅补充证据导致正文版本号不变，
也能独立追溯来源窗口、任务、前后版本和 Topic 结算状态。不碰数据库、不调模型。
"""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum


class EventDeltaKind(StrEnum):
    """事件卡发布的变更类型。"""

    CREATE = "create"  # 新建正式事件卡。
    UPDATE = "update"  # 续写、补充细节或更正，正文版本更换。
    EVIDENCE_ONLY = "evidence_only"  # 仅补充证据，正文版本保持不变。


class EventSettlementState(StrEnum):
    """单条增量在 Topic 链上的结算状态。"""

    PENDING = "pending"  # 等待处理或所属批次尚未发布。
    ASSESSED = "assessed"  # 已评估，暂保留为独立事件卡。
    EVIDENCE_ONLY = "evidence_only"  # 已向现有主题补充证据。
    INTEGRATED = "integrated"  # 已整合进新建或更新的主题。

    @property
    def is_settled(self) -> bool:
        """判断该增量是否已完成 Topic 处理。

        Returns:
            已进入非 pending 状态时返回 True。
        """
        return self is not EventSettlementState.PENDING


@dataclass(frozen=True)
class EventDelta:
    """一次事件卡正式发布产生的不可变增量记录。

    Attributes:
        delta_id: 增量唯一标识。
        character_id: 所属角色标识。
        card_id: 对应的正式事件卡标识。
        acquire_date: 本次增量的获知日（按每轮首条用户消息本地日）。
        source_window_id: 本次新增证据涉及的首个窗口，全部来源见 changes_json。
        source_job_id: 实际发布本次增量的事件提取任务。
        prev_revision: 修改前的正式版本号，新建时为 None。
        next_revision: 本次发布后的正式版本号，仅补证时与 prev_revision 相等。
        delta_kind: 变更类型。
        changes: 本次变更的条目摘要、日期、来源和更正链，供 Topic 合并使用。
        settlement_state: 当前 Topic 结算状态。
        created_at: 增量发布时间（UTC）。
        settled_topic_id: 已整合或补证的目标主题标识。
        settled_at: 完成结算的时间（UTC）。
    """

    delta_id: str
    character_id: str
    card_id: str
    acquire_date: date
    source_window_id: str
    source_job_id: str
    prev_revision: int | None
    next_revision: int
    delta_kind: EventDeltaKind
    changes: dict[str, object]
    created_at: datetime
    settlement_state: EventSettlementState = EventSettlementState.PENDING
    settled_topic_id: str | None = None
    settled_at: datetime | None = None

    def __post_init__(self) -> None:
        """校验版本关系与变更类型是否一致。

        Raises:
            ValueError: 版本号为非正数，或与变更类型矛盾。
        """
        if type(self.next_revision) is not int or self.next_revision < 1:
            raise ValueError("增量发布后的版本号必须是正整数。")
        if self.delta_kind is EventDeltaKind.CREATE and self.prev_revision is not None:
            raise ValueError("新建增量的 prev_revision 必须为空。")
        if self.delta_kind is EventDeltaKind.EVIDENCE_ONLY and self.prev_revision != self.next_revision:
            raise ValueError("仅补证增量的前后版本号必须一致。")
        if self.delta_kind is EventDeltaKind.UPDATE and (
            self.prev_revision is None or self.next_revision == self.prev_revision
        ):
            raise ValueError("正文更新增量的 next_revision 必须不同于 prev_revision。")
