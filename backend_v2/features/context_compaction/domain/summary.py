"""交接摘要的结构、校验与渲染。

每个类型自己负责把模型给的 JSON 变成合法对象；渲染与来源校验也在这里。
这一层不碰数据库、不调模型。
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from math import isfinite

from shared.llm_output import LlmOutputError


class SummaryOutputError(LlmOutputError):
    """表示模型给出的摘要结构或来源引用不合法。

    换一次生成可能就对了，所以按可重试的失败处理。
    """

    code = "summary_output_error"


@dataclass(frozen=True)
class CompactionLlmConfig:
    """摘要模型的请求参数。

    Attributes:
        model: 模型名。
        timeout_seconds: 一次生成的预算；None 表示不设上限。
        temperature: 采样温度；None 交给服务端缺省。
        max_output_tokens: 输出上限，含推理 token。
        reasoning_effort: 思考强度；None 沿用服务端默认值。
    """

    model: str
    timeout_seconds: float | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    reasoning_effort: str | None = None

    def __post_init__(self) -> None:
        """校验模型名与超时。

        Raises:
            ValueError: 模型名为空，或超时不是正数。
        """
        if not self.model.strip():
            raise ValueError("摘要模型名不能为空。")
        if self.timeout_seconds is not None and (
            not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0
        ):
            raise ValueError("摘要模型的超时必须是正数。")


@dataclass(frozen=True)
class SourceRef:
    """一条消息的来源：回合、当时的输入版本和窗口。

    Attributes:
        turn_id: 回合标识。
        revision: 冻结时的回合输入版本，同一回合一追加就会前进。
        window_id: 窗口标识。
    """

    turn_id: str
    revision: int
    window_id: str

    @classmethod
    def from_json(cls, value: object) -> "SourceRef":
        """把模型给的一条引用变成来源对象。

        Args:
            value: JSON 里的引用对象。

        Returns:
            合法的来源引用。

        Raises:
            SummaryOutputError: 不是三个字段、或字段值不合法。
        """
        if not isinstance(value, dict) or set(value) != {"turn_id", "revision", "window_id"}:
            raise SummaryOutputError("来源引用必须是 {turn_id, revision, window_id}。")
        turn_id = value["turn_id"]
        revision = value["revision"]
        window_id = value["window_id"]
        if not isinstance(turn_id, str) or not turn_id.strip():
            raise SummaryOutputError("来源引用的回合标识不合法。")
        if type(revision) is not int or revision < 1:
            raise SummaryOutputError("来源引用的版本号不合法。")
        if not isinstance(window_id, str) or not window_id.strip():
            raise SummaryOutputError("来源引用的窗口标识不合法。")
        return cls(turn_id=turn_id, revision=revision, window_id=window_id)

    @classmethod
    def from_json_list(cls, value: object, where: str) -> tuple["SourceRef", ...]:
        """把模型给的一组引用变成来源对象。

        Args:
            value: JSON 里的引用数组。
            where: 出错时说明是哪个分区缺了引用。

        Returns:
            引用元组，至少一条。

        Raises:
            SummaryOutputError: 数组为空或某一条不合法。
        """
        items = _as_list(value)
        if not items:
            raise SummaryOutputError(f"{where}缺少来源引用。")
        return tuple(cls.from_json(item) for item in items)

    def to_json(self) -> dict[str, object]:
        """返回模型协议里的引用形状。

        Returns:
            三个字段的字典。
        """
        return {"turn_id": self.turn_id, "revision": self.revision, "window_id": self.window_id}


class CommitmentStatus(StrEnum):
    """约定当前的状态；只有 active 的会渲染进摘要。"""

    ACTIVE = "active"
    FULFILLED = "fulfilled"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"


@dataclass(frozen=True)
class Commitment:
    """已确认的决定、偏好、边界或承诺。

    Attributes:
        commitment_id: 本次摘要里的短标识。
        role: 谁确认的：user、assistant 或 both。
        text: 约定内容。
        revision: 这条约定的修订号。
        status: 当前状态。
        source_refs: 依据。
        decided_on: 作出决定的日期。
        planned_for: 明确执行日期；没有就是 None。
    """

    commitment_id: str
    role: str
    text: str
    revision: int
    status: CommitmentStatus
    source_refs: tuple[SourceRef, ...]
    decided_on: date
    planned_for: date | None = None

    @classmethod
    def from_json(cls, value: object) -> "Commitment":
        """把模型给的一条约定变成对象。

        Args:
            value: JSON 里的约定对象。

        Returns:
            合法的约定。

        Raises:
            SummaryOutputError: 主体、状态、日期或引用不合法。
        """
        if not isinstance(value, dict):
            raise SummaryOutputError("约定必须是对象。")
        try:
            status = CommitmentStatus(value.get("status"))
        except ValueError as error:
            raise SummaryOutputError(f"约定的状态不合法：{value.get('status')}") from error
        role = value.get("role")
        if role not in ("user", "assistant", "both"):
            raise SummaryOutputError(f"约定的主体不合法：{role}")
        decided_on = Commitment._required_date(value.get("decided_on"), "约定的决定日期")
        revision = value.get("revision")
        if type(revision) is not int or revision < 1:
            raise SummaryOutputError("约定的修订号不合法。")
        return cls(
            commitment_id=_required_text(value.get("commitment_id"), "约定标识"),
            role=role,
            text=_required_text(value.get("text"), "约定内容"),
            revision=revision,
            status=status,
            source_refs=SourceRef.from_json_list(value.get("source_refs"), "约定"),
            decided_on=decided_on,
            planned_for=Commitment._optional_date(value.get("planned_for"), "约定的执行日期"),
        )


    @staticmethod
    def _required_date(value: object, name: str) -> date:
        """读取必填日期。

        Args:
            value: JSON 里的日期文本。
            name: 出错时显示的字段名。

        Returns:
            日期。

        Raises:
            SummaryOutputError: 缺失或格式不对。
        """
        if not isinstance(value, str):
            raise SummaryOutputError(f"{name}不能为空。")
        try:
            return date.fromisoformat(value)
        except ValueError as error:
            raise SummaryOutputError(f"{name}不是合法日期：{value}") from error

    @staticmethod
    def _optional_date(value: object, name: str) -> date | None:
        """读取可空日期。

        Args:
            value: JSON 里的日期文本。
            name: 出错时显示的字段名。

        Returns:
            日期或 None。

        Raises:
            SummaryOutputError: 格式不对。
        """
        if value is None:
            return None
        return Commitment._required_date(value, name)


@dataclass(frozen=True)
class ObjectBinding:
    """当前仍生效的指代或扮演绑定。

    Attributes:
        reference: 需要解释的称呼或指代。
        object: 它指向的对象。
        source_refs: 依据。
    """

    reference: str
    object: str
    source_refs: tuple[SourceRef, ...]

    @classmethod
    def from_json(cls, value: object) -> "ObjectBinding":
        """把模型给的一条指代关系变成对象。

        Args:
            value: JSON 里的指代对象。

        Returns:
            合法的指代关系。

        Raises:
            SummaryOutputError: 字段或引用不合法。
        """
        if not isinstance(value, dict):
            raise SummaryOutputError("指代关系必须是对象。")
        return cls(
            reference=_required_text(value.get("reference"), "指代"),
            object=_required_text(value.get("object"), "指代指向的对象"),
            source_refs=SourceRef.from_json_list(value.get("source_refs"), "指代关系"),
        )


@dataclass(frozen=True)
class ToneContext:
    """对方的情绪脉络。

    Attributes:
        emotion: 情绪。
        temporal_context: 有依据的时间或 None。
        current_status: 仍持续、已缓和或 None。
        source_refs: 依据。
    """

    emotion: str
    temporal_context: str | None
    current_status: str | None
    source_refs: tuple[SourceRef, ...]

    @classmethod
    def from_json(cls, value: object) -> "ToneContext":
        """把模型给的一条语气背景变成对象。

        Args:
            value: JSON 里的语气对象。

        Returns:
            合法的语气背景。

        Raises:
            SummaryOutputError: 字段或引用不合法，或把「不知道」写成了文字。
        """
        if not isinstance(value, dict):
            raise SummaryOutputError("语气背景必须是对象。")
        return cls(
            emotion=_required_text(value.get("emotion"), "情绪"),
            temporal_context=_optional_text(value.get("temporal_context")),
            current_status=ToneContext._optional_status(value.get("current_status")),
            source_refs=SourceRef.from_json_list(value.get("source_refs"), "语气背景"),
        )


    @staticmethod
    def _optional_status(value: object) -> str | None:
        """读取情绪状态，拒绝把「不知道」写成文字。

        Args:
            value: JSON 里的状态。

        Returns:
            状态文本或 None。

        Raises:
            SummaryOutputError: 把判断不了写成了文字。
        """
        if value is None:
            return None
        if not isinstance(value, str):
            raise SummaryOutputError("语气状态必须是文本或 null。")
        if value.strip() in ("未知", "未知或null", "null", "None"):
            raise SummaryOutputError("判断不了的状态要用 JSON null。")
        return value


@dataclass(frozen=True)
class UnresolvedQuestion:
    """仍阻塞当前话题的未答问题。

    Attributes:
        text: 问题内容。
        source_refs: 依据。
    """

    text: str
    source_refs: tuple[SourceRef, ...]

    @classmethod
    def from_json(cls, value: object) -> "UnresolvedQuestion":
        """把模型给的一条未完成事项变成对象。

        Args:
            value: JSON 里的未完成事项。

        Returns:
            合法的未完成事项。

        Raises:
            SummaryOutputError: 字段或引用不合法。
        """
        if not isinstance(value, dict):
            raise SummaryOutputError("未完成事项必须是对象。")
        return cls(
            text=_required_text(value.get("text"), "未完成事项"),
            source_refs=SourceRef.from_json_list(value.get("source_refs"), "未完成事项"),
        )


@dataclass(frozen=True)
class LatestTopic:
    """最后几轮的话题与停留点。

    Attributes:
        text: 话题概括。
        source_refs: 依据。
    """

    text: str
    source_refs: tuple[SourceRef, ...]

    @classmethod
    def from_json(cls, value: object) -> "LatestTopic":
        """把模型给的最新话题变成对象。

        Args:
            value: JSON 里的最新话题。

        Returns:
            合法的最新话题。

        Raises:
            SummaryOutputError: 字段或引用不合法。
        """
        if not isinstance(value, dict) or set(value) != {"text", "source_refs"}:
            raise SummaryOutputError("最新话题只能有 text 和 source_refs 两个键。")
        return cls(
            text=_required_text(value.get("text"), "最新话题"),
            source_refs=SourceRef.from_json_list(value.get("source_refs"), "最新话题"),
        )


@dataclass(frozen=True)
class SceneState:
    """进行中的虚构场景状态；现实陪聊没有这一块。

    Attributes:
        location: 当前场景所在地点；未明确时为 None。
        story_time: 当前剧情所处时间；未明确时为 None。
        participants: 当前在场的参与者名称元组。
        ongoing_actions: 正在进行的动作描述元组。
        relationship_context: 场景内相关人物关系背景元组。
        character_known_information: 角色已知的关键信息元组。
        character_unknown_information: 角色尚未知晓的关键信息元组。
        source_refs: 支撑该场景状态的来源引用元组。
    """

    location: str | None = None
    story_time: str | None = None
    participants: tuple[str, ...] = ()
    ongoing_actions: tuple[str, ...] = ()
    relationship_context: tuple[str, ...] = ()
    character_known_information: tuple[str, ...] = ()
    character_unknown_information: tuple[str, ...] = ()
    source_refs: tuple[SourceRef, ...] = ()

    @classmethod
    def from_json(cls, value: object) -> "SceneState":
        """把模型给的剧情状态变成对象。

        Args:
            value: JSON 里的剧情状态。

        Returns:
            合法的剧情状态。

        Raises:
            SummaryOutputError: 字段或引用不合法。
        """
        if not isinstance(value, dict):
            raise SummaryOutputError("剧情状态必须是对象。")
        return cls(
            location=_optional_text(value.get("location")),
            story_time=_optional_text(value.get("story_time")),
            participants=SceneState._text_tuple(value.get("participants"), "剧情参与者"),
            ongoing_actions=SceneState._text_tuple(value.get("ongoing_actions"), "进行中动作"),
            relationship_context=SceneState._text_tuple(value.get("relationship_context"), "关系"),
            character_known_information=SceneState._text_tuple(
                value.get("character_known_information"), "角色已知信息",
            ),
            character_unknown_information=SceneState._text_tuple(
                value.get("character_unknown_information"), "角色未知信息",
            ),
            source_refs=SourceRef.from_json_list(value.get("source_refs"), "剧情状态"),
        )


    @staticmethod
    def _text_tuple(value: object, name: str) -> tuple[str, ...]:
        """读取一组文本。

        Args:
            value: JSON 里的数组。
            name: 出错时显示的字段名。

        Returns:
            文本元组。

        Raises:
            SummaryOutputError: 数组里不是文本。
        """
        items = _as_list(value)
        for item in items:
            if not isinstance(item, str):
                raise SummaryOutputError(f"{name}必须是文本数组。")
        return tuple(items)


@dataclass(frozen=True)
class GeneratedSummary:
    """通过校验的摘要产物，发布时由仓储补齐窗口、范围与快照标识。

    Attributes:
        summary_text: 渲染后的摘要正文 Markdown 文本。
        summary_json: 结构化摘要的 JSON 字典表示。
        content_hash: 摘要正文的 SHA-256 内容指纹。
    """

    summary_text: str
    summary_json: dict[str, object]
    content_hash: str


@dataclass(frozen=True)
class SummaryDocument:
    """一份交接摘要的完整结构。

    Attributes:
        summary: 按事项组织的叙事总结。
        commitments: 仍有效的约定。
        active_thread: 明确的话题转换。
        object_bindings: 指代与扮演绑定。
        tone_context: 对方的情绪脉络。
        unresolved_questions: 未答问题。
        latest_topic: 最新话题。
        source_refs: 摘要正文的依据，不能为空。
        scene_state: 剧情状态。
        keywords: 本窗口实际聊过的话题词。
    """

    summary: str
    commitments: tuple[Commitment, ...] = ()
    active_thread: str | None = None
    object_bindings: tuple[ObjectBinding, ...] = ()
    tone_context: tuple[ToneContext, ...] = ()
    unresolved_questions: tuple[UnresolvedQuestion, ...] = ()
    latest_topic: LatestTopic | None = None
    source_refs: tuple[SourceRef, ...] = ()
    scene_state: SceneState | None = None
    keywords: tuple[str, ...] = ()

    @classmethod
    def from_json(cls, value: object) -> "SummaryDocument":
        """把模型给的 JSON 校验成摘要。

        Args:
            value: 解析后的 JSON。

        Returns:
            校验通过的摘要。

        Raises:
            SummaryOutputError: 结构、必填项或来源引用不合法。
        """

        if not isinstance(value, dict):
            raise SummaryOutputError("模型摘要必须是 JSON 对象。")
        unknown = set(value) - set(cls.__dataclass_fields__)
        if unknown:
            raise SummaryOutputError("摘要包含协议外字段：" + "、".join(sorted(unknown)))
        summary = value.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise SummaryOutputError("摘要缺少正文。")
        document = cls(
            summary=summary,
            commitments=tuple(Commitment.from_json(item) for item in _as_list(value.get("commitments"))),
            active_thread=_optional_text(value.get("active_thread")),
            object_bindings=tuple(
                ObjectBinding.from_json(item) for item in _as_list(value.get("object_bindings"))
            ),
            tone_context=tuple(
                ToneContext.from_json(item) for item in _as_list(value.get("tone_context"))
            ),
            unresolved_questions=tuple(
                UnresolvedQuestion.from_json(item)
                for item in _as_list(value.get("unresolved_questions"))
            ),
            latest_topic=(
                None if value.get("latest_topic") is None
                else LatestTopic.from_json(value.get("latest_topic"))
            ),
            source_refs=SourceRef.from_json_list(value.get("source_refs"), "summary"),
            scene_state=(
                None if value.get("scene_state") is None
                else SceneState.from_json(value.get("scene_state"))
            ),
            keywords=SummaryDocument._keywords(value.get("keywords")),
        )
        if not document.collect_source_refs():
            raise SummaryOutputError("摘要没有任何来源引用。")
        return document

    def collect_source_refs(self) -> set[SourceRef]:
        """收集正文和所有非空分区的来源引用。

        Returns:
            去重后的引用集合。
        """

        refs = set(self.source_refs)
        for item in (*self.commitments, *self.object_bindings, *self.tone_context,
                     *self.unresolved_questions):
            refs.update(item.source_refs)
        if self.latest_topic is not None:
            refs.update(self.latest_topic.source_refs)
        if self.scene_state is not None:
            refs.update(self.scene_state.source_refs)
        return refs

    def to_json(self) -> dict[str, object]:
        """返回结构化摘要，供下一份摘要继承。

        Returns:
            与 ``from_json`` 互逆的字典。
        """

        def refs(items: tuple[SourceRef, ...]) -> list[dict[str, object]]:
            """把来源引用排成列表。"""
            return [item.to_json() for item in items]

        return {
            "summary": self.summary,
            "commitments": [
                {
                    "commitment_id": item.commitment_id,
                    "role": item.role,
                    "text": item.text,
                    "revision": item.revision,
                    "status": item.status.value,
                    "source_refs": refs(item.source_refs),
                    "decided_on": item.decided_on.isoformat(),
                    "planned_for": item.planned_for.isoformat() if item.planned_for else None,
                }
                for item in self.commitments
            ],
            "active_thread": self.active_thread,
            "object_bindings": [
                {
                    "reference": item.reference,
                    "object": item.object,
                    "source_refs": refs(item.source_refs),
                }
                for item in self.object_bindings
            ],
            "tone_context": [
                {
                    "emotion": item.emotion,
                    "temporal_context": item.temporal_context,
                    "current_status": item.current_status,
                    "source_refs": refs(item.source_refs),
                }
                for item in self.tone_context
            ],
            "unresolved_questions": [
                {"text": item.text, "source_refs": refs(item.source_refs)}
                for item in self.unresolved_questions
            ],
            "latest_topic": None if self.latest_topic is None else {
                "text": self.latest_topic.text,
                "source_refs": refs(self.latest_topic.source_refs),
            },
            "source_refs": refs(self.source_refs),
            "keywords": list(self.keywords),
            "scene_state": None if self.scene_state is None else {
                "location": self.scene_state.location,
                "story_time": self.scene_state.story_time,
                "participants": list(self.scene_state.participants),
                "ongoing_actions": list(self.scene_state.ongoing_actions),
                "relationship_context": list(self.scene_state.relationship_context),
                "character_known_information": list(self.scene_state.character_known_information),
                "character_unknown_information": list(self.scene_state.character_unknown_information),
                "source_refs": refs(self.scene_state.source_refs),
            },
        }

    def render(self) -> str:
        """把摘要渲染成给下一窗口看的紧凑 JSON。

        Returns:
            分区用中文键、去掉空分区的 JSON 文本；不含来源引用。
        """

        sections: dict[str, object] = {
            "历史": self.summary,
            "有效约定": [
                {
                    "主体": item.role,
                    "内容": item.text,
                    "决定日期": item.decided_on.isoformat(),
                    "执行日期": item.planned_for.isoformat() if item.planned_for else None,
                }
                for item in self.commitments
                if item.status == CommitmentStatus.ACTIVE
            ],
            "当前对话主线": self.active_thread,
            "指代关系": [{"称呼": item.reference, "含义": item.object} for item in self.object_bindings],
            "语气背景": [
                {"情绪": item.emotion, "时间": item.temporal_context, "状态": item.current_status}
                for item in self.tone_context
            ],
            "未完成事项": [item.text for item in self.unresolved_questions],
            "最新话题": self.latest_topic.text if self.latest_topic else None,
            "聊天关键词": list(self.keywords),
        }
        scene = self.scene_state
        if scene is not None:
            sections["剧情状态"] = {
                "地点": scene.location,
                "时间": scene.story_time,
                "参与者": scene.participants,
                "进行中动作": scene.ongoing_actions,
                "关系": scene.relationship_context,
                "角色已知": scene.character_known_information,
                "角色未知": scene.character_unknown_information,
            }
        rendered = {key: value for key, value in sections.items() if value}
        return json.dumps(rendered, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def for_publication(self) -> GeneratedSummary:
        """将已校验的摘要组织为写入快照所需的三项内容。"""
        return GeneratedSummary(
            summary_text=self.render(),
            summary_json=self.to_json(),
            content_hash=self.content_hash(),
        )

    def content_hash(self) -> str:
        """返回渲染文本的稳定哈希，用于比较两次生成是否相同。

        Returns:
            十六进制的 SHA-256。
        """

        return hashlib.sha256(self.render().encode("utf-8")).hexdigest()


    @staticmethod
    def _keywords(value: object) -> tuple[str, ...]:
        """读取话题关键词：至少一个，去重，不带首尾空白。

        Args:
            value: JSON 里的关键词数组。

        Returns:
            关键词元组。

        Raises:
            SummaryOutputError: 为空、重复或带空白。
        """
        items = _as_list(value)
        if not items:
            raise SummaryOutputError("摘要缺少话题关键词。")
        words = []
        for item in items:
            if not isinstance(item, str) or not item.strip() or item != item.strip():
                raise SummaryOutputError("关键词必须是非空文本且没有首尾空白。")
            words.append(item)
        if len({word.casefold() for word in words}) != len(words):
            raise SummaryOutputError("关键词不能重复。")
        return tuple(words)


def _as_list(value: object) -> list:
    """把 null 当成空列表，其它非列表值报错。

    Args:
        value: JSON 里的一段。

    Returns:
        列表。

    Raises:
        SummaryOutputError: 给了列表以外的类型。
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise SummaryOutputError("摘要分区必须是数组。")
    return value


