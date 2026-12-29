"""定义日记、主题、独立事件和用户画像的只读 HTTP 响应模型。

全部采用强类型 Pydantic 模型从业务契约 dataclass 转换，不暴露内部证据或草稿字段。
"""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from contracts.memory import MemoryDocumentKind


class _MemoryResponse(BaseModel):
    """允许直接从业务契约 dataclass 构造响应模型。"""

    model_config = ConfigDict(from_attributes=True)


class DailyMemoryListItemResponse(_MemoryResponse):
    """正式日记列表项，按归属日期倒序排列。

    Attributes:
        document_id: 正式日记文档标识。
        kind: 固定为日记文档类型。
        memory_date: 日记归属日期。
        title: 日记标题。
        revision: 当前正式正文版本号。
        updated_at: 最近更新时间。
    """

    document_id: str
    kind: Literal[MemoryDocumentKind.DAILY] = MemoryDocumentKind.DAILY
    memory_date: date
    title: str
    revision: int
    updated_at: datetime


class TopicMemoryListItemResponse(_MemoryResponse):
    """正式主题列表项，按更新时间倒序排列。

    Attributes:
        document_id: 正式主题文档标识。
        kind: 固定为主题文档类型。
        title: 主题标题。
        revision: 当前正式正文版本号。
        updated_at: 最近更新时间。
    """

    document_id: str
    kind: Literal[MemoryDocumentKind.TOPIC] = MemoryDocumentKind.TOPIC
    title: str
    revision: int
    updated_at: datetime


class DailyMemoryPageResponse(_MemoryResponse):
    """一页正式日记及下一页游标。

    Attributes:
        items: 当前页日记摘要列表。
        next_cursor: 下一页翻页游标；已到末尾时为 None。
    """

    items: list[DailyMemoryListItemResponse]
    next_cursor: str | None


class TopicMemoryPageResponse(_MemoryResponse):
    """一页正式主题及下一页游标。

    Attributes:
        items: 当前页主题摘要列表。
        next_cursor: 下一页翻页游标；已到末尾时为 None。
    """

    items: list[TopicMemoryListItemResponse]
    next_cursor: str | None


class DailyMomentResponse(_MemoryResponse):
    """日记中的单条重要时刻。

    Attributes:
        kind: 重要时刻分类标签。
        text: 公开时刻正文。
    """

    kind: str
    text: str


class DailyProfileFactResponse(_MemoryResponse):
    """日记中的单条人物事实。

    Attributes:
        kind: 人物事实分类标签。
        text: 公开事实正文。
    """

    kind: str
    text: str


class DailyIntentionResponse(_MemoryResponse):
    """日记中的单条意向记录。

    Attributes:
        owner: 意向主体（user、character 或 both）。
        certainty: 意向确定度标签。
        status: 当前状态（open、completed 或 cancelled）。
        text: 公开意向正文。
        target_date: 可选目标日期。
    """

    owner: str
    certainty: str
    status: str
    text: str
    target_date: date | None = None


class DailyCommitmentResponse(_MemoryResponse):
    """日记中的单条承诺记录。

    Attributes:
        owner: 承诺主体（user、character 或 both）。
        status: 履约状态（open、completed 或 cancelled）。
        text: 公开承诺正文。
        target_date: 可选目标日期。
    """

    owner: str
    status: str
    text: str
    target_date: date | None = None


class DailyReflectionResponse(_MemoryResponse):
    """日记中的单条反思记录。

    Attributes:
        text: 公开反思正文。
    """

    text: str


class DailyMemoryContentResponse(_MemoryResponse):
    """正式日记的公开正文。

    Attributes:
        memory_date: 日记归属日期。
        title: 日记标题。
        memorable_moments: 值得记住的时刻列表。
        profile_facts: 长期事实列表。
        intentions: 想做与打算列表。
        commitments: 明确承诺列表。
        reflections: 我的反思列表。
    """

    memory_date: date
    title: str
    memorable_moments: list[DailyMomentResponse]
    profile_facts: list[DailyProfileFactResponse]
    intentions: list[DailyIntentionResponse]
    commitments: list[DailyCommitmentResponse]
    reflections: list[DailyReflectionResponse]


