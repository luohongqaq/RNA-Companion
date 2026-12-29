"""定义独立事件卡的公开只读视图、无证据渲染与检索分页。

只面向尚未并入主题的独立事件卡，供在线召回快照目录、详情展开和双日期口径检索使用。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from .common import DateFilterKind, _date_in_range, _format_fact_entry


@dataclass(frozen=True)
class EventCardEntryView:
    """对外公开的单条独立事件卡条目，不含内部来源与原话。

    Attributes:
        entry_id: 条目唯一标识。
        kind: 条目类型，取值为 event 或 plan。
        actor: 行为主体，取值为 user、assistant 或 other。
        statement: 剔除内部证据后的事实或计划陈述。
        acquire_time: 获知该条目的日期。
        occurrence_time: 事件实际发生日期；非事件或未明确时为 None。
        target_time: 计划目标日期；非计划或未明确时为 None。
        resolution: 计划状态，取值为 open、done 或 dropped；非计划时为 None。
    """

    entry_id: str
    kind: str
    actor: str
    statement: str
    acquire_time: date
    occurrence_time: date | None = None
    target_time: date | None = None
    resolution: str | None = None


@dataclass(frozen=True)
class EventCardMemoryContent:
    """对外公开的正式独立事件卡正文。

    Attributes:
        name: 独立事件卡名称。
        acquire_date: 卡片获知日期。
        entries: 卡片内的有效事件与计划条目。
    """

    name: str
    acquire_date: date
    entries: tuple[EventCardEntryView, ...]

    def render(self, *, user_appellation: str = "对方") -> str:
        """渲染成不含内部来源与证据原话的独立事件卡正文。

        Args:
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            包含卡片标题、获知日和事件/计划清单的 Markdown 文本。
        """
        lines = [
            f"# {self.name}",
            "",
            f"获知日：{self.acquire_date}",
            "",
            *(_format_fact_entry(entry, user_appellation=user_appellation) for entry in self.entries),
        ]
        return "\n".join(lines) + "\n"

    def contains_any_term(self, literal_terms: Sequence[str]) -> bool:
        """在卡片名称和全部公开条目正文中做大小写不敏感 OR 匹配。

        Args:
            literal_terms: 非空关键词序列。

        Returns:
            命中任意一个关键词时返回 True。
        """
        normalized_terms = tuple(term.strip().casefold() for term in literal_terms if term.strip())
        if not normalized_terms:
            return False
        searchable = "\n".join((self.name, *(entry.statement for entry in self.entries))).casefold()
        return any(term in searchable for term in normalized_terms)

    def matches_date_range(
        self,
        start_date: date | None,
        end_date: date | None,
        date_basis: DateFilterKind = DateFilterKind.ACQUIRE,
    ) -> bool:
        """按获知日或发生日口径判断卡片是否落在日期范围内。

        Args:
            start_date: 可选起始日期（含当天）。
            end_date: 可选结束日期（含当天）。
            date_basis: 日期筛选口径，默认为获知日。

        Returns:
            落在指定范围内时返回 True。
        """
        if start_date is None and end_date is None:
            return True
        if date_basis is DateFilterKind.ACQUIRE:
            return _date_in_range(self.acquire_date, start_date, end_date)
        return any(_date_in_range(entry.occurrence_time, start_date, end_date) for entry in self.entries)


@dataclass(frozen=True)
class EventCardMemoryListItem:
    """独立事件目录中的单张卡片摘要，不包含完整正文。

    Attributes:
        document_id: 独立事件卡文档标识。
        acquire_date: 卡片获知日期。
        title: 卡片标题。
        revision: 当前快照锁定的卡片正文版本号。
        updated_at: 卡片最近一次更新的 UTC 时间。
    """

    document_id: str
    acquire_date: date
    title: str
    revision: int
    updated_at: datetime


@dataclass(frozen=True)
class EventCardMemoryPage:
    """按获知日期倒序分页返回的一页正式独立事件卡摘要。

    Attributes:
        items: 当前页的事件卡摘要列表，按获知日期倒序排列。
        next_cursor: 仍有下一页时的翻页游标；已到末尾时为 None。
    """

    items: tuple[EventCardMemoryListItem, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class EventCardMemoryDetail:
    """单张正式独立事件卡的公开详情。

    Attributes:
        document_id: 独立事件卡文档标识。
        character_id: 卡片所属角色标识。
        title: 卡片标题。
        acquire_date: 卡片获知日期。
        revision: 当前快照锁定的卡片正文版本号。
        updated_at: 卡片最近一次更新的 UTC 时间。
        document: 剔除内部来源与证据后的卡片正文。
    """

    document_id: str
    character_id: str
    title: str
    acquire_date: date
    revision: int
    updated_at: datetime
    document: EventCardMemoryContent

    def render(self, *, user_appellation: str = "对方") -> str:
        """渲染成不含内部证据的独立事件卡正文。

        Args:
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            以卡片名称和获知日开头的 Markdown 文本。
        """
        return self.document.render(user_appellation=user_appellation)


@dataclass(frozen=True)
class EventCardMemorySearchPage:
    """按获知日倒序分页返回的一页独立事件卡检索结果。

    Attributes:
        items: 当前页命中的独立事件卡详情列表。
        next_cursor: 仍有下一页时的翻页游标；已到末尾时为 None。
        effective_date_basis: 本次检索实际生效的日期筛选口径。
        fallback_reason: 发生口径回退时的原因说明；未回退时为 None。
    """

    items: tuple[EventCardMemoryDetail, ...]
    next_cursor: str | None
    effective_date_basis: DateFilterKind = DateFilterKind.ACQUIRE
    fallback_reason: str | None = None
