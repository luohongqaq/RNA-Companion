"""定义记忆向量索引的写入、检索与维护端口。

事件与主题生成器的索引阶段通过本端口写入并确认向量，关联检索通过本端口做
稠密向量粗排，均不直接依赖 Qdrant 客户端。具体实现放在 `qdrant_index_store.py`。
"""

from abc import ABC, abstractmethod
from collections.abc import Sequence

from ..domain.event.card import EventCard
from ..domain.event.retrieval import EventRecallConfig, EventVectorGroup
from ..domain.index_representation import EventIndexDocument
from ..domain.topic.index_representation import TopicIndexDocument
from ..domain.topic.retrieval import TopicRecallConfig, TopicVectorGroup


class MemoryIndexStore(ABC):
    """管理记忆向量集合的写入与稠密检索。"""

    @abstractmethod
    async def index_topics(self, documents: Sequence[TopicIndexDocument]) -> None:
        """写入尚未激活的主题候选点。

        Args:
            documents: 已审核的分段主题版本。
        """

    @abstractmethod
    async def index_event_cards(self, documents: Sequence[EventIndexDocument]) -> None:
        """编码并确认写入一批事件卡的向量分区。

        同一版本的重复调用必须幂等。空序列直接返回，不触发外部调用。

        Args:
            documents: 需要写入向量的事件卡版本快照及分区。

        Raises:
            TemporaryFailure: 外部编码或向量库暂时不可用，允许后台退避重试。
            PermanentFailure: 输入参数非法或向量维度不匹配，停止自动重试。
        """

    @abstractmethod
    async def search_event_cards(
        self,
        queries: Sequence[EventCard],
        *,
        versions: Sequence[str],
        config: EventRecallConfig,
        exclude_card_ids: Sequence[str] = (),
    ) -> tuple[EventVectorGroup, ...]:
        """按名称和正文块双路检索同角色的历史事件卡粗排候选。

        Args:
            queries: 本批同角色的查询事件卡。
            versions: SQLite 允许的正式版本键。
            config: 单路取数和合并上限配置。
            exclude_card_ids: 需额外排除的卡片标识，查询卡自身始终排除。

        Returns:
            与 queries 顺序一一对应的粗排命中分组。
        """

    @abstractmethod
    async def search_topics(
        self,
        queries: Sequence[EventCard],
        *,
        versions: Sequence[str],
        config: TopicRecallConfig,
    ) -> tuple[TopicVectorGroup, ...]:
        """直接检索同角色的历史主题粗排候选。

        Args:
            queries: 本批同角色的查询事件卡。
            versions: SQLite 允许的正式版本键。
            config: 单路取数和合并上限配置。

        Returns:
            与 queries 顺序一一对应的主题粗排命中分组。
        """

    @abstractmethod
    async def reset_collections(self) -> None:
        """清空并按当前编码器维度重建事件与主题向量集合。

        适用于全量索引重建、向量库损坏恢复以及更换嵌入模型或维度。

        Raises:
            TemporaryFailure: 向量库暂时不可用或重建集合失败。
        """

    @abstractmethod
    async def delete_character_points(self, character_id: str) -> None:
        """删除指定角色在事件与主题集合中的全部向量点。

        集合尚不存在时静默跳过，不触发重建。

        Args:
            character_id: 需要清理旧向量点的角色标识。

        Raises:
            TemporaryFailure: 向量库暂时不可用或删除未确认完成。
        """
