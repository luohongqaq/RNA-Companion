"""解析日记生成、审核和局部修改输出并恢复来源引用。

继承 MemoryOutputParser，负责按回合编号表还原真实标识、回填证据原话，
并按原始数组位置收集可局部纠错的条目错误。
"""

import json
from dataclasses import replace

from shared.llm_output import LlmOutputParser

from ...domain.daily.document import (
    ENTRY_FIELDS, ENTRY_SECTIONS, DailyChange, DailyChangeOperation, DailyDocument,
    DailyEntryError, DailyOutputError, IntentionOwner,
)
from ...domain.daily.generation import DailyGenerationRequest, DailyParseResult, MaterialNumbering
from ...domain.daily.review import (
    DailyIssueSeverity, DailyIssueType, DailyReviewDecision, DailyReviewIssue, DailyReviewResult, DailyRevision,
)
from ...domain.json_reading import JsonReader
from ..output_parser import MemoryOutputParser


class DailyOutputParser(MemoryOutputParser):
    """解析日记各阶段模型输出并执行引用还原与校验。"""

    @staticmethod
    def parse_daily_review(
        content: str, request: DailyGenerationRequest, *, local_changes: bool = False,
    ) -> DailyReviewResult:
        """按请求约定解析审核意见和修订结果。

        Args:
            content: 审核客户端返回的正文。
            request: 带有候选与原始编号表的审核请求。
            local_changes: 使用局部修改协议，旧版生成器仍要求完整修订稿。

        Returns:
            通过、替换稿或重新生成的原因。

        Raises:
            DailyOutputError: 审核协议不完整或修订结果无效，只需重试审核。
        """
        try:
            raw = LlmOutputParser.load_json_object(content)
        except json.JSONDecodeError as exc:
            raise DailyOutputError(f"审核结果第{exc.lineno}行第{exc.colno}列：{exc.msg}") from exc
        fields = {"review_result", "issues", "review_summary"}
        fields.add("changes" if local_changes else "approved_daily")
        if local_changes and "revised_title" in raw:
            fields.add("revised_title")
        reader = JsonReader(DailyOutputError)
        reader.read_entry(raw, "审核结果", fields)
        summary = reader.read_text(raw["review_summary"], "review_summary")
        if not isinstance(raw["issues"], list):
            raise DailyOutputError("issues 必须是数组")
        parsed_issues = []
        errors = []
        for index, issue in enumerate(raw["issues"]):
            try:
                parsed_issues.append(DailyOutputParser._parse_daily_issue(issue, request.numbering, local_changes))
            except DailyOutputError as exc:
                errors.append(f"issues[{index}]：{exc}")
        if errors:
            raise DailyOutputError(tuple(errors))
        issues = tuple(parsed_issues)
        body = raw.get("approved_daily")
        unchanged = body is None and raw.get("changes", []) == [] and raw.get("revised_title") is None
        match raw["review_result"]:
            case DailyReviewDecision.PASS if not issues and unchanged:
                return DailyReviewResult(DailyReviewDecision.PASS, summary, issues)
            case DailyReviewDecision.REJECT if unchanged and any(
                issue.severity is DailyIssueSeverity.CRITICAL for issue in issues
            ):
                return DailyReviewResult(DailyReviewDecision.REJECT, summary, issues)
            case DailyReviewDecision.REVISED if issues and local_changes:
                daily_revision = DailyOutputParser._parse_daily_changes(raw, request)
                return DailyReviewResult(DailyReviewDecision.REVISED, summary, issues, daily_revision=daily_revision)
            case DailyReviewDecision.REVISED if issues and isinstance(body, dict) and set(body) == {"title", *ENTRY_FIELDS}:
                revision = DailyOutputParser.parse_daily(json.dumps(body), request)
                return DailyReviewResult(DailyReviewDecision.REVISED, summary, issues, revision=revision)
            case _:
                raise DailyOutputError("审核决定与问题清单或修订正文不一致")

    @staticmethod
    def _parse_daily_issue(
        issue: object, numbering: MaterialNumbering, local_changes: bool,
    ) -> DailyReviewIssue:
        """保留问题描述，无法验证的意见来源整组置空。

        Args:
            issue: 单条模型审核意见。
            numbering: 原候选使用的编号表。
            local_changes: 局部协议按条目定位，旧协议按栏目定位。

        Returns:
            带真实回合标识的审核意见。

        Raises:
            DailyOutputError: 审核问题缺少描述、位置或合法分类。
        """
        target = "entry_id" if local_changes else "field"
        reader = JsonReader(DailyOutputError)
        fields = {"description", target, "severity", "type"}
        if isinstance(issue, dict) and "source_turn_ids" in issue:
            fields.add("source_turn_ids")
        issue = reader.read_entry(issue, "审核意见", fields)
        entry_id = reader.read_text(issue[target], target)
        if not local_changes and entry_id not in ("root", "title", *ENTRY_FIELDS):
            raise DailyOutputError("field 必须指向 root、title 或日记栏目")
        return DailyReviewIssue(
            entry_id, reader.read_enum(DailyIssueSeverity, issue["severity"], "severity"),
            reader.read_enum(DailyIssueType, issue["type"], "type"),
            reader.read_text(issue["description"], "description"),
            DailyOutputParser._parse_issue_sources(issue.get("source_turn_ids"), numbering),
        )

    @staticmethod
    def _parse_issue_sources(refs: object, numbering: MaterialNumbering) -> tuple[str, ...]:
        """将审核意见的参考来源还原为真实回合标识。

        Args:
            refs: 审核模型返回的回合编号列表。
            numbering: 生成材料使用的编号表。

        Returns:
            按出现顺序去重的回合标识。任一编号无效时返回空元组，保留意见供复核。
        """
        if not isinstance(refs, list):
            return ()
        try:
            return tuple(dict.fromkeys(numbering.turn_id(ref) for ref in refs))
        except ValueError:
            return ()

    @staticmethod
    def parse_daily_revision(content: str, request: DailyGenerationRequest) -> DailyRevision:
        """解析修改模型返回的操作列表，复用审核模型的局部修改协议。

        Args:
            content: 模型返回的修改结果。
            request: 带原始回合和编号表的请求。

        Returns:
            可用修改与逐项错误。

        Raises:
            DailyOutputError: 整体响应无法解析或缺少修改列表。
        """
        try:
            raw = LlmOutputParser.load_json_object(content)
        except json.JSONDecodeError as exc:
            raise DailyOutputError(f"日记修改结果第{exc.lineno}行第{exc.colno}列：{exc.msg}") from exc
        if set(raw) - {"changes", "revised_title"}:
            raise DailyOutputError("日记修改结果含未知字段")
        return DailyOutputParser._parse_daily_changes(raw, request)

    @staticmethod
    def _parse_daily_changes(raw: dict, request: DailyGenerationRequest) -> DailyRevision:
        """逐项解析审核或返工模型返回的局部修改。

        Args:
            raw: 含修改列表和可选新标题的模型输出。
            request: 用于核对来源和回填证据的请求。

        Returns:
            合法操作、新标题、错误清单和按原始位置保存的失败项。

        Raises:
            DailyOutputError: 修改列表不是数组或没有提供任何修改。
        """
        items = raw.get("changes")
        if not isinstance(items, list):
            raise DailyOutputError("日记修改项必须是数组")
        title = raw.get("revised_title")
        changes = []
        errors = []
        invalid_entries = []
        if title is not None and (not isinstance(title, str) or not title.strip()):
            errors.append("revised_title 必须是非空文本")
            title = None
        turns = DailyOutputParser._index_turns(request.payload)
        for index, item in enumerate(items):
            try:
                changes.append(DailyOutputParser._parse_daily_change(item, request, turns))
            except DailyOutputError as exc:
                # 保存完整操作，不能用修改数组的位置猜测原日记的目标编号。
                target = item.get("entry_id") if isinstance(item, dict) else None
                if not isinstance(target, str) or not target.strip():
                    target = None
                invalid_entries.append(DailyEntryError("changes", index, target, item, exc.errors))
                location = f"changes[{index}]" + (f" ({target})" if target else "")
                errors.append(f"{location}：{exc}")
        if not changes and title is None and not errors:
            raise DailyOutputError("日记修改结果为空")
        return DailyRevision(tuple(changes), title, tuple(errors), tuple(invalid_entries))

    @staticmethod
    def _parse_daily_change(item: object, request: DailyGenerationRequest, turns: dict) -> DailyChange:
        """解析单个修改操作并核对新增或替换条目的证据。

        Args:
            item: 修改数组中的一个原始操作。
            request: 包含材料和编号表的请求。
            turns: 按回合编号建立的原文索引。

        Returns:
            带目标编号的修改操作，删除操作不含正文。

        Raises:
            DailyOutputError: 操作结构、目标、正文或来源无效。
        """
        if not isinstance(item, dict) or set(item) - {"operation", "entry_id", "entry"}:
            raise DailyOutputError("修改项结构无效")
        target = item.get("entry_id")
        if not isinstance(target, str) or not target.strip():
            raise DailyOutputError("缺少条目编号")
        try:
            operation = DailyChangeOperation(item.get("operation"))
        except ValueError as exc:
            raise DailyOutputError("未知的修改操作") from exc
        if operation == DailyChangeOperation.ADD and target not in ENTRY_SECTIONS:
            raise DailyOutputError("新增只能指定栏目字母，已有编号请用 replace 或 delete")
        if operation == DailyChangeOperation.DELETE:
            if item.get("entry") is not None:
                raise DailyOutputError("删除操作不能携带正文")
            return DailyChange(operation, target)
        field, entry_type = DailyChange.parse_section(target)
        restored = DailyOutputParser._restore_entry(field, item.get("entry"), request, turns)
        return DailyChange(operation, target, entry_type.from_json(restored))

    @staticmethod
    def parse_daily(content: str, request: DailyGenerationRequest) -> DailyDocument:
        """把模型正文还原成日记，并核对引用的回合都在允许范围内。

        Args:
            content: 模型返回的正文。
            request: 这次生成用的请求，提供编号表与允许范围。

        Returns:
            校验通过的日记正文。

        Raises:
            DailyOutputError: 正文不是合法 JSON、引用了不存在的编号，或超出允许范围。
        """
        result = DailyOutputParser.parse_daily_with_errors(content, request)
        if result.errors or result.candidate is None:
            raise DailyOutputError(result.errors)
        return result.candidate

    @staticmethod
    def parse_daily_with_errors(content: str, request: DailyGenerationRequest) -> DailyParseResult:
        """逐条恢复日记并收集错误，保留原数组下标供模型定位。

        Args:
            content: 模型返回的日记 JSON。
            request: 生成时的原始材料和编号表。

        Returns:
            通过校验的候选及错误清单。标题或顶层协议无效时不构造候选。
        """
        try:
            raw = LlmOutputParser.load_json_object(content)
        except json.JSONDecodeError as exc:
            return DailyParseResult(None, (f"日记正文第{exc.lineno}行第{exc.colno}列：{exc.msg}",))

        errors = []
        # 先校验标题和顶层字段。即使标题有误，也能继续指出各栏目的独立问题。
        try:
            header = DailyDocument.from_output(
                {key: value for key, value in raw.items() if key not in ENTRY_FIELDS},
                memory_date=request.memory_date, source_window_ids=request.source_window_ids,
            )
        except DailyOutputError as exc:
            header = None
            errors.append(str(exc))

        turns = DailyOutputParser._index_turns(request.payload)
        sections = {}
        invalid_entries = []
        for prefix, (field, entry_type) in ENTRY_SECTIONS.items():
            entries = raw.get(field)
            if entries is None:
                continue
            if not isinstance(entries, list):
                errors.append(f"{field} 必须是数组")
                continue
            valid = []
            for index, entry in enumerate(entries):
                try:
                    item = DailyOutputParser._restore_entry(field, entry, request, turns)
                    valid.append(entry_type.from_json(item))
                except DailyOutputError as exc:
                    # 使用原始下标分配编号。多处引用出错也只保留一份待纠正条目。
                    entry_id = f"{prefix}{index + 1}"
                    invalid_entries.append(DailyEntryError(field, index, entry_id, entry, exc.errors))
                    errors.extend(f"{field}[{index}]：{message}" for message in exc.errors)
            sections[field] = tuple(valid)
        candidate = replace(header, **sections) if header is not None else None
        return DailyParseResult(candidate, tuple(errors), tuple(invalid_entries))

    @staticmethod
    def _index_turns(payload: dict) -> dict[int, dict]:
        """按编号索引本次原文和前情。

        Args:
            payload: 模型请求中的材料。

        Returns:
            从回合编号到完整回合的映射，供各条记忆共用。
        """
        inherited = payload["INHERITED_CONTEXT"] or {}
        return {
            turn["turn"]: turn
            for group in (
                payload["WINDOW_TURNS"], payload["EARLIER_DATE_TURNS"],
                inherited.get("complete_turns", []),
            )
            for turn in group
        }

    @staticmethod
    def _restore_entry(field: str, entry: object, request: DailyGenerationRequest, turns: dict) -> dict:
        """按请求编号表还原一条记忆的来源。

        Args:
            field: 条目所属的日记栏目。
            entry: 模型输出的原始条目。
            request: 包含候选、底稿和回合编号表的请求。
            turns: 按回合编号建立的原文索引。

        Returns:
            已还原真实回合标识并按栏目回填证据的条目副本。

        Raises:
            DailyOutputError: 条目结构无效、引用越界或缺少可核对的原文。
        """
        if not isinstance(entry, dict):
            raise DailyOutputError("条目必须是对象")
        item = DailyOutputParser._entry_with_turn_ids(entry, request.numbering)
        if field in ("profile_facts", "intentions", "commitments"):
            DailyOutputParser._fill_evidence_quotes(field, entry, item, turns, request.payload)
        return item

    @staticmethod
    def _fill_evidence_quotes(
        field: str, entry: dict, item: dict, turns: dict[int, dict], payload: dict,
    ) -> None:
        """从生成快照回填原话，忽略模型自行提供的证据。

        Args:
            field: 日记栏目。
            entry: 使用回合编号的模型条目。
            item: 已还原真实回合标识的输出条目。
            turns: 按编号索引的完整回合。
            payload: 本次请求使用的底稿和候选。

        Raises:
            DailyOutputError: 缺少原文且无法从旧条目确定证据。
        """
        item.pop("evidence_quotes", None)
        refs = entry["source_turn_ids"]
        owner = IntentionOwner.USER if field == "profile_facts" else entry.get("owner")
        if owner not in tuple(IntentionOwner):
            raise DailyOutputError("owner 允许值为 " + "、".join(IntentionOwner))

        # 原样沿用的底稿保留旧证据。多轮旧引语没有逐句映射，不拆分给其他条目。
        quotes = []
        missing = set(refs) - turns.keys()
        for key in ("CANDIDATE", "PREVIOUS_DAILY", "BASE_DAILY"):
            for old in (payload.get(key) or {}).get(field, []):
                if old.get("owner") != entry.get("owner") or old["text"] != entry.get("text"):
                    continue
                old_refs = set(old["source_turn_ids"])
                if old_refs == set(refs):
                    if old.get("evidence_quotes"):
                        item["evidence_quotes"] = list(old["evidence_quotes"])
                    return
                if missing and missing <= old_refs <= set(refs) and old.get("evidence_quotes"):
                    quotes.extend(old["evidence_quotes"])
                    missing.clear()
                    break
        if missing:
            raise DailyOutputError(f"{field} 缺少可核对的原文：{sorted(missing)}")

        for ref in refs:
            if ref not in turns:
                continue
            turn = turns[ref]
            if owner in ("user", "both"):
                quotes.extend(message["content"] for message in turn["user_messages"])
            if owner in ("character", "both"):
                quotes.append(turn["accepted_reply"]["content"])
        item["evidence_quotes"] = list(dict.fromkeys(quotes))

    @staticmethod
    def _entry_with_turn_ids(entry: dict, numbering: MaterialNumbering) -> dict[str, object]:
        """把一条目的来源编号换成真实标识。

        Args:
            entry: 一个条目字典。
            numbering: 本次请求的编号表。

        Returns:
            换过来源引用的条目。

        Raises:
            DailyOutputError: source_turn_ids 不是非空数组或包含越界编号。
        """
        refs = entry.get("source_turn_ids")
        if not isinstance(refs, list) or not refs:
            raise DailyOutputError("source_turn_ids 必须是非空回合编号数组")
        ids, errors = [], []
        for index, ref in enumerate(refs):
            try:
                ids.append(numbering.turn_id(ref))
            except ValueError:
                errors.append(
                    f"source_turn_ids[{index}] 的编号 {ref!r} 无效，请填写 1 至 {len(numbering.turn_ids)} 的整数"
                )
        if errors:
            raise DailyOutputError(tuple(errors))
        return {**entry, "source_turn_ids": ids}
