"""约定选材模型能查询、阅读和提交的材料及工具参数。

参数自身负责检查字段组合与基本约束。编号是否展示过、游标与快照是否匹配、
单页预算与终选额度是否足够，由工具执行器结合本轮进度判断。
"""

from dataclasses import dataclass
from datetime import date as LocalDate
from enum import StrEnum

from features.recall.domain.selection import SelectionReason

class MemoryRecallTool(StrEnum):
    """选材模型可调用的五个工具，提交时必须单独调用 `finish_selection`。"""

    SEMANTIC_SEARCH = "semantic_search"
    KEYWORD_SEARCH = "keyword_search"
    LIST = "list"
    EXPAND = "expand"
    FINISH_SELECTION = "finish_selection"


class MemoryKind(StrEnum):
    """检索范围，事件仅指尚未归入主题的独立经历。"""

    DAILY = "daily"
    EVENT = "event"
    TOPIC = "topic"


class DateBasis(StrEnum):
    """默认按获知日查询，明确询问事情发生时间时可改用发生日。"""

    ACQUIRE = "acquire"
    OCCURRENCE = "occurrence"


class TopicDirection(StrEnum):
    """从已展示的主题日块向更早或更晚的阶段阅读。"""

    BEFORE = "before"
    AFTER = "after"


class SelectionKind(StrEnum):
    """终选可引用的材料，概览只覆盖实际展示的整题、阶段或指定时段。"""

    DAILY = "daily"
    EVENT = "event"
    TOPIC_DAY = "topic_day"
    TOPIC_OVERVIEW = "topic_overview"


@dataclass(frozen=True, kw_only=True)
class RecallItem:
    """本轮实际交付的一项正文或预览，主题概览的正文限定在所查范围。

    Attributes:
        id: 本轮正整数编号，禁止放入数据库标识。
        kind: 交卷时原样填写的材料类型。
        title: 日记、独立事件或所属主题名称。
        content: 本页可见的正文、摘录或概览。
        date: 日记日期或获知日，跨日主题概览可省略。
        segment_index: 主题日块所属阶段，便于沿时间线阅读。
    """

    id: int
    kind: SelectionKind
    title: str
    content: str
    date: LocalDate | None = None
    segment_index: int | None = None


@dataclass(frozen=True, kw_only=True)
class MemoryPreview:
    """未读材料的导航信息，不提供可交卷的编号或正文。

    日记用起始日标识当天。主题可列出剩余日块所在阶段、获知日范围和块数。

    Attributes:
        kind: 未读材料的记忆类型。
        title: 日记、独立事件或主题名称。
        start_date: 日记日期或剩余日块范围的起始日期。
        end_date: 剩余日块范围的结束日期。
        segment_title: 主题阶段标题；非主题阶段预览时为 None。
        segment_description: 主题阶段核心定位描述；非主题阶段预览时为 None。
        block_count: 主题阶段预览包含的日块数量；不适用时为 None。
    """

    kind: MemoryKind
    title: str
    start_date: LocalDate | None = None
    end_date: LocalDate | None = None
    segment_title: str | None = None
    segment_description: str | None = None
    block_count: int | None = None


@dataclass(frozen=True, kw_only=True)
class RemainingMaterials:
    """本次查询尚未展示的结果数和按续读顺序排列的少量线索。

    一个阶段预览可以代表多个日块。预算不足时可以只给总数。

    Attributes:
        remaining_count: 尚未返回给模型的剩余结果数量（必须大于 0）。
        previews: 按续读顺序排列的最多三项导航预览。
    """

    remaining_count: int
    previews: tuple[MemoryPreview, ...] = ()

    def __post_init__(self) -> None:
        """限制给模型的预览数量，避免导航信息挤占正文预算。"""
        if self.remaining_count < 1:
            raise ValueError("没有剩余材料时应省略 remaining")
        if len(self.previews) > min(3, self.remaining_count):
            raise ValueError("预览最多三项，且不能超过剩余结果数")


