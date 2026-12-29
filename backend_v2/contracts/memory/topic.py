"""定义正式主题的公开只读视图、分段日块、时间线翻阅、时段概览与日块检索。

供正式记忆只读接口与在线召回快照服务共用，仅暴露有效可见条目与可见分段，
剔除内部来源回合与证据原话。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from .common import DateFilterKind, MemoryDocumentKind, _date_in_range, _format_fact_entry


@dataclass(frozen=True)
class TopicTimelineRequest:
    """沿主题锚点和方向读取日块，续页只推进范围内的日块偏移量。"""

    character_id: str
    snapshot_version: int
    topic_id: str
    anchor_date: date | None = None
    direction: "TopicTimelineDirection | None" = None
    offset: int = 0
    limit: int = 20


class TopicTimelineDirection(StrEnum):
    """相对锚点所在阶段，选择紧邻的上一阶段或下一阶段。"""

    BEFORE = "before"
    AFTER = "after"


@dataclass(frozen=True)
class TopicMemoryListItem:
    """主题列表中的单个正式摘要，不包含完整正文。

    Attributes:
        document_id: 正式主题文档标识。
        title: 主题标题。
        revision: 当前快照锁定的主题正文版本号。
        updated_at: 主题最近一次更新的 UTC 时间。
        kind: 固定为主题文档类型，便于与日记列表统一区分。
    """

    document_id: str
    title: str
    revision: int
    updated_at: datetime
    kind: MemoryDocumentKind = MemoryDocumentKind.TOPIC


@dataclass(frozen=True)
class TopicMemoryPage:
    """按更新时间倒序分页返回的一页正式主题摘要。

    Attributes:
        items: 当前页的主题摘要列表，按更新时间倒序排列。
        next_cursor: 仍有下一页时的翻页游标；已到末尾时为 None。
    """

    items: tuple[TopicMemoryListItem, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class TopicCurrentStateView:
    """对外公开的主题或阶段现状及其引用的条目编号。

    Attributes:
        text: 剔除内部证据后的现状概括正文。
        source_entry_ids: 支撑该现状的有效条目 ID 元组。
    """

    text: str
    source_entry_ids: tuple[str, ...]


@dataclass(frozen=True)
class TopicEntryView:
    """对外公开的单条有效主题时间线记录，不含内部来源与原话。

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
class TopicSegmentView:
    """对外公开的单个可见主题阶段。

    Attributes:
        cut_end_date: 该封存阶段的截止获知日期；开放尾段为 None。
        segment_title: 阶段标题。
        topic_identity: 该阶段下主题的核心定位描述。
        current_state: 阶段现状；未单独生成时为 None。
    """

    cut_end_date: date | None
    segment_title: str
    topic_identity: str
    current_state: TopicCurrentStateView | None = None


@dataclass(frozen=True)
class TopicDayBlock:
    """主题时间线中按获知日聚合的单个公开日块。

    Attributes:
        acquire_date: 本日块对应的获知日期。
        segment_index: 所属阶段的 1-based 序号。
        segment_title: 所属阶段标题。
        entries: 本日块内的有效事件与计划条目。
    """

    acquire_date: date
    segment_index: int
    segment_title: str
    entries: tuple[TopicEntryView, ...]

    def render(self, topic_name: str, *, user_appellation: str = "对方") -> str:
        """渲染单个主题日块的公开正文，不含内部来源与原话。

        Args:
            topic_name: 所属主题名称。
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            包含主题名、阶段、获知日与条目清单的 Markdown 文本。
        """
        lines = [
            f"### {topic_name}（阶段 {self.segment_index}：{self.segment_title}｜获知日：{self.acquire_date}）",
            *(_format_fact_entry(entry, user_appellation=user_appellation) for entry in self.entries),
        ]
        return "\n".join(lines) + "\n"

    def contains_any_term(self, topic_name: str, literal_terms: Sequence[str]) -> bool:
        """在主题名、阶段标题与本日块条目正文中做大小写不敏感 OR 匹配。

        Args:
            topic_name: 所属主题名称。
            literal_terms: 非空关键词序列。

        Returns:
            命中任意一个关键词时返回 True。
        """
        normalized_terms = tuple(term.strip().casefold() for term in literal_terms if term.strip())
        if not normalized_terms:
            return False
        searchable = "\n".join((
            topic_name,
            self.segment_title,
            *(entry.statement for entry in self.entries),
        )).casefold()
        return any(term in searchable for term in normalized_terms)

    def matches_date_range(
        self,
        start_date: date | None,
        end_date: date | None,
        date_basis: DateFilterKind = DateFilterKind.ACQUIRE,
    ) -> bool:
        """按获知日或发生日口径判断本日块是否落在日期范围内。

        Args:
            start_date: 可选起始日期（含当天）。
            end_date: 可选结束日期（含当天）。
            date_basis: 日期口径，默认为获知日。

        Returns:
            落在指定范围内时返回 True。
        """
        if start_date is None and end_date is None:
            return True
        if date_basis is DateFilterKind.ACQUIRE:
            return _date_in_range(self.acquire_date, start_date, end_date)
        return any(_date_in_range(entry.occurrence_time, start_date, end_date) for entry in self.entries)


