"""定义事件卡召回的配置、向量命中、正式记录和排序结果。

关联检索先用轻量命中回表核对状态与版本，再将精排后的历史暂存卡交给主题取材。
已绑定卡的主题导航线索由主题领域维护。
"""

from dataclasses import dataclass
from datetime import date

from .card import CardState, EventCard


@dataclass(frozen=True)
class EventRecallConfig:
    """事件卡关联检索的召回池、粗排与精排上限。

    Attributes:
        pools: 参与检索的记忆池名称元组。
        fetch_limit: 每个检索分区最多向 Qdrant 取回的粗排点数。
        candidate_limit: 粗排去重后进入回表核对与精排的候选上限。
        rerank_limit: 精排截断后交付给模型的历史 STAGED 事件卡上限。
    """

    pools: tuple[str, ...] = ("hot",)
    fetch_limit: int = 25  # 每个检索分区最多向 Qdrant 取回的点数。
    candidate_limit: int = 25  # 粗排去重后进入回表与重排的上限。
    rerank_limit: int = 8  # 精排截断后交付给模型的历史 STAGED 事件卡上限。


@dataclass(frozen=True)
class EventVectorHit:
    """Qdrant 返回的单条事件卡粗排命中，尚待 SQLite 核对正式版本。

    Attributes:
        source_card_id: 发起本次向量查询的源事件卡标识。
        card_id: 命中的候选历史事件卡标识。
        revision: 向量点 payload 中记录的正文版本号。
        score: Qdrant 返回的向量相似度得分。
        paths: 命中的向量通道名称元组。
    """

    source_card_id: str
    card_id: str
    revision: int
    score: float
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class EventVectorGroup:
    """单张查询卡在 Qdrant 中得到的一组粗排命中。

    Attributes:
        source_card_id: 发起本次查询的源事件卡标识。
        hits: 去重排序后的向量命中元组。
        truncated: 命中数量是否因达到上限而被截断。
    """

    source_card_id: str
    hits: tuple[EventVectorHit, ...]
    truncated: bool = False


@dataclass(frozen=True)
class StoredEventCardRecord:
    """SQLite 回表核对后的正式事件卡记录，含当前状态与主题归属。

    Attributes:
        card_id: 正式事件卡标识。
        character_id: 所属角色标识。
        revision: 当前正式正文版本号。
        content_hash: 当前正文内容指纹。
        state: 卡片生命周期状态（如 staged 或 linked）。
        linked_topic_id: 已归属的主题标识；独立卡片时为 None。
        acquire_date: 卡片获知日期。
        card: 还原后的正式事件卡正文对象。
        pending_delta_ids: 读取时已存在、允许一并接管的待处理增量标识元组。
        pool: 卡片所在的检索池名称。
    """

    card_id: str
    character_id: str
    revision: int
    content_hash: str
    state: CardState
    linked_topic_id: str | None
    acquire_date: date | None
    card: EventCard
    pending_delta_ids: tuple[str, ...] = ()  # 只允许接管读取这张历史卡时已经存在的增量。
    pool: str = "hot"


@dataclass(frozen=True)
class RelatedEventCard:
    """通过回表核对和重排后的历史独立事件卡参考项。

    Attributes:
        record: 核对后的正式事件卡记录。
        dense_score: 粗排向量相似度得分。
        rerank_score: 精排模型给出的相关性得分。
        paths: 命中该卡片的检索通道名称元组。
    """

    record: StoredEventCardRecord
    dense_score: float
    rerank_score: float
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class RelatedEventRecall:
    """单张待处理事件卡关联到的历史 STAGED 独立事件卡集合。

    Attributes:
        source_card_id: 发起检索的源事件卡标识。
        historical_event_cards: 精排后的关联历史独立事件卡元组。
        truncated: 召回结果是否因达到上限而被截断。
    """

    source_card_id: str
    historical_event_cards: tuple[RelatedEventCard, ...]
    truncated: bool = False
