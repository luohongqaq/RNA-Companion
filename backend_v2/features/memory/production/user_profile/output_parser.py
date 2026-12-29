"""解析用户画像提取与审核输出，按编号还原来源并执行全覆盖硬校验。

与 `EventOutputParser` 保持同一套校验与错误汇总风格：
- 提取阶段：校验候选与可选 `related_categories`，按整数 `source_turn_ids`
  自动回填 `evidence_quotes` 并取最晚回合时间作为 `acquired_at`。
- 审核阶段：未展示完所有页时强制要求 `{"status": "continue"}` 继续翻页；
  最后一页逐项校验 4 类操作（`add / revise / archive / merge`）、强制核对全部
  `candidate_ref` 均已认领或说明排除原因，并构造 `UserProfileReviewResult`。
"""

import json

from contracts.memory import UserProfileCategory, UserProfileOperation
from shared.llm_output import LlmOutputError, LlmOutputParser

from ...domain.json_reading import JsonReader
from ...domain.profile.extraction import (
    UserProfileCandidate,
    UserProfileExplicitAction,
    UserProfileExtraction,
    UserProfileExtractionRequest,
    UserProfileOutputError,
    UserProfileSelectionDecision,
    UserProfileSelectionNote,
    UserProfileTurnEvidence,
)
from ...domain.profile.review import (
    UserProfileChange,
    UserProfileReviewRequest,
    UserProfileReviewResult,
    UserProfileReviewTurnOutcome,
)
from ..output_parser import MemoryOutputParser

_JSON = JsonReader(UserProfileOutputError)
_NOTE_FIELDS = {"item", "decision", "reason", "source_turn_ids"}
_REVIEW_NOTE_FIELDS = {"item", "decision", "reason", "candidate_refs", "source_turn_ids"}
_CANDIDATE_REQUIRED_FIELDS = {
    "category",
    "name",
    "statement",
    "rationale",
    "usage_scenarios",
    "explicit_action",
    "source_turn_ids",
}
_CANDIDATE_ALLOWED_FIELDS = _CANDIDATE_REQUIRED_FIELDS | {"related_categories"}
_OPERATION_FIELDS = {
    "op",
    "target_ref",
    "merge_refs",
    "handled_candidate_refs",
    "category",
    "name",
    "statement",
    "rationale",
    "usage_scenarios",
    "change_reason",
    "source_turn_ids",
}