@dataclass(frozen=True)
class TopicSegmentPreview:
    """阶段导航只提供阅读线索，不包含日块正文或证据。

    Attributes:
        segment_title: 相邻阶段的标题。
        description: 相邻阶段的核心定位描述。
        start_date: 该阶段最早可见日块的获知日期。
        end_date: 该阶段最晚可见日块的获知日期。
        block_count: 该阶段包含的可见日块总数。
    """

    segment_title: str
    description: str
    start_date: date
    end_date: date
    block_count: int


@dataclass(frozen=True)
class TopicSegmentBlock:
    """主题时间线中的一个阶段及其包含的有序日块。

    Attributes:
        segment_index: 阶段的 1-based 序号。
        segment_title: 阶段标题。
        topic_identity: 该阶段下主题的核心定位描述。
        cut_end_date: 封存阶段的截止获知日期；开放尾段为 None。
        current_state: 该阶段对应的现状视图。
        day_blocks: 归属该阶段且按获知日升序排列的日块元组。
    """

    segment_index: int
    segment_title: str
    topic_identity: str
    cut_end_date: date | None
    current_state: TopicCurrentStateView | None
    day_blocks: tuple[TopicDayBlock, ...]

    @property
    def start_date(self) -> date | None:
        """返回本阶段最早日块的获知日期。

        Returns:
            最早日块的获知日；无日块时返回 None。
        """
        return self.day_blocks[0].acquire_date if self.day_blocks else None

    @property
    def end_date(self) -> date | None:
        """返回本阶段最晚日块的获知日期。

        Returns:
            最晚日块的获知日；无日块时返回 None。
        """
        return self.day_blocks[-1].acquire_date if self.day_blocks else None

    @property
    def block_count(self) -> int:
        """返回本阶段包含的日块数量。

        Returns:
            日块总数。
        """
        return len(self.day_blocks)

    def preview(self) -> TopicSegmentPreview:
        """用可见日块的实际起止日期描述相邻阶段。"""
        return TopicSegmentPreview(
            segment_title=self.segment_title,
            description=self.topic_identity,
            start_date=self.day_blocks[0].acquire_date,
            end_date=self.day_blocks[-1].acquire_date,
            block_count=self.block_count,
        )


@dataclass(frozen=True)
class TopicTimelinePage:
    """主题时间线的一页。续读时保持快照、主题、锚点和方向不变，只传回 next_offset。

    Attributes:
        document_id: 正式主题文档标识。
        title: 主题标题。
        revision: 快照锁定的主题正文版本号。
        day_blocks: 当前页返回的主题日块列表。
        next_offset: 当前阅读范围内仍有未读日块时的下一次偏移量；已读完时为 None。
        remaining_count: 当前阅读范围内尚未返回的日块数。
        remaining_start_date: 剩余日块中最早的获知日期；无剩余时为 None。
        remaining_end_date: 剩余日块中最晚的获知日期；无剩余时为 None。
        previous_segment: 按阶段阅读时的上一阶段导航预览；无上一阶段时为 None。
        next_segment: 按阶段阅读时的下一阶段导航预览；无下一阶段时为 None。
    """

    document_id: str
    title: str
    revision: int
    day_blocks: tuple[TopicDayBlock, ...]
    next_offset: int | None
    remaining_count: int
    remaining_start_date: date | None = None
    remaining_end_date: date | None = None
    previous_segment: TopicSegmentPreview | None = None
    next_segment: TopicSegmentPreview | None = None

    @property
    def has_more(self) -> bool:
        """当前阅读范围内是否还有未读日块。"""
        return self.next_offset is not None


