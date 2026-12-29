"""定义固定快照的目录、关键词和语义检索请求及命中位置。

召回模块按返回顺序保存标识，通过原快照展开日块或概览。这里不分配模型编号。
"""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from .common import DateFilterKind


@dataclass(frozen=True)
class SnapshotListRequest:
    """在角色的固定快照中浏览目录，游标由 Memory 签发，日期包含两端。

    日记和独立事件目录按归属日查询，主题概览支持指定日期口径。
    """

    character_id: str
    snapshot_version: int
    start_date: date | None = None
    end_date: date | None = None
    date_basis: DateFilterKind = DateFilterKind.ACQUIRE
    cursor: str | None = None
    limit: int = 20


@dataclass(frozen=True)
class KeywordSearchRequest(SnapshotListRequest):
    """在目录条件上增加字面词，日记和主题日块必须至少指定一个词。"""

    literal_terms: tuple[str, ...] = ()


class SemanticMemoryKind(StrEnum):
    """参与向量检索的两种正式材料，日记只支持日期和字面查询。"""

    EVENT = "event"
    TOPIC = "topic"


@dataclass(frozen=True)
class SemanticSearchRequest:
    """在角色的固定快照中按语义、类型和日期范围检索。

    日期上下界均包含当天，缺省时不限制对应方向。默认同时搜索独立事件和主题。
    """

    character_id: str
    snapshot_version: int
    query: str
    kinds: tuple[SemanticMemoryKind, ...] = (SemanticMemoryKind.EVENT, SemanticMemoryKind.TOPIC)
    start_date: date | None = None
    end_date: date | None = None
    date_basis: DateFilterKind = DateFilterKind.ACQUIRE


@dataclass(frozen=True)
class SemanticMemoryHit:
    """单条在线语义检索命中，按精排分排序。

    分别对应一张独立事件卡、某个主题的单个获知日日块或独立参与精排的主题概览。
    阶段序号从 1 开始，对应本版可见阶段。

    Attributes:
        kind: 命中的正式材料类型，取值为 event 或 topic。
        document_id: 命中的事件卡或主题文档标识。
        revision: 命中文档在快照中的正文版本号。
        matched_entry_ids: 本次语义命中关联的条目 ID 元组。
        matched_dates: 命中的获知日期元组；纯主题概览命中时为空。
        matched_segments: 命中的可见阶段 1-based 序号元组；独立事件卡时为空。
        overview_matched: 是否通过主题概览而非具体日块命中。
    """

    kind: SemanticMemoryKind
    document_id: str
    revision: int
    matched_entry_ids: tuple[str, ...]
    matched_dates: tuple[date, ...]
    matched_segments: tuple[int, ...]
    overview_matched: bool
