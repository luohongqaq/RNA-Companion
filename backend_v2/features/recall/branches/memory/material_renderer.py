"""把快照中的正式记忆整理成选材模型可以阅读的文本。

列表、展开与关键词工具复用相同的正文格式，分页与截断由工具按剩余预算决定。
"""

from contracts.memory import DailyMemoryDetail, EventCardMemoryListItem, TopicOverview


class MemoryMaterialRenderer:
    """按记忆类型渲染日记正文、事件目录和主题概览。"""

    @staticmethod
    def render_daily(detail: DailyMemoryDetail, *, user_appellation: str = "对方") -> str:
        """复用正式日记领域对象的公开渲染方法输出完整 Markdown 正文。

        Args:
            detail: 固定快照下读取的日记详情。
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            不含内部来源与证据原话的完整日记正文。
        """
        return detail.document.render(user_appellation=user_appellation)

    @staticmethod
    def render_event_catalog(item: EventCardMemoryListItem) -> str:
        """将独立事件目录项渲染为简短目录条目，引导模型按需 `expand`。

        Args:
            item: 独立事件目录项。

        Returns:
            含获知日与标题的目录文本。
        """
        return f"【独立事件目录】{item.acquire_date.isoformat()}《{item.title}》（如需查看完整经过请调用 expand）"

    @staticmethod
    def render_topic_overview(overview: TopicOverview) -> str:
        """将主题时段概览渲染为模型易读的中文概览文本。

        Args:
            overview: 指定日期范围内的主题概览对象。

        Returns:
            包含主题名、边界、现状、日期跨度、日块数和阶段标题的概览文本。
        """
        lines = [
            f"【主题概览】《{overview.title}》",
            f"范围：{overview.earliest_progress_date.isoformat()} ~ {overview.latest_progress_date.isoformat()}（共 {overview.matched_block_count} 个日块）",
            f"主题边界：{overview.topic_identity}",
            f"当前现状：{overview.current_state_text}",
        ]
        if overview.segment_titles:
            lines.append(f"涉及阶段：{' / '.join(overview.segment_titles)}")
        return "\n".join(lines)
