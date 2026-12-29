"""日记正文的结构、校验与渲染。

日记按“角色 + 日期”成篇：一个标题加五个可省略的栏目，每个条目带来源回合，人物
事实、意向和新承诺另带证据原话。这里负责正文校验、条目定位、局部修改、渲染和内容
指纹；存库、版本和激活由仓储与发布步骤负责。这一层不碰数据库、不调模型。
"""

import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import date
from enum import StrEnum

from shared.errors import StoredPayloadError
from shared.llm_output import LlmOutputError

from contracts.memory import (
    DailyCommitmentView, DailyIntentionView, DailyMemoryContent,
    DailyMomentView, DailyProfileFactView, DailyReflectionView,
)
from ..json_reading import JsonReader


# 正文格式版本：栏目或渲染规则改了就加一，旧版本仍按原样读回。
DAILY_FORMAT_VERSION = 1

# 渲染用的中文名：跟着枚举走，加新成员时这里会 KeyError，漏不掉。
_OWNER_LABELS = {"user": "对方", "character": "我", "both": "双方"}
_STATUS_LABELS = {"open": "待继续", "completed": "已完成", "cancelled": "已取消"}


class DailyOutputError(LlmOutputError):
    """表示模型给出的日记结构、分类或日期不合法。

    换一次生成可能就对了，所以按可重试的失败处理。来源是否落在冻结输入给的范围内
    由执行器核对，这里只校验每个条目自己有没有引用。
    """

    code = "memory_daily_output_error"


@dataclass(frozen=True)
class DailyEntryError:
    """记录一条待纠正的模型输出，仅在本次解析和纠错期间使用。

    Attributes:
        field_name: 原始日记栏目名、修改数组 changes 或遗漏处理的审核意见数组 issues。
        index: 原始数组中从零开始的位置，不随合法条目的筛选改变。
        entry_id: 正文按原位置分配的编号，或修改操作声明的目标，缺失时为空。
        raw: 模型原始条目，保留原始回合编号，可能是非对象的 JSON 值。
        errors: 同一条目下的全部错误原因。
    """

    field_name: str
    index: int
    entry_id: str | None
    raw: object = field(repr=False)
    errors: tuple[str, ...]


_JSON = JsonReader(DailyOutputError)


class MomentKind(StrEnum):
    """重要时刻的分类。"""

    MILESTONE = "milestone"  # 记录首次经历、阶段成果或方向转折发生的时刻。
    EMOTIONAL_ARC = "emotional_arc"  # 把有分量的情绪、起因和后续变化放在一起记录。
    RELATIONSHIP = "relationship"  # 当天用户与角色之间有意义的互动。


class ProfileFactKind(StrEnum):
    """人物事实的分类。"""

    BACKGROUND = "background"
    PREFERENCE = "preference"
    ACHIEVEMENT = "achievement"  # 作为人物背景长期保留的已取得成果。
    RELATIONSHIP = "relationship"  # 可长期沿用的人际关系事实。
    BOUNDARY = "boundary"  # 用户明确表达、后续互动需要尊重的界限。


class IntentionOwner(StrEnum):
    """意向与承诺的主体。"""

    USER = "user"
    CHARACTER = "character"
    BOTH = "both"  # 用于共同承诺时须双方明确确认，单方邀请不算约定。

    @property
    def label(self) -> str:
        """返回渲染用的中文主体。

        Returns:
            对方、我或双方。
        """

        return _OWNER_LABELS[self.value]


class IntentionCertainty(StrEnum):
    """意向的确定程度：愿望还是打算。"""

    WISH = "wish"
    PLAN = "plan"


class IntentionStatus(StrEnum):
    """意向与承诺的进展。"""

    OPEN = "open"  # 仍待跟进，可以尚未开始，也可以已经在进行中。
    COMPLETED = "completed"
    CANCELLED = "cancelled"

    @property
    def label(self) -> str:
        """返回渲染用的中文进展。

        Returns:
            待继续、已完成或已取消。
        """

        return _STATUS_LABELS[self.value]


