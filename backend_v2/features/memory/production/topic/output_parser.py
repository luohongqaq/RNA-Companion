"""将主题模型的逐条操作还原为带真实标识和证据的申请。

每次解析独立使用当批编号表。解析器检查归属、可见范围和建档条件，
由 TopicTimeline 合并完整底稿。可纠正的问题交给主题生成器反馈给模型。
"""

import json
from collections.abc import Callable
from copy import deepcopy
from datetime import date
from dataclasses import replace

from shared.errors import PermanentFailure
from shared.llm_output import LlmOutputParser

from ...domain.event.card import CardActor
from ...domain.topic.progress import TopicJobProgress
from ...domain.topic.segmentation import TopicSegmentWindow
from ...domain.json_reading import JsonReader
from ...domain.topic.document import (
    TopicCurrentState, TopicDocument, TopicEntry, TopicEntryKind, TopicIdentity, TopicPlanResolution, TopicSegment,
)
from ...domain.topic.generation import (
    TopicAction, TopicApplication, TopicGenerationRequest, TopicGenerationResult,
    TopicOperation, TopicOperationKind, TopicOutputError, TopicReviewDecision, TopicTimeline,
)
from ..output_parser import MemoryOutputParser


class TopicOutputParser(MemoryOutputParser):
    """解析主题变更申请及暂存清单，保证每张本批卡恰好处置一次。"""

    _reader = JsonReader(TopicOutputError)

    @classmethod
    def parse_topic(cls, content: str) -> dict:
        """读取主题变更申请和暂存清单，逐卡处置规则由后续解析步骤核对。"""
        return cls._read_lists(content, "applications", "pending_event_card_ids")

    @classmethod
    def parse_segments(
        cls, content: str, window: TopicSegmentWindow, fixed: list[date | None] | None,
    ) -> tuple[TopicSegment, ...]:
        """核对切点覆盖和每个封存段的事件依据。

        Args:
            content: 分段模型输出。
            window: 本次局部范围和编号来源。
            fixed: 必须沿用的切点，None 允许自然切分，[None] 固定为一个开放尾段。

        Returns:
            按日期排序的段描述。无可用自然边界时返回空元组请求后端切分。
        """
        try:
            raw = LlmOutputParser.load_json_object(content)
        except json.JSONDecodeError as exc:
            raise TopicOutputError("分段结果必须为 JSON 对象") from exc
        # 先核对顶层字段，再读取数组。单独读取数组会把缺失字段当成空列表。
        layout = cls._reader.read_entry(raw, "分段", {"segments"})
        items = cls._reader.read_entries(layout, "segments")

        # 自然切点不可用时，生成器会固定切点并重新请求段描述。
        cuts = cls._read_segment_cuts(items, window, fixed)
        if cuts is None:
            return ()

        # 按切点划定每段能引用的记录，再检查各段描述。
        segments = []
        groups = window.partition(window.entries, cuts)
        for index, (raw_segment, end, group) in enumerate(zip(items, cuts, groups, strict=True)):
            label = f"segments[{index}]"
            segment = cls._reader.read_entry(
                raw_segment, label, {"cut_end_date", "segment_title", "topic_identity", "current_state"},
            )
            current_state = cls._parse_segment_state(
                segment["current_state"], label, end, group, window,
            )
            segments.append(TopicSegment(
                end, cls._reader.read_text(segment["segment_title"], f"{label}.segment_title"),
                cls._reader.read_text(segment["topic_identity"], f"{label}.topic_identity"), current_state,
            ))
        return tuple(segments)

    @classmethod
    def _read_segment_cuts(
        cls, items: list, window: TopicSegmentWindow, fixed: list[date | None] | None,
    ) -> list[date | None] | None:
        """读取各段截止日，核对窗口覆盖范围和固定切点。

        Args:
            items: 模型按时间顺序提交的分段。
            window: 本次允许重新切分的局部时间线。
            fixed: 后端指定的截止日序列，首次尝试自然切分时为空。

        Returns:
            按提交顺序排列的截止日。None 表示自然切分失败，[None] 表示一个开放尾段。

        Raises:
            TopicOutputError: 缺少截止日字段，或固定切分的日期、段数、顺序有误。
        """
        # 缺少切点字段需要模型纠错。自然切点日期或布局无效时交给后端切分。
        cuts = []
        for index, item in enumerate(items):
            if not isinstance(item, dict) or "cut_end_date" not in item:
                raise TopicOutputError(f"segments[{index}] 缺少 cut_end_date")
            try:
                cuts.append(cls._reader.read_optional_date(item["cut_end_date"], f"segments[{index}].cut_end_date"))
            except TopicOutputError:
                if fixed is None:
                    return None
                raise
        if not window.accepts(cuts) or (fixed is not None and cuts != fixed):
            if fixed is None:
                return None
            raise TopicOutputError("必须保留 FIXED_SEGMENTS 的段数、顺序和截止日")
        return cuts

    @classmethod
    def _parse_segment_state(
        cls, raw: object, label: str, end: date | None,
        group: tuple[TopicEntry, ...], window: TopicSegmentWindow,
    ) -> TopicCurrentState | None:
        """解析封存段的现状，开放尾段和纯计划段必须留空。

        Args:
            raw: 模型提交的现状对象。
            label: 纠错反馈中定位分段的字段路径。
            end: 分段截止日，开放尾段为 None。
            group: 按切点划入本段的正文条目。
            window: 提供模型编号的完整局部窗口。

        Returns:
            已还原来源的现状，开放尾段和纯计划段返回 None。

        Raises:
            TopicOutputError: 现状不符合分段类型或证据要求。
        """
        event_ids = {entry.entry_id for entry in group if entry.kind is TopicEntryKind.EVENT}
        if end is None or not event_ids:
            if raw is not None:
                raise TopicOutputError(f"{label} 开放尾段和纯计划段的现状必须为空")
            return None

        path = f"{label}.current_state"
        value = cls._reader.read_entry(raw, path, {"text", "source_entry_ids"})
        ids = cls._read_segment_sources(value["source_entry_ids"], label, window, group, event_ids)
        return TopicCurrentState(cls._reader.read_text(value["text"], f"{path}.text"), ids)

    @staticmethod
    def _read_segment_sources(
        sources: object, label: str, window: TopicSegmentWindow,
        group: tuple[TopicEntry, ...], event_ids: set[str],
    ) -> tuple[str, ...]:
        """将窗口编号还原为永久标识，确保每个引用都是本段内不重复的事件。

        Args:
            sources: 模型引用的窗口条目编号。
            label: 纠错反馈中定位分段的字段路径。
            window: 编号从 1 开始的局部窗口。
            group: 当前分段的条目。
            event_ids: 本段允许引用的事件标识，排除计划。

        Returns:
            通过校验的永久条目标识。

        Raises:
            TopicOutputError: 编号缺失、越界、重复或引用了本段以外的事件或计划。
        """
        # 编号在整个局部窗口内从 1 开始，不能按分段重新编号。
        if not isinstance(sources, list) or not sources or any(
            type(n) is not int or not 1 <= n <= len(window.entries) for n in sources
        ):
            raise TopicOutputError(f"{label} 需要本段事件编号")
        ids = tuple(window.entries[n - 1].entry_id for n in sources)
        unique_ids = set(ids)
        if unique_ids <= event_ids and len(unique_ids) == len(ids):
            return ids

        # 仅在校验失败时按原始编号汇总问题，让模型一次纠正多处引用。
        group_ids = {entry.entry_id for entry in group}
        seen_nums: set[int] = set()
        dup_nums: list[int] = []
        plan_nums: list[int] = []
        out_nums: list[int] = []
        for n in sources:
            if n in seen_nums:
                if n not in dup_nums:
                    dup_nums.append(n)
                continue
            seen_nums.add(n)
            entry = window.entries[n - 1]
            if entry.entry_id not in group_ids:
                out_nums.append(n)
            elif entry.kind is not TopicEntryKind.EVENT:
                plan_nums.append(n)
        reasons = []
        if out_nums:
            reasons.append(f"不在本段范围：{out_nums}")
        if plan_nums:
            reasons.append(f"属于 plan 非事件：{plan_nums}")
        if dup_nums:
            reasons.append(f"重复引用：{dup_nums}")
        raise TopicOutputError(f"{label} 只能引用本段不重复的事件（{'；'.join(reasons)}）")

    @classmethod
    def parse_review(cls, content: str, request: TopicGenerationRequest, progress: TopicJobProgress) -> TopicJobProgress:
        """校验整批审核决定，对局部修正重新执行生成协议校验。

        Args:
            content: 审核模型输出。
            request: 含变更前后对照的审核请求。
            progress: 保存原始申请的任务进度。

        Returns:
            返工进度或经审核的候选及暂存增量。
        """
        try:
            raw = LlmOutputParser.load_json_object(content)
        except json.JSONDecodeError as exc:
            raise TopicOutputError("审核结果必须为 JSON 对象") from exc
        cls._reader.read_entry(raw, "审核", {"decision", "reason", "changes"})
        reason = cls._reader.read_text(raw["reason"], "reason")
        decision = cls._reader.read_enum(TopicReviewDecision, raw["decision"], "decision")
        changes = raw["changes"]
        if not isinstance(changes, list) or bool(changes) != (decision is TopicReviewDecision.CORRECT):
            raise TopicOutputError("只有 correct 必须提供非空 changes，其他决定填写 []")
        if decision is TopicReviewDecision.REGENERATE:
            if progress.regeneration_count:
                raise PermanentFailure("主题返工后仍未通过审核", error_type="TopicReviewRejected")
            return replace(progress, review_feedback=reason, regeneration_count=1)
        # 每次纠错都从原稿开始，避免上次无效修改泄漏进本次候选。
        candidate = deepcopy(request.payload["CANDIDATE"])
        touched = set()
        for index, change in enumerate(changes):
            cls._apply_change(candidate["applications"], change, index, touched)
        # 从原底稿重做整批合并，不在已经合并的正文上再执行一次新增。
        # 因而新增改为补证时，原来的新增项自然消失，现状引用也跟着指向旧条目。
        result = cls.parse_topic_output(json.dumps(candidate, ensure_ascii=False), request)
        for original, reviewed in zip(progress.applications, result.applications, strict=True):
            for old, new in zip(original.operations, reviewed.operations, strict=True):
                if old.card_ids != new.card_ids:
                    raise TopicOutputError("局部修正不能改变采用的卡片或其顺序")
                if old.target_entry_id is not None and old.target_entry_id != new.target_entry_id:
                    raise TopicOutputError("局部修正不能更换已有操作目标")
                # 只有原先的新增可以转向同日旧记录。原操作已指定目标时，审核不能换目标。
                if old.target_entry_id is None and new.target_entry_id:
                    target = next(e for e in reviewed.document.entries if e.entry_id == new.target_entry_id)
                    if target.acquire_time != old.entry.acquire_time:
                        raise TopicOutputError("重复新增只能合入同日旧条目")
        # 未被点名的申请继续使用原对象，不因审核扩大可见范围而改变证据。
        changed_ids = {number for number, _ in touched}
        approved = tuple(
            reviewed if index in changed_ids else original
            for index, (original, reviewed) in enumerate(zip(progress.applications, result.applications, strict=True), 1)
        )
        return replace(progress, applications=approved, review_summary=reason,
                       review_feedback="", assessed_delta_ids=result.assessed_delta_ids)

    @classmethod
    def _apply_change(cls, applications: list, change: object, index: int, touched: set) -> None:
        """在候选副本上替换指定操作或整题字段。

        Args:
            applications: 本次审核的申请副本。
            change: 一项局部修改。
            index: 修改所在位置。
            touched: 已修改的目标，防止重复覆盖。
        """
        label = f"changes[{index}]"
        if not isinstance(change, dict):
            raise TopicOutputError(f"{label} 必须是对象")
        cls._reader.reject_unknown_fields(
            change, {"application_id", "operation_id", "operation", "topic_identity", "current_state"}, label,
        )
        number = change.get("application_id")
        if type(number) is not int or not 1 <= number <= len(applications):
            raise TopicOutputError(f"{label}.application_id 超出本批范围")
        app = applications[number - 1]
        if len(change) == 1:
            raise TopicOutputError(f"{label} 缺少修改内容")
        if "operation" in change or "operation_id" in change:
            position = change.get("operation_id")
            if type(position) is not int or not 1 <= position <= len(app["operations"]) or "operation" not in change:
                raise TopicOutputError(f"{label} 必须同时提供有效 operation_id 和 operation")
            if (number, position) in touched:
                raise TopicOutputError(f"{label} 重复修改同一操作")
            touched.add((number, position))
            app["operations"][position - 1] = change["operation"]
        for field in ("topic_identity", "current_state"):
            if field in change:
                if (number, field) in touched:
                    raise TopicOutputError(f"{label} 重复修改 {field}")
                touched.add((number, field))
                app[field] = change[field]

    @classmethod
    def parse_topic_output(cls, content: str, request: TopicGenerationRequest) -> TopicGenerationResult:
        """解析一批模型操作，核对事件卡和主题是否重复处置。

        Args:
            content: 模型返回的 JSON 文本。
            request: 本次生成的取材、编号和正式主题基线。

        Returns:
            完整候选申请、继续暂存的事件卡及对应增量。

        Raises:
            TopicOutputError: 申请、引用或处置范围不符合协议。
        """
        raw = cls.parse_topic(content)
        applications = []
        used_cards = set()
        used_topics: dict[str, int] = {}
        for index, item in enumerate(raw["applications"]):
            label = f"applications[{index}]"
            try:
                application = cls._parse_application(item, label, request)
            except ValueError as error:
                raise TopicOutputError(f"{label}：{error}") from error
            if used_cards.intersection(application.card_ids):
                raise TopicOutputError(f"{label}：同一张事件卡不能用于多份申请。")
            if application.document.topic_id in used_topics:
                first_index = used_topics[application.document.topic_id]
                topic_label = (
                    f"主题 {request.references.numbering.topic_number(application.target_topic_id)}"
                    if application.target_topic_id is not None else f"主题「{application.document.name}」"
                )
                raise TopicOutputError(
                    f"{label}：{topic_label}已在 applications[{first_index}] 提交，同一主题只能提交一份申请。"
                )
            applications.append(application)
            used_cards.update(application.card_ids)
            used_topics[application.document.topic_id] = index

        # 历史参考卡可以被采用，但不能代替本批卡完成结算。
        pending = cls._read_ids(
            raw["pending_event_card_ids"], "pending_event_card_ids", request.references.numbering.card_id,
            allow_empty=True,
        )
        for card_id in pending:
            if card_id not in request.card_ids or card_id in used_cards:
                raise TopicOutputError("pending_event_card_ids 只能包含尚未采用的本批事件卡。")
            if card_id in request.linked_topics:
                raise TopicOutputError("已绑定主题的事件卡不能暂存，必须更新原主题。")
        if set(request.card_ids) - used_cards - set(pending):
            raise TopicOutputError("本批事件卡有遗漏，请归入申请或 pending_event_card_ids。")
        assessed = tuple(delta for card in pending for delta in request.delta_ids_by_card.get(card, ()))
        return TopicGenerationResult(tuple(applications), pending, assessed)

    @staticmethod
    def _read_ids(
        numbers: object, label: str, resolve: Callable[[object], str], *, allow_empty: bool = False,
    ) -> tuple[str, ...]:
        """还原一组不重复的临时编号。

        Args:
            numbers: 模型提交的编号数组。
            label: 反馈中标记错误的字段路径。
            resolve: 对应编号表的还原方法。
            allow_empty: 是否允许空数组。

        Returns:
            按提交顺序排列的真实标识。
        """
        if not isinstance(numbers, list) or (not numbers and not allow_empty):
            raise TopicOutputError(f"{label} 必须是编号数组，当前内容无效。")
        try:
            ids = tuple(resolve(number) for number in numbers)
        except ValueError as error:
            raise TopicOutputError(f"{label}：{error}") from error
        if len(ids) != len(set(ids)):
            raise TopicOutputError(f"{label} 不能重复引用同一编号。")
        return ids

    @classmethod
    def _parse_application(cls, raw: object, label: str, request: TopicGenerationRequest) -> TopicApplication:
        """从操作汇总采用的卡片，检查归属并构建完整候选。

        Args:
            raw: 单份新建或更新申请。
            label: 申请在数组中的路径。
            request: 本批模型请求。

        Returns:
            带候选正文和真实操作来源的主题申请。
        """
        data = cls._reader.read_entry(raw, label, {
            "action", "target_topic_id", "topic", "topic_identity", "current_state",
            "operations", "discussion_source_refs", "reason",
        })
        action = cls._reader.read_enum(TopicAction, data["action"], f"{label}.action")
        name = cls._reader.read_text(data["topic"], f"{label}.topic")
        references = request.references
        target = None
        base = None
        if action is TopicAction.UPDATE:
            target = references.numbering.topic_id(data["target_topic_id"])
            base = request.related_topics[target].document
            if name != base.name:
                raise TopicOutputError(f"{label}.topic 必须沿用原主题名称。")
        elif data["target_topic_id"] is not None:
            raise TopicOutputError(f"{label}.target_topic_id 新建时必须为 null。")

        # 只允许修改已展示的旧条目。合并时仍使用完整底稿。
        visible = {entry.entry_id: entry for entry in references.entries_by_topic.get(target, ())}
        operations = cls._parse_operations(data["operations"], label, visible, request)
        card_ids = tuple(dict.fromkeys(card for operation in operations for card in operation.card_ids))
        if not any(card in request.card_ids for card in card_ids):
            raise TopicOutputError(f"{label} 必须采用至少一张本批事件卡。")
        for card_id in card_ids:
            if card_id in request.linked_topics and request.linked_topics[card_id] != target:
                raise TopicOutputError(f"{label} 已绑定卡只能更新原主题。")

        # 建档门槛按实际采用卡片的讨论日期去重，不依赖模型声明的天数。
        allowed = set().union(*(references.card_turn_ids[card] for card in card_ids))
        discussion = cls._read_ids(
            data["discussion_source_refs"], f"{label}.discussion_source_refs",
            references.numbering.turn_id, allow_empty=True,
        )
        if not allowed.issuperset(discussion):
            raise TopicOutputError(f"{label}.discussion_source_refs 超出采用卡片的范围。")
        if not base and len({references.turn_dates[turn] for turn in discussion}) < request.min_distinct_days:
            raise TopicOutputError(f"{label} 新建主题至少需要 {request.min_distinct_days} 个不同获知日。")

        topic_id = target or TopicDocument.build_topic_id(request.character_id, card_ids, name)
        timeline = TopicTimeline.merge(topic_id, base.entries if base else (), operations, references.turn_quotes)
        identity = base.identity if base and data["topic_identity"] is None else cls._parse_identity(
            data["topic_identity"], label, allowed, base, request,
        )
        state = base.current_state if base and data["current_state"] is None else cls._parse_state(
            data["current_state"], label, visible, timeline, request,
        )
        document = TopicDocument(
            topic_id=topic_id, character_id=request.character_id, name=name, identity=identity,
            current_state=state, entries=timeline.entries, segments=base.segments if base else (),
        )
        return TopicApplication(
            action=action, target_topic_id=target, card_ids=card_ids, operations=timeline.operations,
            discussion_turn_ids=discussion, reason=cls._reader.read_text(data["reason"], f"{label}.reason"),
            document=document, is_evidence_only=base is not None and document.content_hash() == base.content_hash(),
        )

    @classmethod
    def _parse_operations(
        cls, raw: object, label: str, visible: dict[str, TopicEntry], request: TopicGenerationRequest,
    ) -> tuple[TopicOperation, ...]:
        """逐项解析操作，拒绝重复修改同一旧条目。

        Args:
            raw: 模型提交的操作列表。
            label: 所属申请路径。
            visible: 当前目标主题中允许操作的条目。
            request: 提供事件卡、回合和旧条目的编号。

        Returns:
            按提交顺序排列的操作，每项最多携带一条正文。
        """
        if not isinstance(raw, list) or not raw:
            raise TopicOutputError(f"{label}.operations 必须为非空数组。")
        operations = []
        targets = set()
        references = request.references
        for index, item in enumerate(raw):
            path = f"{label}.operations[{index}]"
            data = cls._reader.read_entry(item, path, {
                "kind", "event_card_ids", "source_refs", "target_entry_id", "entry",
            })
            kind = cls._reader.read_enum(TopicOperationKind, data["kind"], f"{path}.kind")
            target = None
            if kind is TopicOperationKind.ADD:
                if data["target_entry_id"] is not None:
                    raise TopicOutputError(f"{path}.target_entry_id 新增时必须为 null。")
            else:
                target = references.numbering.entry_id(data["target_entry_id"])
                if target not in visible or target in targets:
                    raise TopicOutputError(f"{path}.target_entry_id 未展示或重复，请合并同一目标的操作。")
                targets.add(target)

            cards = cls._read_ids(data["event_card_ids"], f"{path}.event_card_ids", references.numbering.card_id)
            turns = cls._read_ids(data["source_refs"], f"{path}.source_refs", references.numbering.turn_id)
            old = visible.get(target)
            allowed = set().union(*(references.card_turn_ids[card] for card in cards))
            if old and kind is TopicOperationKind.UPDATE:
                allowed.update(old.source_turn_ids)
            if not allowed.issuperset(turns) or any(references.card_turn_ids[c].isdisjoint(turns) for c in cards):
                raise TopicOutputError(f"{path}.source_refs 必须覆盖每张采用卡，且不能引用无关回合。")

            entry = None
            if kind is TopicOperationKind.MERGE_EVIDENCE:
                if data["entry"] is not None:
                    raise TopicOutputError(f"{path}.entry 仅补证时必须为 null。")
            else:
                entry = cls._parse_entry(data["entry"], path, old, turns, request)
            operations.append(TopicOperation(kind, cards, turns, target, entry))
        return tuple(operations)

    @classmethod
    def _parse_entry(
        cls, raw: object, path: str, old: TopicEntry | None, turns: tuple[str, ...], request: TopicGenerationRequest,
    ) -> TopicEntry:
        """从来源确定新增获知日，更新时继承原日期及未提交的结构字段。

        Args:
            raw: 操作内的一条完整陈述及其属性。
            path: 操作路径。
            old: 更新目标，新增时为空。
            turns: 经校验的真实证据回合。
            request: 提供回合获知日与原话。

        Returns:
            由后端补齐日期及证据的事件或计划。
        """
        label = f"{path}.entry"
        if not isinstance(raw, dict):
            raise TopicOutputError(f"{label} 必须提供正文对象。")
        cls._reader.reject_unknown_fields(
            raw, {"statement", "actor", "kind", "occurrence_time", "target_time", "resolution"}, label,
        )
        # 陈述和证据一起替换，避免更正事实后仍引用已被推翻的旧说法。
        fields = {
            "statement": cls._reader.read_text(raw.get("statement"), f"{label}.statement"),
            "source_turn_ids": turns,
            "evidence_quotes": cls._quotes(turns, request),
        }
        # 只解析实际提交的属性。省略日期沿用旧值，显式 null 才清空日期。
        for field in ("occurrence_time", "target_time"):
            if field in raw:
                fields[field] = cls._reader.read_optional_date(raw[field], f"{label}.{field}")
        if "resolution" in raw:
            resolution = raw["resolution"]
            if resolution is not None:
                resolution = cls._reader.read_enum(TopicPlanResolution, resolution, f"{label}.resolution")
            fields["resolution"] = resolution
        if old is None or "actor" in raw:
            fields["actor"] = cls._reader.read_enum(CardActor, raw.get("actor"), f"{label}.actor")
        if old is None or "kind" in raw:
            kind = cls._reader.read_enum(TopicEntryKind, raw.get("kind"), f"{label}.kind")
            if old is not None and kind != old.kind:
                raise TopicOutputError(f"{label}.kind 不能改变原条目类型。")
            fields["kind"] = kind

        try:
            if old is not None:
                return replace(old, **fields)

            # 仅新增需要推导获知日。跨日更正仍留在旧条目所在的日期。
            dates = {request.references.turn_dates[turn] for turn in turns}
            if len(dates) != 1:
                raise TopicOutputError(f"{path}.source_refs 跨越多个获知日，请按日拆分新增操作。")
            return TopicEntry(acquire_time=dates.pop(), **fields)
        except ValueError as error:
            raise TopicOutputError(f"{label}：{error}") from error

    @staticmethod
    def _quotes(turns: tuple[str, ...], request: TopicGenerationRequest) -> tuple[str, ...]:
        """按回合顺序回填原话。

        Args:
            turns: 操作或主题描述引用的来源。
            request: 本批证据映射所在的请求。

        Returns:
            去重后的证据原话。
        """
        return tuple(dict.fromkeys(quote for turn in turns for quote in request.references.turn_quotes[turn]))

    @classmethod
    def _parse_identity(
        cls, raw: object, label: str, allowed: set[str], base: TopicDocument | None, request: TopicGenerationRequest,
    ) -> TopicIdentity:
        """还原主题描述的依据。

        Args:
            raw: 主题描述对象。
            label: 所属申请路径。
            allowed: 本申请采用卡片的来源。
            base: 允许沿用原描述证据的底稿。
            request: 本批编号和原话。

        Returns:
            带真实证据的主题身份边界。
        """
        path = f"{label}.topic_identity"
        data = cls._reader.read_entry(raw, path, {"description", "source_refs"})
        turns = cls._read_ids(data["source_refs"], f"{path}.source_refs", request.references.numbering.turn_id)
        if not set(turns) <= allowed.union(base.identity.source_turn_ids if base else ()):
            raise TopicOutputError(f"{path}.source_refs 超出允许范围。")
        return TopicIdentity(cls._reader.read_text(data["description"], path), turns, cls._quotes(turns, request))

    @classmethod
    def _parse_state(
        cls, raw: object, label: str, visible: dict[str, TopicEntry],
        timeline: TopicTimeline, request: TopicGenerationRequest,
    ) -> TopicCurrentState:
        """将现状中的旧条目编号或操作序号还原为永久条目标识。

        Args:
            raw: 本次提交的现状对象。
            label: 所属申请路径。
            visible: 允许引用的旧条目。
            timeline: 合并结果，按操作顺序保留对应条目标识。
            request: 含本次旧条目编号表的请求。

        Returns:
            引用排序后仍可定位的主题现状。
        """
        path = f"{label}.current_state"
        data = cls._reader.read_entry(raw, path, {"text", "source_entries"})
        sources = cls._reader.read_entries(data, "source_entries")
        ids = []
        for index, source in enumerate(sources):
            field = f"{path}.source_entries[{index}]"
            if isinstance(source, dict) and set(source) == {"entry_id"}:
                entry_id = request.references.numbering.entry_id(source["entry_id"])
                if entry_id not in visible:
                    raise TopicOutputError(f"{field} 未在当前主题中展示。")
            else:
                number = cls._reader.read_entry(source, field, {"operation_id"})["operation_id"]
                if type(number) is not int or not 1 <= number <= len(timeline.operations):
                    raise TopicOutputError(f"{field}.operation_id 必须是从 1 开始的本申请操作序号。")
                operation = timeline.operations[number - 1]
                entry_id = operation.entry.entry_id if operation.entry else operation.target_entry_id
            ids.append(entry_id)
        return TopicCurrentState(cls._reader.read_text(data["text"], path), tuple(dict.fromkeys(ids)))
