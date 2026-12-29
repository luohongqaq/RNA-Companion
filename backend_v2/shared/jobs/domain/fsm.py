"""任务状态：运行态与事件，以及按表查下一状态。

转移写成数据，表本身是一个对象；执行器调表的方法。表里没有的组合视为非法
转移，直接报错。
"""

from collections.abc import Iterator, Mapping
from enum import StrEnum


class Phase(StrEnum):
    """任务当前所处的运行态。"""

    READY = "ready"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    OBSOLETE = "obsolete"
    CANCELLED = "cancelled"


# 还没结束、仍可能被执行的任务状态；两个任务族共用同一组。
LIVE_JOB_STATES = (Phase.READY, Phase.RUNNING)


class JobEvent(StrEnum):
    """执行器观察到的事件。"""

    CLAIMED = "claimed"
    DONE = "done"
    FAILED = "failed"
    PERMANENT = "permanent"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"
    CANCELLED = "cancelled"
    REOPENED = "reopened"
    SOURCE_CHANGED = "source_changed"
    REJECTED = "rejected"  # 审核驳回当前候选，交回对应任务返工。


TransitionKey = tuple[str, Phase, JobEvent]
TransitionTarget = tuple[str, Phase]


class TransitionTable(Mapping[TransitionKey, TransitionTarget]):
    """一个任务族的转移表：阶段 × 运行态 × 事件 → 下一状态。

    表是只读映射，可以遍历核对；查表用 `next()`，批量更新用 `next_phase()`。

    Args:
        table: 按 (阶段, 运行态, 事件) 索引的目标。
    """

    def __init__(self, table: Mapping[TransitionKey, TransitionTarget]) -> None:
        """复制转移表，避免外部修改改变已装配的状态机。"""
        self._table = dict(table)

    def __getitem__(self, key: TransitionKey) -> TransitionTarget:
        """按阶段、运行态和事件读取目标状态。"""
        return self._table[key]

    def __iter__(self) -> Iterator[TransitionKey]:
        """按登记顺序遍历状态转移条件。"""
        return iter(self._table)

    def __len__(self) -> int:
        """返回已登记的状态转移规则数。"""
        return len(self._table)

    def next(
        self, stage: str, phase: str | Phase, event: str | JobEvent,
    ) -> TransitionTarget:
        """查一条转移。

        Args:
            stage: 当前阶段名。
            phase: 当前运行态。
            event: 执行器观察到的事件。

        Returns:
            下一阶段和下一运行态。

        Raises:
            KeyError: 这个组合没有定义，说明执行器发了一个不该发的事件。
        """

        key = (stage, Phase(phase), JobEvent(event))
        try:
            return self._table[key]
        except KeyError:
            raise KeyError(
                f"未定义的任务转移：stage={stage} phase={key[1].value} event={key[2].value}"
            ) from None

    def next_phase(self, phase: str | Phase, event: str | JobEvent) -> Phase:
        """查一条不改变阶段的转移。

        批量更新（例如把过期租约收回待领）一次改多行，不知道每行在哪个阶段，
        只能写运行态。要求表里每个阶段对这一事件给出同一个运行态，且阶段不变。

        Args:
            phase: 当前运行态。
            event: 执行器观察到的事件。

        Returns:
            下一运行态。

        Raises:
            KeyError: 表里没有这个组合，有阶段会换阶段，或各阶段的结果不一致。
        """

        source_phase = Phase(phase)
        source_event = JobEvent(event)
        target: Phase | None = None
        for (stage, stage_phase, stage_event), (next_stage, next_phase) in self._table.items():
            if stage_phase != source_phase or stage_event != source_event:
                continue
            if next_stage != stage:
                raise KeyError(
                    f"任务转移 {stage}/{source_phase.value}/{source_event.value} 会换阶段，"
                    "不能用于批量更新"
                )
            if target is not None and target != next_phase:
                raise KeyError(f"各阶段对 {source_event.value} 的目标运行态不一致")
            target = next_phase
        if target is None:
            raise KeyError(f"未定义的任务转移：phase={source_phase.value} event={source_event.value}")
        return target
