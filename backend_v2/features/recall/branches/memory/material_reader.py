"""将固定快照下的语义命中还原为受单份预算限制的预览材料。

由 `SemanticSearchToolHandler` 在取得语义命中后调用。本读取器只负责按快照版本
读取独立事件卡与主题正文、提取发生日并裁剪为 ≤ 600 Token 的预览材料，
不持有向量检索回调；正式编号与整页预算由选材工具处理器负责。
"""

from collections.abc import Awaitable, Callable
from dataclasses import replace

from contracts.memory import (
    EventCardMemoryContent, EventCardMemoryDetail, SemanticMemoryHit, SemanticMemoryKind,
    SnapshotUnavailableError, TopicDayBlock, TopicMemoryDetail,
)
from shared.tokens import TokenCounter

from .domain.search import SearchMaterial
from .domain.tools import SelectionKind

ReadEvent = Callable[[str, int, str], Awaitable[EventCardMemoryDetail]]
ReadTopic = Callable[[str, int, str], Awaitable[TopicMemoryDetail]]

# 只限制搜索预览正文。展开与总结仍按原快照取完整材料。
MAX_PREVIEW_TOKENS = 600


class RecallMaterialReader:
    """把语义检索命中从固定快照还原成单份限长预览材料。"""

    def __init__(
        self, read_event: ReadEvent, read_topic: ReadTopic, counter: TokenCounter,
    ) -> None:
        """注入固定快照正文读取回调与本地分词计数器。

        Args:
            read_event: 读取独立事件卡的回调。
            read_topic: 读取指定版本主题的回调。
            counter: 选材模型使用的本地分词计数器。
        """
        self._read_event = read_event
        self._read_topic = read_topic
        self._counter = counter

    async def read_materials(
        self,
        character_id: str,
        snapshot_version: int,
        hit: SemanticMemoryHit,
        *,
        user_appellation: str = "对方",
        event_cache: dict[str, EventCardMemoryDetail] | None = None,
        topic_cache: dict[str, TopicMemoryDetail] | None = None,
    ) -> tuple[SearchMaterial, ...]:
        """从一次命中恢复一张事件卡、若干获知日日块或独立概览。

        传入 `event_cache` / `topic_cache` 时，同一次检索中同一主题的多个日块或概览
        只回表读取 SQLite 一次，避免重复查询相同版本。

        Args:
            character_id: 本轮角色。
            snapshot_version: 搜索时固定的目录版本。
            hit: 保存的命中位置。
            user_appellation: 角色对用户的称呼，默认“对方”。
            event_cache: 可选的单次检索事件卡详情内存缓存。
            topic_cache: 可选的单次检索主题详情内存缓存。

        Returns:
            同日多个命中合为一个日块，保留获知日与发生日用于筛选及关联日记。
        """
        if hit.kind is SemanticMemoryKind.EVENT:
            detail = event_cache.get(hit.document_id) if event_cache is not None else None
            if detail is None:
                detail = await self._read_event(character_id, snapshot_version, hit.document_id)
                if event_cache is not None:
                    event_cache[hit.document_id] = detail
            if detail.revision != hit.revision:
                raise SnapshotUnavailableError("事件卡命中与当前阅读版本不一致")
            content, truncated = self._preview(detail.document, hit, user_appellation=user_appellation)
            occurrence_dates = tuple(
                dict.fromkeys(
                    entry.occurrence_time
                    for entry in detail.document.entries
                    if entry.occurrence_time is not None
                    and (not hit.matched_entry_ids or entry.entry_id in hit.matched_entry_ids)
                )
            )
            return (SearchMaterial(
                hit.document_id, hit.revision, SelectionKind.EVENT, detail.title,
                detail.acquire_date, content, truncated,
                occurrence_dates=occurrence_dates,
            ),)

        topic = topic_cache.get(hit.document_id) if topic_cache is not None else None
        if topic is None:
            topic = await self._read_topic(character_id, snapshot_version, hit.document_id)
            if topic_cache is not None:
                topic_cache[hit.document_id] = topic
        if topic.revision != hit.revision:
            raise SnapshotUnavailableError("主题命中与当前阅读版本不一致")
        document = topic.document
        if not hit.matched_dates:
            # 只命中背景时不挑一个无关日期冒充事实，也不自动附带日记。
            lines = []
            for number in hit.matched_segments:
                if 1 <= number <= len(document.segments):
                    segment = document.segments[number - 1]
                    lines.append(f"{segment.segment_title}｜{segment.topic_identity}")
                    if segment.current_state:
                        lines.append(segment.current_state.text)
            lines.extend((document.topic_identity, document.current_state.text))
            content, truncated = self._clip("\n".join(lines))
            return (SearchMaterial(
                hit.document_id, hit.revision, SelectionKind.TOPIC_OVERVIEW, topic.title,
                None, content, truncated,
            ),)

        # 使用检索相关性确定日块顺序，同一天内按原时间线阅读。
        blocks = {block.acquire_date: block for block in document.collect_day_blocks()}
        materials = []
        for day in hit.matched_dates:
            block = blocks[day]
            content, truncated = self._preview(block, hit, topic.title, user_appellation=user_appellation)
            occurrence_dates = tuple(
                dict.fromkeys(
                    entry.occurrence_time
                    for entry in block.entries
                    if entry.occurrence_time is not None
                    and entry.entry_id in hit.matched_entry_ids
                )
            )
            materials.append(SearchMaterial(
                hit.document_id, hit.revision, SelectionKind.TOPIC_DAY, topic.title,
                day, content, truncated, block.segment_index,
                occurrence_dates=occurrence_dates,
            ))
        return tuple(materials)

    def _preview(
        self, source: EventCardMemoryContent | TopicDayBlock, hit: SemanticMemoryHit,
        topic_title: str | None = None,
        *,
        user_appellation: str = "对方",
    ) -> tuple[str, bool]:
        """完整材料放不下时，按命中顺序优先保留相关条目。

        Args:
            source: 事件卡正文或主题日块。
            hit: 包含匹配条目标识的命中。
            topic_title: 渲染主题日块时附带的名称。
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            限长正文以及是否需要展开才能读全。
        """
        full = (
            source.render(user_appellation=user_appellation)
            if topic_title is None
            else source.render(topic_title, user_appellation=user_appellation)
        )
        if self._counter.count(full) <= MAX_PREVIEW_TOKENS:
            return full, False

        entries = {entry.entry_id: entry for entry in source.entries}
        matches = tuple(entries[key] for key in hit.matched_entry_ids if key in entries)
        if not matches:
            return self._clip(full)
        focused = replace(source, entries=matches)
        text = (
            focused.render(user_appellation=user_appellation)
            if topic_title is None
            else focused.render(topic_title, user_appellation=user_appellation)
        )
        preview, _ = self._clip(text)
        return preview, True

    def _clip(self, text: str) -> tuple[str, bool]:
        """单条命中超长时，调用分词器一步定位不超过单份预览预算的前缀。

        Args:
            text: 概览或已优先保留命中的正文。

        Returns:
            不超单份预算的文本和截断标记。
        """
        end_index = self._counter.find_prefix_end(text, MAX_PREVIEW_TOKENS)
        if end_index >= len(text):
            return text, False
        return text[:end_index], True