@dataclass(frozen=True, kw_only=True)
class DailyEntry:
    """日记条目的公共部分。

    Attributes:
        text: 条目正文。
        source_turn_ids: 依据的回合，至少一条且不重复。
        evidence_quotes: 支撑这条内容的非空原话；不需要证据的栏目为空。
    """

    text: str
    source_turn_ids: tuple[str, ...]
    evidence_quotes: tuple[str, ...] = ()

    def render_suffix(self) -> str:
        """返回渲染时跟在正文后面的括号说明。

        Returns:
            括号说明；没有额外说明的栏目返回空串。
        """

        return ""

    def render_evidence(self, *, include_evidence: bool) -> list[str]:
        """返回条目后面的来源与证据行。

        Args:
            include_evidence: 是否输出来源与证据。

        Returns:
            渲染用的行；不输出时为空列表。
        """

        if not include_evidence:
            return []
        lines = ["来源：" + ", ".join(self.source_turn_ids), ""]
        if self.evidence_quotes:
            lines += ["证据原话：" + "；".join(self.evidence_quotes), ""]
        return lines


@dataclass(frozen=True, kw_only=True)
class DailyMoment(DailyEntry):
    """角色第一人称记下的一段重要经历。

    Attributes:
        kind: 时刻分类。
        text: 条目正文。
        source_turn_ids: 依据的回合。
        evidence_quotes: 时刻不记证据，恒为空。
    """

    kind: MomentKind

    @classmethod
    def from_json(cls, value: object) -> "DailyMoment":
        """解析模型给出的一条重要时刻。

        Args:
            value: 一个条目对象。

        Returns:
            校验通过的条目。

        Raises:
            DailyOutputError: 结构、分类或来源不合法。
        """

        item = _JSON.read_entry(value, "memorable_moments", {"kind", "text", "source_turn_ids"})
        return cls(
            kind=_JSON.read_enum(MomentKind, item["kind"], "时刻分类"),
            text=_JSON.read_text(item["text"], "时刻正文"),
            source_turn_ids=_JSON.read_identifiers(item["source_turn_ids"], "时刻来源"),
        )

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的条目。

        Returns:
            与 ``from_json`` 互逆的字典。
        """

        return {
            "kind": self.kind.value,
            "text": self.text,
            "source_turn_ids": list(self.source_turn_ids),
        }


@dataclass(frozen=True, kw_only=True)
class DailyProfileFact(DailyEntry):
    """一条有证据的人物事实，供以后的画像更新取材。

    Attributes:
        kind: 事实分类。
        text: 条目正文。
        source_turn_ids: 依据的回合。
        evidence_quotes: 支撑这条事实的非空原话。
    """

    kind: ProfileFactKind

    @classmethod
    def from_json(cls, value: object) -> "DailyProfileFact":
        """解析模型给出的一条人物事实。

        Args:
            value: 一个条目对象。

        Returns:
            校验通过的条目。

        Raises:
            DailyOutputError: 结构、分类、来源或证据不合法。
        """

        item = _JSON.read_entry(
            value, "profile_facts",
            {"kind", "text", "source_turn_ids", "evidence_quotes"},
        )
        return cls(
            kind=_JSON.read_enum(ProfileFactKind, item["kind"], "人物事实分类"),
            text=_JSON.read_text(item["text"], "人物事实正文"),
            source_turn_ids=_JSON.read_identifiers(item["source_turn_ids"], "人物事实来源"),
            evidence_quotes=_JSON.read_evidence_quotes(item["evidence_quotes"], "人物事实证据"),
        )

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的条目。

        Returns:
            与 ``from_json`` 互逆的字典。
        """

        return {
            "kind": self.kind.value,
            "text": self.text,
            "source_turn_ids": list(self.source_turn_ids),
            "evidence_quotes": list(self.evidence_quotes),
        }