@dataclass(frozen=True)
class TopicOverview:
    """指定日期范围内某个主题的进展概览，用于主题时段目录浏览。

    Attributes:
        document_id: 正式主题文档标识。
        title: 主题标题。
        revision: 快照锁定的主题正文版本号。
        topic_identity: 主题核心定位描述。
        current_state_text: 当前主题现状概括正文。
        latest_progress_date: 命中范围内最晚日块的获知日期。
        earliest_progress_date: 命中范围内最早日块的获知日期。
        matched_block_count: 命中范围内的日块总数。
        segment_titles: 命中日块涉及的去重阶段标题元组。
        updated_at: 主题最近一次更新的 UTC 时间。
    """

    document_id: str
    title: str
    revision: int
    topic_identity: str
    current_state_text: str
    latest_progress_date: date
    earliest_progress_date: date
    matched_block_count: int
    segment_titles: tuple[str, ...]
    updated_at: datetime


@dataclass(frozen=True)
class TopicOverviewPage:
    """按范围内最新进展日期倒序分页返回的一页主题概览。

    Attributes:
        items: 当前页的主题概览列表。
        next_cursor: 仍有下一页时的翻页游标；已到末尾时为 None。
        effective_date_basis: 本次筛选实际生效的日期口径。
        fallback_reason: 发生口径回退时的原因说明；未回退时为 None。
    """

    items: tuple[TopicOverview, ...]
    next_cursor: str | None
    effective_date_basis: DateFilterKind = DateFilterKind.ACQUIRE
    fallback_reason: str | None = None


@dataclass(frozen=True)
class TopicDayBlockMatch:
    """主题字面词检索命中的单个具体日块及其所属主题元信息。

    Attributes:
        document_id: 所属主题文档标识。
        title: 所属主题标题。
        revision: 快照锁定的主题正文版本号。
        day_block: 命中关键词的单个获知日日块。
    """

    document_id: str
    title: str
    revision: int
    day_block: TopicDayBlock


@dataclass(frozen=True)
class TopicDayBlockSearchPage:
    """按获知日倒序分页返回的一页主题日块检索结果。

    Attributes:
        items: 当前页命中的主题日块结果列表。
        next_cursor: 仍有下一页时的翻页游标；已到末尾时为 None。
        effective_date_basis: 本次检索实际生效的日期筛选口径。
        fallback_reason: 发生口径回退时的原因说明；未回退时为 None。
    """

    items: tuple[TopicDayBlockMatch, ...]
    next_cursor: str | None
    effective_date_basis: DateFilterKind = DateFilterKind.ACQUIRE
    fallback_reason: str | None = None