@dataclass(frozen=True, kw_only=True)
class RecallPage:
    """查阅工具共用的结果结构，错误与部分成功的材料可同时返回。

    Attributes:
        items: 本页实际交付并已编号的材料列表。
        next_cursor: 仍有下一页时供模型原样传回的游标；已到末尾时为 None。
        remaining: 尚未展示的剩余结果数量与预览；无剩余时为 None。
        previous_segment: 主题时间线翻阅时的上一阶段导航预览。
        next_segment: 主题时间线翻阅时的下一阶段导航预览。
        hint: 给模型的补充说明或口径回退提示。
        errors: 本次查阅中发生的校验或局部执行错误信息。
    """

    items: tuple[RecallItem, ...] = ()
    next_cursor: str | None = None
    remaining: RemainingMaterials | None = None
    # 相邻阶段是可选的阅读方向，当前阶段没有下一页时仍可展示。
    previous_segment: MemoryPreview | None = None
    next_segment: MemoryPreview | None = None
    hint: str | None = None
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class ReadArguments:
    """每次查阅说明目的，翻页沿用原条件并带上上一页游标。

    Attributes:
        reason: 本次查阅或翻页的简短目的说明。
        cursor: 续读下一页时原样传回的游标；首页查询时为 None。
    """

    reason: str
    cursor: str | None = None

    def __post_init__(self) -> None:
        """拒绝空白目的和无内容的游标。"""
        if not self.reason.strip() or (self.cursor is not None and not self.cursor.strip()):
            raise ValueError("查阅理由和已填写的游标不能为空")


@dataclass(frozen=True, kw_only=True)
class RangeArguments(ReadArguments):
    """按后端本地日期筛选，起止日都包含在范围内。

    Attributes:
        start_date: 筛选起始日期（含当天）；不限下界时为 None。
        end_date: 筛选结束日期（含当天）；不限上界时为 None。
        date_basis: 日期筛选口径，默认为获知日。
    """

    start_date: LocalDate | None = None
    end_date: LocalDate | None = None
    date_basis: DateBasis = DateBasis.ACQUIRE

    def __post_init__(self) -> None:
        """校验日期区间，允许只指定一端。"""
        super().__post_init__()
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("开始日期不能晚于结束日期")


@dataclass(frozen=True, kw_only=True)
class SemanticSearchArguments(RangeArguments):
    """按语义线索检索独立事件和主题，不支持日记。

    Attributes:
        query: 非空语义检索线索文本。
        kinds: 检索的记忆类型范围，默认同时包含独立事件和主题。
    """

    query: str
    kinds: tuple[MemoryKind, ...] = (MemoryKind.EVENT, MemoryKind.TOPIC)

    def __post_init__(self) -> None:
        """拒绝空白查询、重复范围及把日记作为语义检索对象。"""
        super().__post_init__()
        if not self.query.strip():
            raise ValueError("语义查询 query 不能为空白")
        if not self.kinds or len(set(self.kinds)) != len(self.kinds):
            raise ValueError("搜索范围不能为空或重复")
        if MemoryKind.DAILY in self.kinds:
            raise ValueError("日记不支持语义搜索，请改用 keyword_search 或 list")


@dataclass(frozen=True, kw_only=True)
class KeywordSearchArguments(RangeArguments):
    """按字面关键词精确检索日记、独立事件或主题日块。

    Attributes:
        literal_terms: 非空字面关键词元组，按 OR 匹配。
        kinds: 检索的记忆类型范围，可包含日记、独立事件与主题。
    """

    literal_terms: tuple[str, ...]
    kinds: tuple[MemoryKind, ...] = (MemoryKind.EVENT, MemoryKind.TOPIC)

    def __post_init__(self) -> None:
        """校验关键词非空、范围不重复及日记日期口径。"""
        super().__post_init__()
        if not self.kinds or len(set(self.kinds)) != len(self.kinds):
            raise ValueError("搜索范围不能为空或重复")
        if not self.literal_terms or any(not term.strip() for term in self.literal_terms):
            raise ValueError("关键词 literal_terms 不能为空或包含空白项")
        if MemoryKind.DAILY in self.kinds and self.date_basis != DateBasis.ACQUIRE:
            raise ValueError("搜索日记只能按日记日期（acquire）查询")


