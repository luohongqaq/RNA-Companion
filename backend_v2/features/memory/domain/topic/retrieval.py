"""定义主题召回的配置、向量命中与事件卡导航结果。

关联检索合并主题直接命中与已绑定事件卡提供的线索，再核对正式版本并精排。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class TopicRecallConfig:
    """历史主题关联检索的召回池、粗排与精排截断上限。

    Attributes:
        pools: 参与检索的向量召回池名称元组。
        fetch_limit: 每个检索分区最多向 Qdrant 取回的粗排点数。
        direct_limit: 直接主题向量检索去重后的上限。
        candidate_limit: 合并 LINKED 导航去重后送入精排的候选上限。
        limit: 精排截断后最终返回的主题上限。
    """

    pools: tuple[str, ...] = ("hot",)
    fetch_limit: int = 25
    direct_limit: int = 15  # 直接主题检索去重后的上限。
    candidate_limit: int = 20  # 合并 LINKED 导航去重后送入重排的上限。
    limit: int = 5  # 精排截断后最终返回的主题上限。


@dataclass(frozen=True)
class TopicVectorHit:
    """Qdrant 返回的单条主题粗排命中，尚待 SQLite 核对正式版本。

    Attributes:
        source_card_id: 发起检索的源事件卡标识。
        topic_id: 命中的候选主题标识。
        revision: 向量点 payload 记录的正文版本号。
        score: 向量相似度粗排得分。
        paths: 命中的向量通道名称元组。
    """

    source_card_id: str
    topic_id: str
    revision: int
    score: float
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class TopicVectorGroup:
    """单张查询卡在 Qdrant 中得到的一组主题粗排命中。

    Attributes:
        source_card_id: 发起检索的源事件卡标识。
        hits: 去重排序后的主题向量命中元组。
        truncated: 命中数量是否因达到上限而被截断。
    """

    source_card_id: str
    hits: tuple[TopicVectorHit, ...]
    truncated: bool = False


@dataclass(frozen=True)
class LinkedTopicNavigation:
    """通过历史 LINKED 事件卡导航得到的关联主题线索。

    Attributes:
        source_card_id: 发起检索的源事件卡标识。
        topic_scores: 导航得到的 `(topic_id, score)` 元组序列。
        truncated: 导航结果是否因达到上限而被截断。
    """

    source_card_id: str
    topic_scores: tuple[tuple[str, float], ...]
    truncated: bool = False
