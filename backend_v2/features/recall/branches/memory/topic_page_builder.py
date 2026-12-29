"""将主题时间线的续读位置和相邻阶段提示整理成选材工具结果。

调用方负责给本页正文编号和编码游标。预览仅用于选方向，不注册材料编号。
"""

from contracts.memory import TopicSegmentPreview, TopicTimelinePage

from .domain.tools import MemoryKind, MemoryPreview, RecallItem, RecallPage, RemainingMaterials


class TopicPageBuilder:
    """区分继续阅读当前范围和切换到相邻阶段。"""

    @classmethod
    def build(
        cls, page: TopicTimelinePage, *, items: tuple[RecallItem, ...], next_cursor: str | None,
    ) -> RecallPage:
        """组装一次主题展开的模型可见结果。

        Args:
            page: 固定快照下读取的主题页。
            items: 已分配本轮编号的本页日块。
            next_cursor: 调用方根据原查询和下一页位置生成的游标。

        Returns:
            带未读日期范围和相邻阶段简介的结果。
        """
        remaining = None
        if page.remaining_count:
            preview = MemoryPreview(
                kind=MemoryKind.TOPIC, title=page.title,
                start_date=page.remaining_start_date, end_date=page.remaining_end_date,
                block_count=page.remaining_count,
            )
            remaining = RemainingMaterials(remaining_count=page.remaining_count, previews=(preview,))

        # 相邻阶段不计入当前查询剩余量，也不依赖当前页是否有续读游标。
        return RecallPage(
            items=items, next_cursor=next_cursor, remaining=remaining,
            previous_segment=cls._segment_preview(page.title, page.previous_segment),
            next_segment=cls._segment_preview(page.title, page.next_segment),
        )

    @staticmethod
    def _segment_preview(title: str, segment: TopicSegmentPreview | None) -> MemoryPreview | None:
        """提取相邻阶段的导航信息。

        Args:
            title: 所属主题名称。
            segment: 相邻阶段的公开简介。

        Returns:
            不含正文的预览，没有相邻阶段时返回 None。
        """
        if segment is None:
            return None
        return MemoryPreview(
            kind=MemoryKind.TOPIC, title=title, segment_title=segment.segment_title,
            segment_description=segment.description, start_date=segment.start_date,
            end_date=segment.end_date, block_count=segment.block_count,
        )