@dataclass(frozen=True, kw_only=True)
class ListArguments(RangeArguments):
    """按时间浏览一种记忆，日记返回正文，事件返回目录，主题返回概览。

    Attributes:
        kind: 要浏览的记忆类型。
    """

    kind: MemoryKind

    def __post_init__(self) -> None:
        """日记日期不能解释为事件发生日。"""
        super().__post_init__()
        if self.kind == MemoryKind.DAILY and self.date_basis != DateBasis.ACQUIRE:
            raise ValueError("日记只能按日记日期浏览")


@dataclass(frozen=True, kw_only=True)
class ExpandArguments(ReadArguments):
    """根据本轮编号展开完整正文或主题时间线，或按确切日期直接阅读日记。

    Attributes:
        kind: 目标材料所属的记忆类型。
        id: 本轮已展示材料对应的正整数编号；按日期读日记时为 None。
        date: 直接阅读日记时指定的确切日期；按编号展开时为 None。
        direction: 翻阅主题时间线时指定的相邻阶段方向；非主题翻阅时为 None。
    """

    kind: MemoryKind
    id: int | None = None
    date: LocalDate | None = None
    direction: TopicDirection | None = None

    def __post_init__(self) -> None:
        """确保每次只指定一个可定位的阅读目标。"""
        super().__post_init__()
        if (self.id is None) == (self.date is None):
            raise ValueError("id 和 date 必须且只能填写一个")
        if self.id is not None and self.id <= 0:
            raise ValueError("请使用本轮展示的正整数编号")
        if self.date is not None and self.kind != MemoryKind.DAILY:
            raise ValueError("只有日记可以按 date 直接阅读")
        if self.direction is not None and self.kind != MemoryKind.TOPIC:
            raise ValueError("只有主题时间线可以指定 direction")


@dataclass(frozen=True, kw_only=True)
class SelectedMemory:
    """用本轮编号提交材料，事件和主题日块默认附带对应日记。

    Attributes:
        kind: 提交材料的类型枚举。
        id: 本轮已展示材料对应的正整数编号。
        reason: 选择该项材料的具体理由。
        include_daily: 是否附带对应获知日的日记正文；仅事件和主题日块可设置。
    """

    kind: SelectionKind
    id: int
    reason: str
    include_daily: bool | None = None

    def __post_init__(self) -> None:
        """检查选材理由和附带日记的适用范围。"""
        if self.id <= 0 or not self.reason.strip():
            raise ValueError("选择项需要正整数编号和具体理由")
        if self.include_daily is not None and self.kind not in (SelectionKind.EVENT, SelectionKind.TOPIC_DAY):
            raise ValueError("只有事件和主题日块可指定 include_daily")


@dataclass(frozen=True, kw_only=True)
class FinishSelectionArguments:
    """按重要程度提交终选材料，可选附带留给下轮召回的交接提示。

    Attributes:
        reason_code: 结束本轮选材的业务原因枚举。
        selected: 按重要程度排列的终选材料清单。
        unresolved: 尚未核实完毕的缺口说明元组。
        selection_summary: 本轮选中经历与眼前话题的联系，供总结时核实。
        next_turn_hint: 可选的留给下轮召回模型的搜索交接提示。
    """

    reason_code: SelectionReason
    selected: tuple[SelectedMemory, ...]
    unresolved: tuple[str, ...]
    next_turn_hint: str = ""
    selection_summary: str = ""

    def __post_init__(self) -> None:
        """检查结束原因与实际选材、未决问题是否一致。"""
        if len({item.id for item in self.selected}) != len(self.selected):
            raise ValueError("同一编号不能重复提交")
        if any(not issue.strip() for issue in self.unresolved):
            raise ValueError("未决问题不能为空白")
        match self.reason_code:
            case SelectionReason.NO_MEMORY_NEEDED | SelectionReason.NO_RELEVANT_MEMORY:
                if self.selected or self.unresolved:
                    raise ValueError("正常空选时 selected 和 unresolved 都应为空")
            case SelectionReason.SELECTED:
                if not self.selected:
                    raise ValueError("selected 至少需要一项材料")
            case SelectionReason.INCOMPLETE:
                if not self.unresolved:
                    raise ValueError("incomplete 需要说明尚未核实的缺口")