def _required_text(value: object, name: str) -> str:
    """读取必填文本。

    Args:
        value: JSON 里的值。
        name: 出错时说这个字段叫什么。

    Returns:
        非空文本。

    Raises:
        SummaryOutputError: 不是非空文本。
    """
    if not isinstance(value, str) or not value.strip():
        raise SummaryOutputError(f"{name}不能为空。")
    return value


def _optional_text(value: object) -> str | None:
    """读取可空文本。

    Args:
        value: JSON 里的值。

    Returns:
        文本或 None。

    Raises:
        SummaryOutputError: 既不是文本也不是 null。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise SummaryOutputError("可空分区必须是文本或 null。")
    return value


@dataclass(frozen=True)
class SummarySnapshot:
    """一份已经生成好的摘要，供后继窗口使用。

    Attributes:
        snapshot_id: 快照标识。
        window_id: 所属窗口。
        summary_text: 渲染后的摘要文本。
        summary_json: 结构化摘要，供下一份摘要继承。
        from_turn_seq: 覆盖范围的起点。
        through_turn_seq: 覆盖范围的终点。
        content_hash: 摘要文本的哈希。
    """

    snapshot_id: str
    window_id: str
    summary_text: str
    summary_json: dict
    from_turn_seq: int
    through_turn_seq: int
    content_hash: str
    state: str = "ready"

    @staticmethod
    def collect_source_turn_ids(payload: object) -> tuple[str, ...]:
        """从结构化摘要里收集各分区明列的 turn_id，去重排序。

        结构化摘要的每个分区都有 `source_refs` 列表，元素带 `turn_id`。旧快照可能
        只有正文或结构不完整，这时按空集合处理，不虚构引用。

        Args:
            payload: 已发布快照的结构化内容，可以是任意 JSON 值。

        Returns:
            去重排序后的轮次标识。
        """

        found: set[str] = set()

        def walk(value: object) -> None:
            """递归收集摘要各层来源引用中的回合标识。"""
            if isinstance(value, dict):
                refs = value.get("source_refs")
                if isinstance(refs, list):
                    for ref in refs:
                        if isinstance(ref, dict) and isinstance(ref.get("turn_id"), str):
                            found.add(ref["turn_id"])
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)

        walk(payload)
        return tuple(sorted(found))