@dataclass(frozen=True)
class TopicMemoryContent:
    """对外公开的正式主题正文，仅包含有效可见条目与可见分段。

    Attributes:
        topic: 主题名称。
        topic_identity: 主题核心定位描述。
        current_state: 整篇主题的当前现状视图。
        entries: 全部有效可见的事件与计划条目。
        segments: 主题的可见阶段切分定义；未切段时为空元组。
    """

    topic: str
    topic_identity: str
    current_state: TopicCurrentStateView
    entries: tuple[TopicEntryView, ...]
    segments: tuple[TopicSegmentView, ...] = ()

    def build_segments(self) -> tuple[TopicSegmentBlock, ...]:
        """按切点将有效条目聚合为按获知日排序的阶段与日块视图。

        无切段时视为单一阶段（序号 1），标题沿用主题名、现状沿用整题现状。

        Returns:
            按时间从早到晚排列的阶段块元组，每个日块均带 1-based 阶段序号。
        """
        entries_by_day: dict[date, list[TopicEntryView]] = {}
        for entry in self.entries:
            entries_by_day.setdefault(entry.acquire_time, []).append(entry)
        ordered_days = sorted(entries_by_day)
        if not ordered_days:
            return ()

        if not self.segments:
            blocks = tuple(
                TopicDayBlock(
                    acquire_date=day,
                    segment_index=1,
                    segment_title=self.topic,
                    entries=tuple(entries_by_day[day]),
                )
                for day in ordered_days
            )
            return (TopicSegmentBlock(
                segment_index=1,
                segment_title=self.topic,
                topic_identity=self.topic_identity,
                cut_end_date=None,
                current_state=self.current_state,
                day_blocks=blocks,
            ),)

        # 封存段按 cut_end_date 升序排列，开放尾段（cut_end_date 为 None）排在最后。
        sealed_segments = sorted(
            (segment for segment in self.segments if segment.cut_end_date is not None),
            key=lambda segment: segment.cut_end_date or date.min,
        )
        open_segments = [segment for segment in self.segments if segment.cut_end_date is None]
        ordered_segments = [*sealed_segments, *open_segments]

        buckets: list[list[date]] = [[] for _ in ordered_segments]
        for day in ordered_days:
            placed = False
            for index, segment in enumerate(ordered_segments):
                if segment.cut_end_date is None or day <= segment.cut_end_date:
                    buckets[index].append(day)
                    placed = True
                    break
            if not placed:
                buckets[-1].append(day)

        result: list[TopicSegmentBlock] = []
        segment_number = 0
        for segment, segment_days in zip(ordered_segments, buckets, strict=True):
            if not segment_days:
                continue
            segment_number += 1
            blocks = tuple(
                TopicDayBlock(
                    acquire_date=day,
                    segment_index=segment_number,
                    segment_title=segment.segment_title,
                    entries=tuple(entries_by_day[day]),
                )
                for day in segment_days
            )
            result.append(TopicSegmentBlock(
                segment_index=segment_number,
                segment_title=segment.segment_title,
                topic_identity=segment.topic_identity,
                cut_end_date=segment.cut_end_date,
                current_state=segment.current_state if segment.cut_end_date is not None else self.current_state,
                day_blocks=blocks,
            ))
        return tuple(result)

    def collect_day_blocks(self) -> tuple[TopicDayBlock, ...]:
        """按获知日从早到晚返回全部主题日块。

        Returns:
            按获知日升序排列的日块元组。
        """
        return tuple(block for segment in self.build_segments() for block in segment.day_blocks)

    def read_day_blocks(
        self,
        *,
        document_id: str,
        revision: int,
        anchor_date: date | None = None,
        direction: TopicTimelineDirection | None = None,
        offset: int = 0,
        limit: int = 10,
    ) -> TopicTimelinePage:
        """按目录入口、阶段或方向翻阅主题日块，支持一路翻到最早日块。

        - anchor_date 为 None（从目录进入）：按日期倒序从最新日块开始读取。
        - anchor_date 非空且 direction 为 None：读取该日块所在阶段的全部日块（按日期升序）。
        - BEFORE 和 AFTER 只读取相邻的一个阶段，阶段内始终按获知日升序阅读。

        Args:
            document_id: 快照中的主题标识。
            revision: 该主题在快照中锁定的正文版本。
            anchor_date: 作为翻阅起点的已展示日块获知日，从目录进入时为 None。
            direction: 相对锚点选择上一阶段或下一阶段，省略时读取所在阶段。
            offset: 当前阅读范围内已经读过的日块数。
            limit: 本次最多返回的日块数，必须为正整数。

        Returns:
            当前范围的正文和剩余日期。按阶段阅读时另附前后阶段的导航信息。

        Raises:
            ValueError: 分页参数无效，或未提供 anchor_date 却指定了 direction。
        """
        if type(limit) is not int or limit <= 0:
            raise ValueError("单次读取日块上限 limit 必须为正整数。")
        if type(offset) is not int or offset < 0:
            raise ValueError("日块偏移量 offset 必须为非负整数。")
        if anchor_date is None and direction is not None:
            raise ValueError("指定翻阅方向时必须提供 anchor_date。")

        # 先固定阅读范围。目录可跨阶段倒查，日块入口只读一个阶段。
        previous_segment = None
        next_segment = None
        if anchor_date is None:
            blocks = self.collect_day_blocks()[::-1]
        else:
            segments = self.build_segments()
            index = self._find_segment_index(segments, anchor_date, direction)
            blocks = () if index is None else segments[index].day_blocks
            # 导航以实际打开的阶段为中心，读完本阶段也可以继续切换。
            if index is not None and index > 0:
                previous_segment = segments[index - 1].preview()
            if index is not None and index + 1 < len(segments):
                next_segment = segments[index + 1].preview()

        # 续读只推进范围内的位置，最后一页即使没填满也不从下一阶段补齐。
        end = offset + limit
        remaining_count = max(0, len(blocks) - end)
        # 目录是倒序，阶段是正序。预览的日期范围统一从早到晚。
        remaining_start_date = None
        remaining_end_date = None
        if remaining_count:
            remaining_start_date, remaining_end_date = sorted(
                (blocks[end].acquire_date, blocks[-1].acquire_date)
            )
        return TopicTimelinePage(
            document_id=document_id, title=self.topic, revision=revision,
            day_blocks=blocks[offset:end], next_offset=end if remaining_count else None,
            remaining_count=remaining_count,
            remaining_start_date=remaining_start_date, remaining_end_date=remaining_end_date,
            previous_segment=previous_segment, next_segment=next_segment,
        )

    @staticmethod
    def _find_segment_index(
        segments: tuple[TopicSegmentBlock, ...], anchor_date: date, direction: TopicTimelineDirection | None,
    ) -> int | None:
        """根据已展示日块定位一个可见阶段。

        Args:
            segments: 当前快照按时间排列的可见阶段。
            anchor_date: 原始命中日块的获知日。
            direction: 相对该日块所在阶段的切换方向。

        Returns:
            目标阶段的零基下标。锚点不存在或没有相邻阶段时返回 None。
        """
        for index, segment in enumerate(segments):
            if not any(block.acquire_date == anchor_date for block in segment.day_blocks):
                continue

            # 第一阶段向前不能用负下标，否则会绕回最后一个阶段。
            if direction == TopicTimelineDirection.BEFORE:
                return index - 1 if index > 0 else None
            if direction == TopicTimelineDirection.AFTER:
                return index + 1 if index + 1 < len(segments) else None
            return index
        return None

    def build_overview(
        self,
        *,
        document_id: str,
        revision: int,
        updated_at: datetime,
        start_date: date | None = None,
        end_date: date | None = None,
        date_basis: DateFilterKind = DateFilterKind.ACQUIRE,
    ) -> TopicOverview | None:
        """生成主题在指定日期范围和口径下的进展概览，无命中时返回 None。

        Args:
            document_id: 正式主题标识。
            revision: 快照锁定的主题正文版本号。
            updated_at: 快照中记录的更新时间。
            start_date: 可选起始日期（含当天）。
            end_date: 可选结束日期（含当天）。
            date_basis: 日期筛选口径（获知日或发生日）。

        Returns:
            命中的主题时段概览；该范围内无进展日块时返回 None。
        """
        matched = tuple(
            block for block in self.collect_day_blocks()
            if block.matches_date_range(start_date, end_date, date_basis)
        )
        if not matched:
            return None
        segment_titles = tuple(dict.fromkeys(block.segment_title for block in matched))
        return TopicOverview(
            document_id=document_id,
            title=self.topic,
            revision=revision,
            topic_identity=self.topic_identity,
            current_state_text=self.current_state.text,
            latest_progress_date=matched[-1].acquire_date,
            earliest_progress_date=matched[0].acquire_date,
            matched_block_count=len(matched),
            segment_titles=segment_titles,
            updated_at=updated_at,
        )


@dataclass(frozen=True)
class TopicMemoryDetail:
    """单个正式主题的公开详情。

    Attributes:
        document_id: 正式主题文档标识。
        character_id: 主题所属角色标识。
        title: 主题标题。
        revision: 快照锁定的主题正文版本号。
        updated_at: 主题最近一次更新的 UTC 时间。
        document: 剔除内部来源与证据后的主题正文。
        kind: 固定为主题文档类型。
    """

    document_id: str
    character_id: str
    title: str
    revision: int
    updated_at: datetime
    document: TopicMemoryContent
    kind: MemoryDocumentKind = MemoryDocumentKind.TOPIC
