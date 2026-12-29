"""定义画像审核的底稿、变更操作及可恢复的审核结果。

输入处理器和解析器负责临时编号。这里使用真实画像与回合标识，把操作整理成待发布正文。
结果只保存受影响的条目及全量有效画像的版本清单，正式写入由发布事务负责。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from math import ceil
from typing import Any
from uuid import uuid4

from contracts.memory import UserProfileCategory, UserProfileOperation, UserProfileStatus
from shared.errors import StoredPayloadError

from .document import UserProfileDocument
from .extraction import (
    UserProfileExtraction,
    UserProfileOutputError,
    UserProfileReviewSource,
    UserProfileSelectionNote,
    UserProfileTurnEvidence,
)

DEFAULT_REVIEW_PAGE_SIZE = 15
_CATEGORY_ORDER = {category: index for index, category in enumerate(UserProfileCategory)}


def collect_involved_categories(drafts: Sequence[UserProfileExtraction]) -> tuple[UserProfileCategory, ...]:
    """收集多路提取候选中涉及的全部主栏目与相邻候选栏目（去重保序）。

    由 `UserProfileInputProcessor` 与 `UserProfileJobRules` 共用，确保审核取材
    与提交前底稿复核始终使用完全一致的栏目范围。
    """
    categories: dict[UserProfileCategory, None] = {}
    for draft in drafts:
        for candidate in draft.candidates:
            categories[candidate.category] = None
            for category in candidate.related_categories:
                categories[category] = None
    return tuple(categories)


@dataclass(frozen=True)
class PublishedUserProfile:
    """仓储在同一读会话中取出的单条当前有效画像及其正式版本号。

    Attributes:
        fact_id: 用户画像正式标识。
        revision: 当前正式版本号。
        document: 已通过指纹与归属校验的不可变正文。
    """

    fact_id: str
    revision: int
    document: UserProfileDocument


@dataclass(frozen=True)
class UserProfileReviewNumbering:
    """审核阶段固定的全局整数编号表（`profile_ref: 1..M` ↔ `fact_id`）。

    跨页共享同一张编号表，保证模型翻阅任意页时看到的 `profile_ref` 唯一且不重号，
    并随 `LlmCallProgress` 持久化，重启回放时直接恢复而不重新查库。
    """

    profile_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        """校验编号表内不含空标识或重复标识。"""
        if any(not isinstance(fact_id, str) or not fact_id.strip() for fact_id in self.profile_ids):
            raise ValueError("画像编号表不能包含空标识")
        if len(set(self.profile_ids)) != len(self.profile_ids):
            raise ValueError("画像编号表不能包含重复标识")

    @classmethod
    def build(cls, profiles: Sequence[PublishedUserProfile]) -> "UserProfileReviewNumbering":
        """按 7 大栏目固定顺序与得知时间倒序为全部有效画像分配唯一编号。"""
        ordered = sorted(
            profiles,
            key=lambda item: (
                _CATEGORY_ORDER[item.document.category],
                -item.document.acquired_at.timestamp(),
                item.fact_id,
            ),
        )
        return cls(tuple(item.fact_id for item in ordered))

    def profile_number(self, fact_id: str) -> int:
        """查询正式标识对应的从 1 开始整数编号。"""
        try:
            return self.profile_ids.index(fact_id) + 1
        except ValueError as exc:
            raise KeyError(f"未知用户画像标识：{fact_id}") from exc

    def profile_id(self, profile_ref: int) -> str:
        """将模型输出的整数 `profile_ref` 还原为正式画像标识。"""
        if type(profile_ref) is not int or not (1 <= profile_ref <= len(self.profile_ids)):
            raise UserProfileOutputError(f"profile_ref 编号 {profile_ref!r} 不存在")
        return self.profile_ids[profile_ref - 1]

    def to_json(self) -> list[str]:
        """序列化为按编号顺序排列的正式标识列表。"""
        return list(self.profile_ids)

    @classmethod
    def from_json(cls, data: object) -> "UserProfileReviewNumbering":
        """从任务快照还原编号表。"""
        if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
            raise StoredPayloadError("画像审核编号表损坏")
        try:
            return cls(tuple(data))
        except ValueError as exc:
            raise StoredPayloadError("画像审核编号表损坏") from exc


@dataclass(frozen=True)
class UserProfileReviewBase:
    """同角色全部有效画像的版本清单，独立于日记、事件和主题的更新。"""

    revisions: tuple[tuple[str, int], ...]

    @classmethod
    def from_revisions(cls, revisions: Mapping[str, int]) -> "UserProfileReviewBase":
        """按正式标识固定版本顺序，让数据库返回顺序不影响底稿比较。"""
        if any(not fact_id or type(version) is not int or version < 1 for fact_id, version in revisions.items()):
            raise ValueError("画像审核底稿版本无效")
        return cls(tuple(sorted(revisions.items())))


@dataclass(frozen=True, kw_only=True)
class UserProfileChange:
    """解析器还原真实标识后的一条审核操作。

    target_id 是保留或撤下的主画像，merge_ids 只包含额外撤下的画像。
    source_turn_ids 仅引用本批原文，历史合并的证据由后端继承。
    """

    operation: UserProfileOperation
    source_turn_ids: tuple[str, ...]
    target_id: str | None = None
    merge_ids: tuple[str, ...] = ()
    change_reason: str | None = None
    category: UserProfileCategory | None = None
    name: str | None = None
    statement: str | None = None
    rationale: str | None = None
    usage_scenarios: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """约束四种操作的目标、正文和必需证据，错误交给模型纠正。"""
        if not isinstance(self.operation, UserProfileOperation):
            raise UserProfileOutputError("未知画像操作")
        if self.operation is UserProfileOperation.ADD:
            if self.target_id is not None:
                raise UserProfileOutputError("新增画像不能指定已有目标")
        elif not self.target_id or not (self.change_reason or "").strip():
            raise UserProfileOutputError("修改已有画像需要目标和变更理由")

        if self.operation is UserProfileOperation.MERGE:
            if not self.merge_ids or len(set(self.affected_ids)) != len(self.affected_ids):
                raise UserProfileOutputError("合并需要主画像和至少一个不同的来源画像，不可重复")
        elif self.merge_ids or not self.source_turn_ids:
            raise UserProfileOutputError("非合并操作必须引用本批回合，且不能指定合并来源")

        if self.operation is UserProfileOperation.ARCHIVE:
            if any((self.category, self.name, self.statement, self.rationale, self.usage_scenarios)):
                raise UserProfileOutputError("归档沿用原正文，不能同时改写")
        elif not self.category or not (self.name or "").strip() or not (self.statement or "").strip():
            raise UserProfileOutputError("新增、改写和合并必须提供分类、标题与完整结论")

    @property
    def affected_ids(self) -> tuple[str, ...]:
        """列出本操作触及的已有画像，主画像排在首位。"""
        return (self.target_id, *self.merge_ids) if self.target_id else ()

    def prepare_documents(
        self, source: UserProfileReviewSource, active: Mapping[str, UserProfileDocument],
    ) -> tuple[UserProfileDocument, ...]:
        """根据本批证据和有效底稿生成待发布的完整正文。

        Args:
            source: 提取阶段保留的回合证据表。
            active: 与审核底稿对应的有效画像，按正式标识查找。

        Returns:
            主画像及合并时需要一并归档的其他画像。
        """
        originals = []
        for fact_id in self.affected_ids:
            document = active.get(fact_id)
            if (document is None or document.fact_id != fact_id or document.character_id != source.character_id
                    or document.status is not UserProfileStatus.ACTIVE):
                raise UserProfileOutputError("操作目标不属于当前角色的有效画像")
            originals.append(document)

        # 只接受本批可引用回合。按原文顺序回填，重复编号不重复记证据。
        requested = set(self.source_turn_ids)
        turns = [turn for turn in source.turn_evidences if turn.turn_id in requested]
        if {turn.turn_id for turn in turns} != requested:
            raise UserProfileOutputError("画像引用了本批以外的回合")
        evidence = self._collect_evidence(originals, turns)
        if self.operation is UserProfileOperation.ARCHIVE:
            return (replace(originals[0], status=UserProfileStatus.ARCHIVED, **evidence),)

        primary = UserProfileDocument(
            fact_id=self.target_id or str(uuid4()), character_id=source.character_id,
            category=self.category, name=self.name, statement=self.statement,
            rationale=self.rationale, usage_scenarios=self.usage_scenarios, **evidence,
        )
        retired = tuple(
            replace(item, status=UserProfileStatus.ARCHIVED, operation=UserProfileOperation.ARCHIVE,
                    change_reason=self.change_reason)
            for item in originals[1:]
        )
        return (primary, *retired)

    def _collect_evidence(
        self, originals: list[UserProfileDocument], turns: list[UserProfileTurnEvidence],
    ) -> dict[str, object]:
        """从真实回合和历史画像汇总正式正文的变更依据。

        Args:
            originals: 主画像及被合并的历史画像，新增时为空。
            turns: 本次变更引用的原文回合，纯历史合并时为空。

        Returns:
            用于构造或替换画像正文的来源、时间及操作信息。
        """
        latest_turn = max(turns, key=lambda turn: turn.acquired_at, default=None)
        if latest_turn and originals and latest_turn.acquired_at < max(item.acquired_at for item in originals):
            raise UserProfileOutputError("较早证据不能覆盖较新的画像结论")

        # 修正或撤销时原证据保留在旧版本，避免把已否认的原话当作新结论的支持。
        # 合并仅用于相容事实，纯历史合并不能用后台执行时间刷新获知时间。
        inherited = originals if self.operation is UserProfileOperation.MERGE else ()
        turn_ids = [turn_id for item in inherited for turn_id in item.evidence_turn_ids]
        quotes = [quote for item in inherited for quote in item.evidence_quotes]
        times = [item.acquired_at for item in inherited]
        for turn in turns:
            turn_ids.append(turn.turn_id)
            quotes.extend(turn.user_messages)
            times.append(turn.acquired_at)

        return {
            "acquired_at": max(times),
            "evidence_turn_ids": tuple(dict.fromkeys(turn_ids)),
            "evidence_quotes": tuple(dict.fromkeys(quotes)),
            "source_window_id": latest_turn.window_id if latest_turn else None,
            "change_reason": self.change_reason,
            "operation": self.operation,
        }


@dataclass(frozen=True)
class UserProfileReviewResult:
    """已审核的写入计划，空正文列表表示审核通过但无需变更。"""

    base: UserProfileReviewBase
    documents: tuple[UserProfileDocument, ...]

    @classmethod
    def build(
        cls, base: UserProfileReviewBase, active: Mapping[str, UserProfileDocument],
        source: UserProfileReviewSource, changes: tuple[UserProfileChange, ...],
    ) -> "UserProfileReviewResult":
        """把同一底稿上的独立变更展开为可一次性发布的正文。

        Args:
            base: 审核时固定的全部有效画像版本。
            active: 对应版本的正式正文。
            source: 生成阶段的来源材料。
            changes: 解析并还原真实标识的操作序列。

        Returns:
            包含底稿及待写正文的不可变审核结果。
        """
        if set(active) != set(dict(base.revisions)):
            raise ValueError("画像底稿与有效正文清单不一致")
        touched = set()
        documents = []
        for change in changes:
            # 所有操作都以同一份原始底稿为准，禁止先合并再修改同一目标。
            if touched.intersection(change.affected_ids):
                raise UserProfileOutputError("同一画像在一次审核中只能参与一个操作")
            touched.update(change.affected_ids)
            documents.extend(change.prepare_documents(source, active))
        return cls(base, tuple(documents))

    def to_json(self) -> dict[str, object]:
        """保存正式标识和完整正文，重试发布不重新分配新增画像标识。"""
        return {
            "revisions": dict(self.base.revisions),
            "documents": [document.to_json() for document in self.documents],
        }

    @classmethod
    def from_json(cls, data: dict) -> "UserProfileReviewResult":
        """从任务进度还原固定底稿和待发布正文。"""
        if not isinstance(data["revisions"], dict) or not isinstance(data["documents"], list):
            raise ValueError("审核底稿或待发布画像格式错误")
        base = UserProfileReviewBase.from_revisions(data["revisions"])
        return cls(base, tuple(UserProfileDocument.from_stored(item) for item in data["documents"]))


@dataclass(frozen=True)
class UserProfileReviewRequest:
    """提交给审核模型与解析器的完整请求，支持按页切片与崩溃回放恢复。

    Attributes:
        system_prompt: 已渲染用户称呼的审核系统提示词。
        payload: 首轮（第 1 页）模型输入 JSON 载荷。
        source: 生成阶段保存的跨窗来源材料与回合证据表。
        base: 审核开始时锁定的全量有效画像版本基线。
        active_documents: 全部有效画像的正式正文映射（以 `fact_id` 为键）。
        numbering: 跨页固定的全局 `profile_ref` 编号表。
        candidate_refs: 本次审核需要逐项覆盖的提取候选编号元组（`1..N`）。
        page_size: 每页展示给审核模型的已有画像条数，默认 10 条。
    """

    system_prompt: str
    payload: dict[str, Any]
    source: UserProfileReviewSource
    base: UserProfileReviewBase
    active_documents: Mapping[str, UserProfileDocument]
    numbering: UserProfileReviewNumbering
    candidate_refs: tuple[int, ...]
    page_size: int = DEFAULT_REVIEW_PAGE_SIZE

    def __post_init__(self) -> None:
        """校验分页大小、编号表与底稿正文集合一致。"""
        if type(self.page_size) is not int or self.page_size < 1:
            raise ValueError("审核每页画像条数必须为正整数")
        if set(self.numbering.profile_ids) != set(self.active_documents):
            raise ValueError("审核编号表与有效画像正文集合不一致")
        if set(dict(self.base.revisions)) != set(self.active_documents):
            raise ValueError("审核底稿版本与有效画像正文集合不一致")

    @property
    def total_profiles(self) -> int:
        """返回本角色当前有效画像总数。"""
        return len(self.numbering.profile_ids)

    @property
    def total_pages(self) -> int:
        """返回已有画像分页总页数（零画像时为 1 页空列表）。"""
        if not self.numbering.profile_ids:
            return 1
        return ceil(len(self.numbering.profile_ids) / self.page_size)

    def page_slice(self, page_number: int) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
        """按 1-based 页码切出该页按 7 大栏目分组的已有画像及分页元信息。

        Args:
            page_number: 从 1 开始的页码。

        Returns:
            `(按栏目分组的本页画像字典, 分页元信息字典)`。

        Raises:
            ValueError: 页码超出 `1..total_pages` 范围。
        """
        if type(page_number) is not int or not (1 <= page_number <= self.total_pages):
            raise ValueError(f"审核页码 {page_number} 超出范围 1..{self.total_pages}")

        start = (page_number - 1) * self.page_size
        end = start + self.page_size
        page_fact_ids = self.numbering.profile_ids[start:end]

        grouped: dict[str, list[dict[str, Any]]] = {}
        for offset, fact_id in enumerate(page_fact_ids, start=start + 1):
            document = self.active_documents[fact_id]
            grouped.setdefault(document.category.value, []).append({
                "profile_ref": offset,
                "name": document.name,
                "statement": document.statement,
                "rationale": document.rationale,
                "usage_scenarios": list(document.usage_scenarios),
                "evidence_quotes": list(document.evidence_quotes),
                "acquired_at": document.acquired_at.isoformat(),
            })

        shown_so_far = min(end, self.total_profiles)
        remaining = max(0, self.total_profiles - shown_so_far)
        page_meta: dict[str, Any] = {
            "page": page_number,
            "total_pages": self.total_pages,
            "page_size": self.page_size,
            "shown_count": len(page_fact_ids),
            "shown_so_far": shown_so_far,
            "total_count": self.total_profiles,
            "remaining_count": remaining,
            "has_more": remaining > 0,
        }
        return grouped, page_meta

    def to_call_source(self) -> dict[str, Any]:
        """序列化为可保存在 `LlmCallProgress.source` 的可恢复元数据。"""
        return {
            "revisions": dict(self.base.revisions),
            "numbering": self.numbering.to_json(),
            "active_documents": [
                self.active_documents[fact_id].to_json()
                for fact_id in self.numbering.profile_ids
            ],
            "candidate_refs": list(self.candidate_refs),
            "page_size": self.page_size,
        }

    @classmethod
    def from_call_source(
        cls,
        *,
        system_prompt: str,
        payload: dict[str, Any],
        source: UserProfileReviewSource,
        call_source: Mapping[str, Any],
    ) -> "UserProfileReviewRequest":
        """从 `LlmCallProgress` 恢复完整审核请求，回放时无需重新查库或读原文。"""
        try:
            base = UserProfileReviewBase.from_revisions(call_source["revisions"])
            numbering = UserProfileReviewNumbering.from_json(call_source["numbering"])
            raw_docs = call_source["active_documents"]
            if not isinstance(raw_docs, list):
                raise ValueError("active_documents 必须为数组")
            active_documents = {
                doc.fact_id: doc
                for doc in (UserProfileDocument.from_stored(item) for item in raw_docs)
            }
            raw_refs = call_source["candidate_refs"]
            if not isinstance(raw_refs, list) or not all(type(ref) is int and ref >= 1 for ref in raw_refs):
                raise ValueError("candidate_refs 必须为正整数数组")
            page_size = call_source.get("page_size", DEFAULT_REVIEW_PAGE_SIZE)
            return cls(
                system_prompt=system_prompt,
                payload=payload,
                source=source,
                base=base,
                active_documents=active_documents,
                numbering=numbering,
                candidate_refs=tuple(raw_refs),
                page_size=page_size,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StoredPayloadError("恢复用户画像审核请求失败") from exc


@dataclass(frozen=True)
class UserProfileReviewTurnOutcome:
    """审核多轮对话中单轮输出解析后的业务动作。

    Attributes:
        continue_paging: 为 True 表示当前尚有未展示页，生成器应继续发送下一页；
            为 False 表示已到达最后一页并成功构造了可落库的审核结果。
        result: `continue_paging` 为 False 时的最终审核结果；翻页中为 None。
        selection_notes: 最后一页输出保留的取舍说明元组。
    """

    continue_paging: bool
    result: UserProfileReviewResult | None = None
    selection_notes: tuple[UserProfileSelectionNote, ...] = ()