class UserProfileOutputParser(MemoryOutputParser):
    """校验用户画像多路提取与多轮审核输出的 JSON 协议与编号引用。"""

    @classmethod
    def parse_extraction(
        cls, content: str, request: UserProfileExtractionRequest,
    ) -> UserProfileExtraction:
        """解析单路画像提取输出，按原始下标汇总所有字段错误。

        Args:
            content: 提取模型返回的 JSON 文本。
            request: 含本窗回合证据表的提取请求。

        Returns:
            通过协议校验并已自动回填原话与得知时间的 `UserProfileExtraction`。

        Raises:
            UserProfileOutputError: 输出结构、枚举取值或回合引用无效。
        """
        try:
            raw = cls._read_lists(content, "selection_notes", "candidates")
        except LlmOutputError as error:
            raise UserProfileOutputError(error.errors) from error

        evidence_by_number = request.evidence_by_turn_number()
        notes: list[UserProfileSelectionNote] = []
        candidates: list[UserProfileCandidate] = []
        errors: list[str] = []

        for index, raw_note in enumerate(raw["selection_notes"]):
            try:
                notes.append(cls._parse_selection_note(raw_note, evidence_by_number))
            except UserProfileOutputError as error:
                errors.extend(f"selection_notes[{index}]：{message}" for message in error.errors)
            except ValueError as error:
                errors.append(f"selection_notes[{index}]：{error}")

        for index, raw_candidate in enumerate(raw["candidates"]):
            try:
                candidates.append(cls._parse_candidate(raw_candidate, evidence_by_number))
            except UserProfileOutputError as error:
                errors.extend(f"candidates[{index}]：{message}" for message in error.errors)
            except ValueError as error:
                errors.append(f"candidates[{index}]：{error}")

        if errors:
            raise UserProfileOutputError(errors)
        return UserProfileExtraction(candidates=tuple(candidates), selection_notes=tuple(notes))

    @classmethod
    def parse_review(
        cls,
        content: str,
        request: UserProfileReviewRequest,
        *,
        current_page: int,
    ) -> UserProfileReviewTurnOutcome:
        """解析审核多轮对话中的单轮模型输出。

        Args:
            content: 审核模型返回的 JSON 文本。
            request: 当前审核请求（含全量底稿、编号表与候选编号集合）。
            current_page: 本轮已展示到的 1-based 页码。

        Returns:
            未看完时返回 `continue_paging=True`；最后一页返回完整 `UserProfileReviewResult`。

        Raises:
            UserProfileOutputError: 协议结构、编号引用、操作规则或候选全覆盖校验失败。
        """
        if current_page < request.total_pages:
            return cls._parse_review_continue(content)

        try:
            raw = cls._read_lists(content, "selection_notes", "operations")
        except LlmOutputError as error:
            raise UserProfileOutputError(error.errors) from error

        evidence_by_number = {item.turn_number: item for item in request.source.turn_evidences}
        valid_candidate_refs = set(request.candidate_refs)
        notes: list[UserProfileSelectionNote] = []
        changes: list[UserProfileChange] = []
        excluded_candidate_refs: set[int] = set()
        handled_candidate_refs: set[int] = set()
        errors: list[str] = []

        for index, raw_note in enumerate(raw["selection_notes"]):
            try:
                note, note_refs = cls._parse_review_note(raw_note, evidence_by_number, valid_candidate_refs)
                notes.append(note)
                if note.decision is UserProfileSelectionDecision.EXCLUDE:
                    excluded_candidate_refs.update(note_refs)
            except UserProfileOutputError as error:
                errors.extend(f"selection_notes[{index}]：{message}" for message in error.errors)
            except ValueError as error:
                errors.append(f"selection_notes[{index}]：{error}")

        for index, raw_op in enumerate(raw["operations"]):
            try:
                change, op_refs = cls._parse_review_operation(
                    raw_op, request, evidence_by_number, valid_candidate_refs,
                )
                changes.append(change)
                handled_candidate_refs.update(op_refs)
            except UserProfileOutputError as error:
                errors.extend(f"operations[{index}]：{message}" for message in error.errors)
            except ValueError as error:
                errors.append(f"operations[{index}]：{error}")

        # 硬锚点校验：所有提取候选必须要么被操作认领，要么在 selection_notes 中明确排除。
        # 一个候选可以支持多项变更，但不能在同一份审核中又被排除。
        conflicts = sorted(handled_candidate_refs & excluded_candidate_refs)
        if conflicts:
            errors.append(f"候选编号 {conflicts} 不能同时采用和排除")
        missing_refs = sorted(valid_candidate_refs - handled_candidate_refs - excluded_candidate_refs)
        if missing_refs:
            errors.append(
                f"遗漏了提取候选编号 {missing_refs}，请核实后纳入 operations.handled_candidate_refs "
                "或在 selection_notes 中以 decision='exclude' 说明排除原因"
            )

        if errors:
            raise UserProfileOutputError(errors)

        review_result = UserProfileReviewResult.build(
            request.base,
            request.active_documents,
            request.source,
            tuple(changes),
        )
        return UserProfileReviewTurnOutcome(
            continue_paging=False,
            result=review_result,
            selection_notes=tuple(notes),
        )

    @staticmethod
    def _parse_review_continue(content: str) -> UserProfileReviewTurnOutcome:
        """校验中间页必须回复 `{"status": "continue"}`，不允许未看完提前交卷。"""
        try:
            raw = LlmOutputParser.load_json_object(content)
        except json.JSONDecodeError as error:
            raise UserProfileOutputError(
                '仍有未展示的已有用户画像，请仅输出合法 JSON {"status": "continue"} 以查看下一页。'
            ) from error
        if raw != {"status": "continue"}:
            raise UserProfileOutputError(
                '仍有未展示的已有用户画像，请先输出 {"status": "continue"} 查看下一页，全部看完后再提交最终变更。'
            )
        return UserProfileReviewTurnOutcome(continue_paging=True)

    @classmethod
    def _parse_selection_note(
        cls, raw: object, evidence_by_number: dict[int, UserProfileTurnEvidence],
    ) -> UserProfileSelectionNote:
        """解析并校验提取阶段单条取舍说明。"""
        note = _JSON.read_entry(raw, "selection_notes", _NOTE_FIELDS)
        decision = _JSON.read_enum(UserProfileSelectionDecision, note["decision"], "decision")
        evidences = cls._restore_evidences(note["source_turn_ids"], evidence_by_number)
        return UserProfileSelectionNote(
            item=_JSON.read_text(note["item"], "item"),
            decision=decision,
            reason=_JSON.read_text(note["reason"], "reason"),
            source_turn_ids=tuple(item.turn_id for item in evidences),
        )

    @classmethod
    def _parse_review_note(
        cls,
        raw: object,
        evidence_by_number: dict[int, UserProfileTurnEvidence],
        valid_candidate_refs: set[int],
    ) -> tuple[UserProfileSelectionNote, tuple[int, ...]]:
        """解析并校验审核阶段单条取舍说明及其覆盖的 `candidate_refs`。"""
        note = _JSON.read_entry(raw, "selection_notes", _REVIEW_NOTE_FIELDS)
        decision = _JSON.read_enum(UserProfileSelectionDecision, note["decision"], "decision")
        candidate_refs = cls._read_candidate_refs(note["candidate_refs"], "candidate_refs", valid_candidate_refs)
        evidences = cls._restore_evidences(note["source_turn_ids"], evidence_by_number, allow_empty=True)
        return (
            UserProfileSelectionNote(
                item=_JSON.read_text(note["item"], "item"),
                decision=decision,
                reason=_JSON.read_text(note["reason"], "reason"),
                source_turn_ids=tuple(item.turn_id for item in evidences),
            ),
            candidate_refs,
        )

    @classmethod
    def _parse_review_operation(
        cls,
        raw: object,
        request: UserProfileReviewRequest,
        evidence_by_number: dict[int, UserProfileTurnEvidence],
        valid_candidate_refs: set[int],
    ) -> tuple[UserProfileChange, tuple[int, ...]]:
        """解析并校验单条审核操作，将临时编号还原为真实画像与回合标识。"""
        item = _JSON.read_entry(raw, "operations", _OPERATION_FIELDS)
        operation = _JSON.read_enum(UserProfileOperation, item["op"], "op")

        raw_target = item["target_ref"]
        target_id = None if raw_target is None else request.numbering.profile_id(raw_target)

        raw_merge_refs = item["merge_refs"]
        if not isinstance(raw_merge_refs, list):
            raise UserProfileOutputError("merge_refs 必须是整数数组")
        merge_ids = tuple(request.numbering.profile_id(ref) for ref in raw_merge_refs)

        handled_refs = cls._read_candidate_refs(
            item["handled_candidate_refs"], "handled_candidate_refs", valid_candidate_refs,
        )

        allow_empty_turns = operation is UserProfileOperation.MERGE
        evidences = cls._restore_evidences(
            item["source_turn_ids"], evidence_by_number, allow_empty=allow_empty_turns,
        )

        raw_reason = item["change_reason"]
        change_reason = None if raw_reason is None else _JSON.read_text(raw_reason, "change_reason")

        if operation is UserProfileOperation.ARCHIVE:
            raw_scenarios = item["usage_scenarios"]
            if raw_scenarios not in (None, []):
                raise UserProfileOutputError("归档操作不能填写 usage_scenarios")
            change = UserProfileChange(
                operation=operation,
                source_turn_ids=tuple(ev.turn_id for ev in evidences),
                target_id=target_id,
                merge_ids=merge_ids,
                change_reason=change_reason,
                category=None if item["category"] is None else _JSON.read_enum(UserProfileCategory, item["category"], "category"),
                name=None if item["name"] is None else _JSON.read_text(item["name"], "name"),
                statement=None if item["statement"] is None else _JSON.read_text(item["statement"], "statement"),
                rationale=None if item["rationale"] is None else _JSON.read_text(item["rationale"], "rationale"),
                usage_scenarios=(),
            )
            return change, handled_refs

        category = _JSON.read_enum(UserProfileCategory, item["category"], "category")
        name = _JSON.read_text(item["name"], "name")
        statement = _JSON.read_text(item["statement"], "statement")
        rationale = None if item["rationale"] is None else _JSON.read_text(item["rationale"], "rationale")
        usage_scenarios = cls._read_usage_scenarios(item["usage_scenarios"])

        change = UserProfileChange(
            operation=operation,
            source_turn_ids=tuple(ev.turn_id for ev in evidences),
            target_id=target_id,
            merge_ids=merge_ids,
            change_reason=change_reason,
            category=category,
            name=name,
            statement=statement,
            rationale=rationale,
            usage_scenarios=usage_scenarios,
        )
        return change, handled_refs

    @classmethod
    def _parse_candidate(
        cls, raw: object, evidence_by_number: dict[int, UserProfileTurnEvidence],
    ) -> UserProfileCandidate:
        """解析单条画像候选，并按 `source_turn_ids` 自动回填原话与得知时间。"""
        if not isinstance(raw, dict):
            raise UserProfileOutputError("candidates 中的每项必须是 JSON 对象")
        missing = _CANDIDATE_REQUIRED_FIELDS - set(raw)
        extra = set(raw) - _CANDIDATE_ALLOWED_FIELDS
        if missing or extra:
            raise UserProfileOutputError(f"candidates 字段集合不符：缺少 {sorted(missing)}，多余 {sorted(extra)}")

        category = _JSON.read_enum(UserProfileCategory, raw["category"], "category")
        related_categories = cls._read_related_categories(raw.get("related_categories", []), category)
        name = _JSON.read_text(raw["name"], "name")
        statement = _JSON.read_text(raw["statement"], "statement")

        raw_rationale = raw["rationale"]
        rationale: str | None = None
        if raw_rationale is not None:
            rationale = _JSON.read_text(raw_rationale, "rationale")

        usage_scenarios = cls._read_usage_scenarios(raw["usage_scenarios"])

        raw_action = raw["explicit_action"]
        explicit_action: UserProfileExplicitAction | None = None
        if raw_action is not None:
            explicit_action = _JSON.read_enum(UserProfileExplicitAction, raw_action, "explicit_action")

        evidences = cls._restore_evidences(raw["source_turn_ids"], evidence_by_number)
        return UserProfileCandidate.from_evidence(
            evidences,
            category=category,
            related_categories=related_categories,
            name=name,
            statement=statement,
            rationale=rationale,
            usage_scenarios=usage_scenarios,
            explicit_action=explicit_action,
        )

    @staticmethod
    def _read_related_categories(
        value: object, primary: UserProfileCategory,
    ) -> tuple[UserProfileCategory, ...]:
        """校验 `related_categories` 为 0 到 2 个不重复主栏目的相邻栏目。"""
        if value is None:
            return ()
        if not isinstance(value, list) or len(value) > 2:
            raise UserProfileOutputError("related_categories 须为最多 2 个栏目的数组")
        result: list[UserProfileCategory] = []
        seen: set[UserProfileCategory] = set()
        for item in value:
            cat = _JSON.read_enum(UserProfileCategory, item, "related_categories")
            if cat is primary:
                raise UserProfileOutputError("related_categories 不能重复主栏目 category")
            if cat not in seen:
                seen.add(cat)
                result.append(cat)
        return tuple(result)

    @staticmethod
    def _read_usage_scenarios(value: object) -> tuple[str, ...]:
        """校验 `usage_scenarios` 为 1 到 3 条去重后的非空文本。"""
        if not isinstance(value, list) or not (1 <= len(value) <= 3):
            raise UserProfileOutputError("usage_scenarios 须为包含 1 到 3 条非空字符串的数组")
        result: list[str] = []
        seen: set[str] = set()
        for raw_text in value:
            cleaned = _JSON.read_text(raw_text, "usage_scenarios")
            if cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
        return tuple(result)

    @staticmethod
    def _read_candidate_refs(
        value: object, field_name: str, valid_candidate_refs: set[int],
    ) -> tuple[int, ...]:
        """核对审核输出中的候选编号数组，拒绝未知或非整数编号。"""
        if not isinstance(value, list):
            raise UserProfileOutputError(f"{field_name} 必须是整数数组")
        refs: list[int] = []
        seen: set[int] = set()
        for number in value:
            if type(number) is not int or number not in valid_candidate_refs:
                raise UserProfileOutputError(f"{field_name} 包含不存在的候选编号 {number!r}")
            if number not in seen:
                seen.add(number)
                refs.append(number)
        return tuple(refs)

    @staticmethod
    def _restore_evidences(
        raw_turn_ids: object,
        evidence_by_number: dict[int, UserProfileTurnEvidence],
        *,
        allow_empty: bool = False,
    ) -> tuple[UserProfileTurnEvidence, ...]:
        """核对整数回合编号数组并按原序去重返回对应证据元数据。"""
        if not isinstance(raw_turn_ids, list) or (not allow_empty and not raw_turn_ids):
            raise UserProfileOutputError("source_turn_ids 必须为非空整数数组")
        matched: list[UserProfileTurnEvidence] = []
        seen: set[int] = set()
        for number in raw_turn_ids:
            if type(number) is not int:
                raise UserProfileOutputError(f"source_turn_ids 必须包含整数编号，收到 {number!r}")
            evidence = evidence_by_number.get(number)
            if evidence is None:
                raise UserProfileOutputError(f"source_turn_ids 包含不存在的回合编号 {number}")
            if number not in seen:
                seen.add(number)
                matched.append(evidence)
        return tuple(matched)
