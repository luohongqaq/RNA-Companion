"""定义事件卡与主题共用的精排输入和输出。

召回流程提供文本和粗排分，精排端口通过候选标识返回排序结果。
"""

from collections.abc import Sequence
from dataclasses import dataclass

from contracts.memory import SemanticMemoryHit

from .snapshot import SnapshotMemoryType


@dataclass(frozen=True)
class SnapshotIndexVersions:
    """同一角色目录版本下允许参与在线粗排的独立事件卡和主题版本键。

    Attributes:
        events: 允许参与粗排的独立事件卡 `document_id:revision` 版本键元组。
        topics: 允许参与粗排的主题 `document_id:revision` 版本键元组。
    """

    events: tuple[str, ...]
    topics: tuple[str, ...]


@dataclass(frozen=True)
class SnapshotVectorHit:
    """一处向量命中。正文通过永久条目标识回表，概览通过分区键定位。

    Attributes:
        kind: 命中的快照记忆类型（event 或 topic）。
        document_id: 命中的文档标识。
        revision: 命中向量点记录的正文版本号。
        section_key: 命中的分区键。
        score: 粗排向量相似度得分。
        entry_ids: 该命中分区关联的永久条目标识元组。
    """

    kind: SnapshotMemoryType
    document_id: str
    revision: int
    section_key: str
    score: float
    entry_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RerankCandidate:
    """送入重排端口的单条候选文本。

    Attributes:
        candidate_id: 候选唯一标识，用于回填重排得分。
        text: 送入精排模型比较的候选文本。
        dense_score: 粗排阶段的向量相似度得分。
    """

    candidate_id: str
    text: str
    dense_score: float


@dataclass(frozen=True)
class RerankResult:
    """重排端口返回的单条排序结果。

    Attributes:
        candidate_id: 对应的候选唯一标识。
        score: 精排模型给出的相关性得分。
    """

    candidate_id: str
    score: float


@dataclass(frozen=True)
class SemanticSearchCandidate:
    """精排前的单条在线语义检索候选，绑定命中定位、代表粗排分与精排文本。

    Attributes:
        hit: 关联的语义命中快照定位对象。
        dense_score: 该候选的代表粗排得分。
        rerank_text: 拼接后送入精排模型的文本内容。
    """

    hit: SemanticMemoryHit
    dense_score: float
    rerank_text: str


@dataclass(frozen=True)
class SemanticRerankInput:
    """将精排模型使用的临时编号与本批候选一一对应。"""

    candidates: tuple[RerankCandidate, ...]
    candidate_by_id: dict[str, SemanticSearchCandidate]

    @classmethod
    def from_candidates(cls, candidates: Sequence[SemanticSearchCandidate]) -> "SemanticRerankInput":
        """给每份独立材料分配编号，同一文档的不同条目分别打分。

        Args:
            candidates: 两轮名额分配后入选的材料。

        Returns:
            模型输入和得分回填时使用的编号表。
        """
        inputs = []
        candidate_by_id = {}
        for index, candidate in enumerate(candidates):
            hit = candidate.hit
            candidate_id = f"{index}:{hit.kind.value}:{hit.document_id}"
            candidate_by_id[candidate_id] = candidate
            inputs.append(RerankCandidate(candidate_id, candidate.rerank_text, candidate.dense_score))
        return cls(candidates=tuple(inputs), candidate_by_id=candidate_by_id)