@dataclass(frozen=True, kw_only=True)
class DailyIntention(DailyEntry):
    """一件没做完的事：想做的、打算做的，或还没答复的。

    Attributes:
        owner: 主体。
        certainty: 愿望还是打算。
        status: 进展。
        text: 条目正文。
        target_date: 计划日期；不知道时为空，不补造。
        source_turn_ids: 依据的回合。
        evidence_quotes: 支撑这条意向的非空原话。
    """

    owner: IntentionOwner
    certainty: IntentionCertainty
    status: IntentionStatus
    target_date: date | None

    @classmethod
    def from_json(cls, value: object) -> "DailyIntention":
        """解析模型给出的一条意向。

        Args:
            value: 一个条目对象。

        Returns:
            校验通过的条目。

        Raises:
            DailyOutputError: 结构、枚举、日期、来源或证据不合法。
        """

        item = _JSON.read_entry(
            value, "intentions",
            {"owner", "certainty", "status", "text", "target_date", "source_turn_ids",
             "evidence_quotes"},
        )
        return cls(
            owner=_JSON.read_enum(IntentionOwner, item["owner"], "意向主体"),
            certainty=_JSON.read_enum(IntentionCertainty, item["certainty"], "意向确定程度"),
            status=_JSON.read_enum(IntentionStatus, item["status"], "意向状态"),
            text=_JSON.read_text(item["text"], "意向正文"),
            target_date=_JSON.read_optional_date(item["target_date"], "意向日期"),
            source_turn_ids=_JSON.read_identifiers(item["source_turn_ids"], "意向来源"),
            evidence_quotes=_JSON.read_evidence_quotes(item["evidence_quotes"], "意向证据"),
        )

    def render_suffix(self) -> str:
        """返回括号里的进展与约定日期。

        Returns:
            例如“（待继续，日期：2026-01-05）”。
        """

        tail = f"，日期：{self.target_date}" if self.target_date is not None else ""
        return f"（{self.status.label}{tail}）"

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的条目。

        Returns:
            与 ``from_json`` 互逆的字典。
        """

        return {
            "owner": self.owner.value,
            "certainty": self.certainty.value,
            "status": self.status.value,
            "text": self.text,
            "target_date": self.target_date.isoformat() if self.target_date else None,
            "source_turn_ids": list(self.source_turn_ids),
            "evidence_quotes": list(self.evidence_quotes),
        }


@dataclass(frozen=True, kw_only=True)
class DailyCommitment(DailyEntry):
    """一件说定了的事，和愿望、打算分开记。

    Attributes:
        owner: 主体。
        status: 进展。
        text: 条目正文。
        target_date: 约定日期；没定日子时为空。
        source_turn_ids: 依据的回合。
        evidence_quotes: 后端回填的原话，旧版承诺可为空。
    """

    owner: IntentionOwner
    status: IntentionStatus
    target_date: date | None

    @classmethod
    def from_json(cls, value: object) -> "DailyCommitment":
        """解析模型给出的一条承诺。

        Args:
            value: 一个条目对象。

        Returns:
            校验通过的条目。

        Raises:
            DailyOutputError: 结构、枚举、日期或来源不合法。
        """

        keys = {"owner", "status", "text", "target_date", "source_turn_ids"}
        if isinstance(value, dict) and "evidence_quotes" in value:
            keys.add("evidence_quotes")
        item = _JSON.read_entry(value, "commitments", keys)
        return cls(
            owner=_JSON.read_enum(IntentionOwner, item["owner"], "承诺主体"),
            status=_JSON.read_enum(IntentionStatus, item["status"], "承诺状态"),
            text=_JSON.read_text(item["text"], "承诺正文"),
            target_date=_JSON.read_optional_date(item["target_date"], "承诺日期"),
            source_turn_ids=_JSON.read_identifiers(item["source_turn_ids"], "承诺来源"),
            evidence_quotes=(
                _JSON.read_evidence_quotes(item["evidence_quotes"], "承诺证据")
                if "evidence_quotes" in item else ()
            ),
        )

    def render_suffix(self) -> str:
        """返回括号里的主体、承诺与日期。

        Returns:
            例如“（我的承诺，待继续）”。
        """

        tail = f"，日期：{self.target_date}" if self.target_date is not None else ""
        return f"（{self.owner.label}的承诺，{self.status.label}{tail}）"

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的条目。

        Returns:
            与 ``from_json`` 互逆的字典。
        """

        return {
            "owner": self.owner.value,
            "status": self.status.value,
            "text": self.text,
            "target_date": self.target_date.isoformat() if self.target_date else None,
            "source_turn_ids": list(self.source_turn_ids),
            # 保持旧承诺序列化结果不变，避免仅因升级导致内容指纹变化。
            **({"evidence_quotes": list(self.evidence_quotes)} if self.evidence_quotes else {}),
        }