class DailyMemoryDetailResponse(_MemoryResponse):
    """单篇正式日记的公开详情。

    Attributes:
        document_id: 正式日记文档标识。
        character_id: 所属角色标识。
        kind: 固定为日记文档类型。
        memory_date: 日记归属日期。
        title: 日记标题。
        revision: 正文版本号。
        updated_at: 最近更新时间。
        document: 公开日记正文对象。
    """

    document_id: str
    character_id: str
    kind: Literal[MemoryDocumentKind.DAILY] = MemoryDocumentKind.DAILY
    memory_date: date
    title: str
    revision: int
    updated_at: datetime
    document: DailyMemoryContentResponse


class TopicCurrentStateResponse(_MemoryResponse):
    """主题或阶段的当前状态。

    Attributes:
        text: 现状概括正文。
        source_entry_ids: 支撑现状的有效条目标识列表。
    """

    text: str
    source_entry_ids: list[str]


class TopicEntryResponse(_MemoryResponse):
    """主题时间线中的单条有效记录。

    Attributes:
        entry_id: 条目唯一标识。
        kind: 条目类型（event 或 plan）。
        actor: 行为主体（user、assistant 或 other）。
        statement: 公开陈述正文。
        acquire_time: 获知日期。
        occurrence_time: 可选实际发生日期。
        target_time: 可选计划目标日期。
        resolution: 可选计划状态（open、done 或 dropped）。
    """

    entry_id: str
    kind: str
    actor: str
    statement: str
    acquire_time: date
    occurrence_time: date | None = None
    target_time: date | None = None
    resolution: str | None = None


class JournalItem(_MemoryResponse):
    """手记目录只显示公开标题、时间及版本。"""

    document_id: str
    title: str
    revision: int
    updated_at: datetime


class JournalPage(BaseModel):
    """分页时沿用首屏快照，防止新增记录改变目录顺序。"""

    items: list[JournalItem]
    next_cursor: str | None
    snapshot_version: int


class ProfileContent(_MemoryResponse):
    """画像只展示分类和结论。"""

    name: str
    category: str
    statement: str


class EventContent(_MemoryResponse):
    """事件卡仅返回可见的事件和计划。"""

    name: str
    entries: list[TopicEntryResponse]


class JournalDetail(JournalItem):
    """独立事件或有效画像的公开正文。"""

    character_id: str
    document: ProfileContent | EventContent


class TopicSegmentResponse(_MemoryResponse):
    """主题时间线的单个可见阶段。

    Attributes:
        cut_end_date: 封存阶段截止获知日期；开放尾段为 None。
        segment_title: 阶段标题。
        topic_identity: 阶段主题定位描述。
        current_state: 可选阶段现状对象。
    """

    cut_end_date: date | None
    segment_title: str
    topic_identity: str
    current_state: TopicCurrentStateResponse | None = None


class TopicMemoryContentResponse(_MemoryResponse):
    """正式主题的公开正文。

    Attributes:
        topic: 主题名称。
        topic_identity: 主题核心定位描述。
        current_state: 整题现状对象。
        entries: 有效可见时间线条目列表。
        segments: 可见阶段定义列表。
    """

    topic: str
    topic_identity: str
    current_state: TopicCurrentStateResponse
    entries: list[TopicEntryResponse]
    segments: list[TopicSegmentResponse]


class TopicMemoryDetailResponse(_MemoryResponse):
    """单个正式主题的公开详情。

    Attributes:
        document_id: 正式主题文档标识。
        character_id: 所属角色标识。
        kind: 固定为主题文档类型。
        title: 主题标题。
        revision: 正文版本号。
        updated_at: 最近更新时间。
        document: 公开主题正文对象。
    """

    document_id: str
    character_id: str
    kind: Literal[MemoryDocumentKind.TOPIC] = MemoryDocumentKind.TOPIC
    title: str
    revision: int
    updated_at: datetime
    document: TopicMemoryContentResponse
