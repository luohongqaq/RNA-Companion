"""从已发布的事件卡和主题重建向量索引。

当向量库损坏、需要清理旧版残留点或更换嵌入模型与向量维度时，由运行时或运维
入口调用本服务。服务先读库并校验全部正式文档指纹，确认真源无损后再清理目标
集合或指定角色点并分批回写向量，避免校验失败时误删现有索引。
"""

from collections.abc import Iterator, Sequence
from typing import TypeVar

from contracts.memory import IndexRebuildResult

from .domain.index_representation import EventIndexDocument
from .domain.topic.index_representation import TopicIndexDocument
from .vector.index_store import MemoryIndexStore
from .memory_store import MemoryStore


_T = TypeVar("_T")


def _batched(items: Sequence[_T], batch_size: int) -> Iterator[Sequence[_T]]:
    """按固定批次切分序列，避免单次重建请求过大。

    Args:
        items: 待分批的索引文档序列。
        batch_size: 每批最多包含的文档数。

    Yields:
        连续切片视图。
    """
    for start in range(0, len(items), batch_size):
        yield items[start:start + batch_size]


class MemoryIndexRebuildService:
    """从 SQLite 正式事件卡和主题重建 Qdrant 向量索引。"""

    def __init__(
        self,
        store: MemoryStore,
        index_store: MemoryIndexStore,
        *,
        batch_size: int = 32,
    ) -> None:
        """绑定 SQLite 记忆仓储与向量索引仓储端口。

        Args:
            store: 提供正式事件卡和主题只读查询的记忆仓储。
            index_store: 负责清理和写入向量的索引仓储端口。
            batch_size: 单次写入向量库的文档批量上限。

        Raises:
            ValueError: 批量上限不是正整数。
        """
        if batch_size <= 0:
            raise ValueError("batch_size 必须为正整数")
        self._store = store
        self._index_store = index_store
        self._batch_size = batch_size

    async def rebuild(self, *, character_id: str | None = None) -> IndexRebuildResult:
        """重建全库或单个角色的事件卡与主题向量索引。

        全量重建会删除并按当前编码器维度重建两个集合；单角色重建仅删除该角色
        的旧向量点，不影响其他角色。SQLite 读库与指纹校验在清理向量之前完成。

        Args:
            character_id: 指定角色标识时仅重建该角色，省略时全量重建。

        Returns:
            本次重建的事件卡数、主题数及写入的向量分区点数。
        """
        cards = await self._store.list_indexable_event_cards(character_id=character_id)
        topics = await self._store.list_indexable_topics(character_id=character_id)

        event_docs = tuple(
            EventIndexDocument.from_card(
                item.card,
                acquire_date=item.acquire_date,
                revision=item.revision,
            )
            for item in cards
        )
        topic_docs = tuple(TopicIndexDocument.from_published(item) for item in topics)

        if character_id is None:
            await self._index_store.reset_collections()
        else:
            await self._index_store.delete_character_points(character_id)

        for batch in _batched(event_docs, self._batch_size):
            await self._index_store.index_event_cards(batch)
        for batch in _batched(topic_docs, self._batch_size):
            await self._index_store.index_topics(batch)

        return IndexRebuildResult(
            event_cards=len(event_docs),
            topics=len(topic_docs),
            event_points=sum(len(doc.sections) for doc in event_docs),
            topic_points=sum(len(doc.sections) for doc in topic_docs),
            character_id=character_id,
        )