@dataclass(frozen=True, kw_only=True)
class DailyReflection(DailyEntry):
    """写日记时角色形成的看法，不是过去说过的话。

    Attributes:
        text: 条目正文。
        source_turn_ids: 依据的回合。
        evidence_quotes: 反思不记证据，恒为空。
    """

    @classmethod
    def from_json(cls, value: object) -> "DailyReflection":
        """解析模型给出的一条反思。

        Args:
            value: 一个条目对象。

        Returns:
            校验通过的条目。

        Raises:
            DailyOutputError: 结构或来源不合法。
        """

        item = _JSON.read_entry(value, "reflections", {"text", "source_turn_ids"})
        return cls(
            text=_JSON.read_text(item["text"], "反思正文"),
            source_turn_ids=_JSON.read_identifiers(item["source_turn_ids"], "反思来源"),
        )

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的条目。

        Returns:
            与 ``from_json`` 互逆的字典。
        """

        return {"text": self.text, "source_turn_ids": list(self.source_turn_ids)}


class DailyChangeOperation(StrEnum):
    """在同一份日记快照上执行的条目操作。"""

    REPLACE = "replace"
    DELETE = "delete"
    ADD = "add"  # 仅指定栏目，按返回顺序追加。


@dataclass(frozen=True)
class DailyChange:
    """一条已经解析的日记修改，新增时 entry_id 只填栏目字母。

    Attributes:
        operation: 修改操作类型，取值为 replace、delete 或 add。
        entry_id: 目标条目的临时编号；新增时仅填栏目字母前缀。
        entry: 替换或新增的新条目对象；删除时为 None。
    """

    operation: DailyChangeOperation
    entry_id: str
    entry: DailyEntry | None = None

    @staticmethod
    def parse_section(entry_id: str) -> tuple[str, type[DailyEntry]]:
        """按临时编号确定栏目和解析类型，目标是否存在由合并步骤判断。

        Args:
            entry_id: 栏目字母或带位置序号的条目编号。

        Returns:
            栏目字段名和对应的条目类型。

        Raises:
            DailyOutputError: 编号前缀没有对应的日记栏目。
        """
        section = ENTRY_SECTIONS.get(entry_id[:1])
        if section is None:
            raise DailyOutputError("无法识别修改项的栏目")
        return section


# 生成解析、审核编号和局部修改共用同一份栏目与条目类型映射。
ENTRY_SECTIONS = {
    "M": ("memorable_moments", DailyMoment),
    "P": ("profile_facts", DailyProfileFact),
    "I": ("intentions", DailyIntention),
    "C": ("commitments", DailyCommitment),
    "R": ("reflections", DailyReflection),
}
ENTRY_FIELDS = tuple(field for field, _ in ENTRY_SECTIONS.values())


@dataclass(frozen=True, kw_only=True)
class DailyDocument:
    """一整天的日记正文。

    Attributes:
        memory_date: 归属日期，按运行方时区的本地日。
        source_window_ids: 这一天用到的窗口，按登记顺序。
        title: 标题。
        memorable_moments: 值得记住的时刻。
        profile_facts: 已有人物事实的新增与变化。
        intentions: 想做与打算。
        commitments: 明确承诺。
        reflections: 角色自己的反思。
    """

    memory_date: date
    source_window_ids: tuple[str, ...]
    title: str
    memorable_moments: tuple[DailyMoment, ...] = ()
    profile_facts: tuple[DailyProfileFact, ...] = ()
    intentions: tuple[DailyIntention, ...] = ()
    commitments: tuple[DailyCommitment, ...] = ()
    reflections: tuple[DailyReflection, ...] = ()

    @classmethod
    def from_output(
        cls, value: object, *, memory_date: date, source_window_ids: tuple[str, ...],
    ) -> "DailyDocument":
        """把模型给的 JSON 校验成正文。

        归属日期和来源窗口由任务给出，模型只在五个栏目和标题上说话；栏目可以整段
        省略，标题必须非空。

        Args:
            value: 解析后的模型输出。
            memory_date: 这条任务的归属日期。
            source_window_ids: 这条任务覆盖的窗口。

        Returns:
            校验通过的正文。

        Raises:
            DailyOutputError: 结构、栏目、分类、日期或来源不合法。
        """

        if not isinstance(value, dict):
            raise DailyOutputError("模型日记必须是 JSON 对象。")
        # 模型只填写标题和栏目，归属日与来源窗口由本次生成请求提供。
        _JSON.reject_unknown_fields(value, {"title", *ENTRY_FIELDS}, "日记")
        return cls._parse_body(value, memory_date, source_window_ids)

    @classmethod
    def from_stored(cls, value: object) -> "DailyDocument":
        """把库里存的正文读回来。

        读回也走同一套结构校验：写进去的一定是校验过的正文，读不出来说明存量数据
        已经不合当前格式。

        Args:
            value: 库里存的正文 JSON。

        Returns:
            正文。

        Raises:
            StoredPayloadError: 存下来的正文无法按当前格式读取。
        """

        if not isinstance(value, dict):
            raise StoredPayloadError("存下来的日记正文不是 JSON 对象。")
        try:
            _JSON.reject_unknown_fields(
                value, {"memory_date", "source_window_ids", "title", *ENTRY_FIELDS}, "日记",
            )
            memory_date = date.fromisoformat(value["memory_date"])
            return cls._parse_body(
                value, memory_date, _JSON.read_identifiers(value["source_window_ids"], "来源窗口"),
            )
        except (DailyOutputError, KeyError, TypeError, ValueError) as error:
            raise StoredPayloadError(f"存下来的日记正文无法读取：{error}") from error

    @classmethod
    def _parse_body(
        cls, value: dict, memory_date: date, source_window_ids: tuple[str, ...],
    ) -> "DailyDocument":
        """按五个栏目构造正文，模型输出和存量数据共用。

        Args:
            value: 已经通过键检查的字典。
            memory_date: 归属日期。
            source_window_ids: 这条任务覆盖的窗口。

        Returns:
            正文。

        Raises:
            DailyOutputError: 标题、栏目或条目不合法。
        """

        return cls(
            memory_date=memory_date,
            source_window_ids=source_window_ids,
            title=_JSON.read_text(value.get("title"), "日记标题"),
            memorable_moments=tuple(
                DailyMoment.from_json(item) for item in _JSON.read_entries(value, "memorable_moments")
            ),
            profile_facts=tuple(
                DailyProfileFact.from_json(item) for item in _JSON.read_entries(value, "profile_facts")
            ),
            intentions=tuple(
                DailyIntention.from_json(item) for item in _JSON.read_entries(value, "intentions")
            ),
            commitments=tuple(
                DailyCommitment.from_json(item) for item in _JSON.read_entries(value, "commitments")
            ),
            reflections=tuple(
                DailyReflection.from_json(item) for item in _JSON.read_entries(value, "reflections")
            ),
        )

    def assign_entry_ids(self) -> dict[str, DailyEntry]:
        """按栏目和当前位置分配临时编号。

        Returns:
            从临时编号到原始条目的映射，每个栏目从 1 开始编号。
        """
        return {
            f"{prefix}{index}": entry
            for prefix, (field, _) in ENTRY_SECTIONS.items()
            for index, entry in enumerate(getattr(self, field), start=1)
        }

    def apply_changes(
        self, changes: tuple[DailyChange, ...], *, allowed_ids: frozenset[str],
        revised_title: str | None = None,
    ) -> "DailyDocument":
        """按修改前的编号一次性合并指定条目，保留其余条目和来源。

        Args:
            changes: 已完成来源校验和证据回填的修改项。
            allowed_ids: 允许修改的编号，新增用栏目字母，改标题用 title。
            revised_title: 新标题，未提供时沿用原标题。

        Returns:
            仅合并有效修改的日记。忽略越权或无效修改，冲突时保留原条目。
        """
        fields = {}
        if "title" in allowed_ids and isinstance(revised_title, str) and revised_title.strip():
            fields["title"] = _JSON.read_text(revised_title, "日记标题")

        # 先在原快照上校验全部目标，避免先删除一条后改变后续编号。
        original = self.assign_entry_ids()
        updates: dict[str, DailyEntry | None] = {}
        conflicts: set[str] = set()
        additions: dict[str, list[DailyEntry]] = {}
        for change in changes:
            target = change.entry_id
            # 模型可能顺手改了其他条目，只采用本次指定的修改。
            if target not in allowed_ids:
                continue
            if change.operation == DailyChangeOperation.ADD:
                if target not in ENTRY_SECTIONS or not isinstance(change.entry, ENTRY_SECTIONS[target][1]):
                    continue
                additions.setdefault(target, []).append(change.entry)
                continue
            if target not in original or target in conflicts:
                continue
            if change.operation == DailyChangeOperation.DELETE:
                if change.entry is not None:
                    continue
            elif change.operation != DailyChangeOperation.REPLACE or type(change.entry) is not type(original[target]):
                continue
            # 同一位置收到多次有效操作时撤回前一项，后续也不再改动该位置。
            if target in updates:
                del updates[target]
                conflicts.add(target)
                continue
            updates[target] = change.entry

        if not fields and not updates and not additions:
            return self

        for prefix, (field, _) in ENTRY_SECTIONS.items():
            entries = []
            for index, current in enumerate(getattr(self, field), start=1):
                entry = updates.get(f"{prefix}{index}", current)
                if entry is not None:
                    entries.append(entry)
            entries.extend(additions.get(prefix, ()))
            fields[field] = tuple(entries)
        return replace(self, **fields)

    def collect_entries(self) -> tuple[DailyEntry, ...]:
        """返回五个栏目里的全部条目，顺序固定。

        Returns:
            按栏目顺序展开的条目元组。
        """

        return (
            *self.memorable_moments, *self.profile_facts, *self.intentions,
            *self.commitments, *self.reflections,
        )

    def has_entries(self) -> bool:
        """判断正文里有没有任何条目。

        只有标题不算一天有内容；发布时用它挡住“把已有日记清空”的候选。

        Returns:
            至少有一条条目时为 True。
        """

        return bool(self.collect_entries())

    def collect_source_turn_ids(self) -> set[str]:
        """收集正文引用到的全部回合。

        Returns:
            去重后的回合标识。
        """

        return {turn_id for item in self.collect_entries() for turn_id in item.source_turn_ids}

    def to_json(self) -> dict[str, object]:
        """返回可入库、可回读的字典。

        Returns:
            与 ``from_stored`` 互逆的字典。
        """

        return {
            "memory_date": self.memory_date.isoformat(),
            "source_window_ids": list(self.source_window_ids),
            "title": self.title,
            "memorable_moments": [item.to_json() for item in self.memorable_moments],
            "profile_facts": [item.to_json() for item in self.profile_facts],
            "intentions": [item.to_json() for item in self.intentions],
            "commitments": [item.to_json() for item in self.commitments],
            "reflections": [item.to_json() for item in self.reflections],
        }

    def render(self, *, include_evidence: bool = False) -> str:
        """渲染成给模型和界面读的文本。

        空栏目整段不出现；来源和证据原话默认不带，只在明确要求时附上。

        Args:
            include_evidence: 是否附上来源回合和证据原话。

        Returns:
            以标题开头的 Markdown 文本。
        """

        lines = [f"# {self.title}", "", f"日期：{self.memory_date}"]
        for heading, items in (
            ("值得记住的时刻", self.memorable_moments),
            ("长期事实", self.profile_facts),
            ("想做与打算", self.intentions),
            ("明确承诺", self.commitments),
            ("我的反思", self.reflections),
        ):
            if not items:
                continue
            lines += ["", f"## {heading}", ""]
            for item in items:
                lines += [item.text + item.render_suffix(), ""]
                lines += item.render_evidence(include_evidence=include_evidence)
        return "\n".join(lines).rstrip() + "\n"

    def content_hash(self) -> str:
        """按规范化正文算内容指纹。

        正文或来源任一变化都会换指纹；同一份正文两次生成得到同一个指纹。

        Returns:
            SHA-256 十六进制字符串。
        """

        encoded = json.dumps(
            self.to_json(), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_public_content(self) -> DailyMemoryContent:
        """投影为对外公开的日记正文，剔除内部来源窗口、回合与证据原话。

        Returns:
            不含内部溯源信息的公开日记正文对象。
        """
        return DailyMemoryContent(
            memory_date=self.memory_date,
            title=self.title,
            memorable_moments=tuple(
                DailyMomentView(kind=item.kind.value, text=item.text)
                for item in self.memorable_moments
            ),
            profile_facts=tuple(
                DailyProfileFactView(kind=item.kind.value, text=item.text)
                for item in self.profile_facts
            ),
            intentions=tuple(
                DailyIntentionView(
                    owner=item.owner.value,
                    certainty=item.certainty.value,
                    status=item.status.value,
                    text=item.text,
                    target_date=item.target_date,
                )
                for item in self.intentions
            ),
            commitments=tuple(
                DailyCommitmentView(
                    owner=item.owner.value,
                    status=item.status.value,
                    text=item.text,
                    target_date=item.target_date,
                )
                for item in self.commitments
            ),
            reflections=tuple(DailyReflectionView(text=item.text) for item in self.reflections),
        )


@dataclass(frozen=True)
class PublishedDaily:
    """同日续写的正式底稿，保留读取时的版本以便发布前核对。

    Attributes:
        document_id: 已发布的正式日记文档标识。
        revision: 读取时的日记正文版本号。
        content_hash: 读取时的日记正文内容指纹。
        document: 对应的已发布日记正文对象。
    """

    document_id: str
    revision: int
    content_hash: str
    document: DailyDocument

