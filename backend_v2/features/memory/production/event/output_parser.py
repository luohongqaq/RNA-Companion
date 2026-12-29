"""解析事件卡变更，按本次请求的编号还原来源与原话。

解析时读取旧条目以补齐省略的字段，只返回本次变更。
审核输出通过校验后，生成器调用 EventExtraction.apply_to_base_cards 更新候选卡。
"""

from typing import Any

from shared.llm_output import LlmOutputError

from ...domain.event.card import CardActor, CardEntry, CardEvent, CardPlan, Entry, EventCard
from ...domain.event.extraction import (
    EventCardChange, EventExtraction, EventOutputError, EventSelectionDecision, EventSelectionNote,
)
from ...domain.event.generation import EventGenerationRequest
from ...domain.json_reading import JsonReader
from ..output_parser import MemoryOutputParser


_JSON = JsonReader(EventOutputError)
_ENTRY_FIELDS = {"entry_ref", "corrects_entry_ref", "actor", "statement", "acquire_time", "source_turn_ids"}


class EventOutputParser(MemoryOutputParser):
    """读取模型给出的取舍说明及事件、计划变更。"""

    @classmethod
    def parse_event(cls, content: str, request: EventGenerationRequest) -> EventExtraction:
        """解析整批输出，按模型原始位置汇总错误。

        Args:
            content: 模型返回的 JSON。
            request: 生成时的编号、原文与同日卡快照。

        Returns:
            尚未合并的卡片变更和取舍说明。

        Raises:
            EventOutputError: 输出结构、引用或条目内容无效。
        """
        try:
            raw = cls._read_lists(content, "selection_notes", "event_cards")
        except LlmOutputError as error:
            raise EventOutputError(error.errors) from error

        # 仅当日回合可作证据。每次调用独立建表，避免并发任务共享编号。
        turns = {turn["turn"]: turn for turn in request.payload["WINDOW_TURNS"]}
        same_day = {item.card_id: item.card.fill_entry_ids() for item in request.same_day_cards}
        notes, changes, errors = [], [], []
        for index, note in enumerate(raw["selection_notes"]):
            try:
                notes.append(cls._parse_selection_note(note, request))
            except (EventOutputError, ValueError) as error:
                errors.append(f"selection_notes[{index}]：{error}")

        # 同一张旧卡只能提交一次，避免两份变更各自覆盖同一底稿。
        seen = set()
        for index, card in enumerate(raw["event_cards"]):
            try:
                change = cls._parse_card_change(card, request, turns, same_day)
                if change.base is not None:
                    if change.base.card_id in seen:
                        raise EventOutputError("同一批次内不能重复输出同一张事件卡")
                    seen.add(change.base.card_id)
                changes.append(change)
            except EventOutputError as error:
                errors.extend(f"event_cards[{index}]：{message}" for message in error.errors)
            except ValueError as error:
                errors.append(f"event_cards[{index}]：{error}")
        if errors:
            raise EventOutputError(errors)
        return EventExtraction(tuple(changes), tuple(notes))

    @classmethod
    def _parse_selection_note(cls, raw: object, request: EventGenerationRequest) -> EventSelectionNote:
        """还原取舍说明引用的当日回合。

        Args:
            raw: 单条说明。
            request: 含回合编号表的请求。

        Returns:
            带真实回合标识的取舍说明。

        Raises:
            EventOutputError: 说明字段、取舍决定或来源数组不符合要求。
            ValueError: 回合编号无效或超出本次请求的范围。
        """
        note = _JSON.read_entry(raw, "selection_notes", {"item", "decision", "reason", "source_turn_ids"})
        return EventSelectionNote(
            item=_JSON.read_text(note["item"], "item"),
            decision=_JSON.read_enum(EventSelectionDecision, note["decision"], "decision"),
            reason=_JSON.read_text(note["reason"], "reason"),
            source_turn_ids=cls._restore_turn_ids(note["source_turn_ids"], request),
        )

    @classmethod
    def _parse_card_change(
        cls, raw: object, request: EventGenerationRequest, turns: dict[int, dict], same_day: dict[str, EventCard],
    ) -> EventCardChange:
        """定位同日底稿，分别读取事件和计划。

        Args:
            raw: 一张卡的输出。
            request: 本次生成请求。
            turns: 按模型编号排列的当日原文。
            same_day: 可续写的正式卡。

        Returns:
            只包含本次新增或更新条目的修改提议。

        Raises:
            EventOutputError: 卡片字段无效、续写目标不匹配或条目解析失败。
            ValueError: 卡片编号无效或超出本次请求的范围。
        """
        if not isinstance(raw, dict):
            raise EventOutputError("事件卡必须是对象")
        _JSON.reject_unknown_fields(
            raw, {"card_ref", "acquire_date", "name", "events", "plans", "forgetfulness"}, "事件卡",
        )
        if _JSON.read_optional_date(raw.get("acquire_date"), "acquire_date") != request.acquire_date:
            raise EventOutputError(f"acquire_date 必须等于本次获知日 {request.acquire_date}")

        # 续写允许只提交条目，未指定的卡名与淡忘属性沿用底稿。
        base = None
        if raw.get("card_ref") is not None:
            base = same_day.get(request.numbering.card_id(raw["card_ref"]))
            if base is None:
                raise EventOutputError("续写的事件卡不在本次同日候选中")
        name = _JSON.read_text(raw.get("name", base.name if base else None), "name")
        if base and name != base.name:
            raise EventOutputError("续写必须沿用原卡名称")
        forgetfulness = raw.get("forgetfulness", base.forgetfulness if base else 1)
        if type(forgetfulness) is not int or forgetfulness not in (0, 1):
            raise EventOutputError("forgetfulness 必须是整数 0 或 1")

        events, plans = raw.get("events", []), raw.get("plans", [])
        if not isinstance(events, list) or not isinstance(plans, list):
            raise EventOutputError("events 和 plans 必须是数组")
        # 续写可以只调整淡忘属性，无需模型重复提交已有条目。
        if not events and not plans and (base is None or "forgetfulness" not in raw):
            raise EventOutputError("新卡须提供事件或计划，续写至少要提交条目或淡忘属性")
        originals = {entry.entry_id: entry for entry in base.collect_entries()} if base else {}
        return EventCardChange(
            base=base, name=name, forgetfulness=forgetfulness,
            event_changes=cls._parse_entries(events, CardEvent, originals, request, turns),
            plan_changes=cls._parse_entries(plans, CardPlan, originals, request, turns),
        )

    @classmethod
    def _parse_entries(
        cls, items: list, entry_type: type[Entry], originals: dict[str, CardEntry],
        request: EventGenerationRequest, turns: dict[int, dict],
    ) -> tuple[Entry, ...]:
        """按原栏目定位条目，给纠错反馈加上模型可识别的位置。

        Args:
            items: 本次提交的栏目数组。
            entry_type: 事件或计划类型。
            originals: 原卡全部条目，更正可以跨栏目但不能跨卡。
            request: 本次请求。
            turns: 当日原文。

        Returns:
            已还原标识和本次证据的同类型条目。

        Raises:
            EventOutputError: 栏目内有无效条目，错误信息按原数组下标汇总。
        """
        field = "events" if entry_type is CardEvent else "plans"
        entries, errors = [], []
        seen = set()
        for index, item in enumerate(items):
            try:
                if not isinstance(item, dict):
                    raise EventOutputError("条目必须是对象")
                old = None
                if item.get("entry_ref") is not None:
                    entry_id = request.numbering.entry_id(item["entry_ref"])
                    old = originals.get(entry_id)
                    if not isinstance(old, entry_type):
                        raise EventOutputError("entry_ref 不属于本卡当前栏目")
                    if entry_id in seen:
                        raise EventOutputError("不能重复修改同一 entry_ref")
                    seen.add(entry_id)

                fields = cls._parse_entry_fields(item, old, originals, request, turns)
                if entry_type is CardEvent:
                    entries.append(cls._parse_event_change(item, old, fields))
                else:
                    entries.append(cls._parse_plan_change(item, old, fields))
            except (EventOutputError, ValueError) as error:
                errors.append(f"{field}[{index}]：{error}")
        if errors:
            raise EventOutputError(errors)
        return tuple(entries)

    @classmethod
    def _parse_entry_fields(
        cls, item: dict, old: CardEntry | None, originals: dict[str, CardEntry],
        request: EventGenerationRequest, turns: dict[int, dict],
    ) -> dict[str, Any]:
        """还原两类条目共有的字段，补证时继承未提交的正文。

        Args:
            item: 模型提交的条目。
            old: 被修改的原条目，新增时为空。
            originals: 用于验证更正目标的原卡条目。
            request: 本批编号和获知日。
            turns: 可回填证据的当日原文。

        Returns:
            事件和计划共用的构造参数。

        Raises:
            EventOutputError: 公共字段、更正关系或引用的证据不符合要求。
            ValueError: 更正目标或来源回合的编号无效。
        """
        day = _JSON.read_optional_date(item.get("acquire_time"), "acquire_time")
        if day is not None and day != request.acquire_date:
            raise EventOutputError(f"acquire_time 必须等于本次获知日 {request.acquire_date}")
        actor = old.actor if old and item.get("actor") is None else _JSON.read_enum(
            CardActor, item.get("actor"), "actor",
        )
        statement = old.statement if old and item.get("statement") is None else _JSON.read_text(
            item.get("statement"), "statement",
        )

        # 更正以新条目保留历史，普通续写不能改变已有更正关系。
        corrects_id = old.corrects_entry_id if old else None
        if item.get("corrects_entry_ref") is not None:
            target = request.numbering.entry_id(item["corrects_entry_ref"])
            if target not in originals:
                raise EventOutputError("更正目标不属于本卡已有条目")
            if old and target != corrects_id:
                raise EventOutputError("新增更正关系请使用新条目")
            corrects_id = target
        refs = item.get("source_turn_ids")
        return {
            "actor": actor, "statement": statement, "acquire_time": request.acquire_date,
            "entry_id": old.entry_id if old else None, "corrects_entry_id": corrects_id,
            "source_turn_ids": cls._restore_turn_ids(refs, request),
            "evidence_quotes": cls._fill_evidence_quotes(turns, refs, actor),
        }

    @staticmethod
    def _parse_event_change(item: dict, old: CardEvent | None, fields: dict) -> CardEvent:
        """解析事件变更，区分省略发生日和主动清空发生日。

        Args:
            item: 模型提交的事件。省略 occurrence_time 时沿用原值，显式传入 null 表示日期未知。
            old: 同一张卡上被修改的事件，新增时为 None。
            fields: 已解析的主体、陈述、来源和证据等公共字段。

        Returns:
            补齐发生日的事件条目，尚未与历史证据合并。

        Raises:
            EventOutputError: 事件包含未定义的字段或发生日格式无效。
        """
        _JSON.reject_unknown_fields(item, _ENTRY_FIELDS | {"occurrence_time"}, "事件")
        occurrence = old.occurrence_time if old else None
        if "occurrence_time" in item:
            occurrence = _JSON.read_optional_date(item["occurrence_time"], "occurrence_time")
        return CardEvent(**fields, occurrence_time=occurrence)

    @staticmethod
    def _parse_plan_change(item: dict, old: CardPlan | None, fields: dict) -> CardPlan:
        """解析计划变更，区分省略目标日和主动清空目标日。

        Args:
            item: 模型提交的计划。省略 target_time 时沿用原值，显式传入 null 表示日期未知。
            old: 同一张卡上被修改的计划，新增时为 None。
            fields: 已解析的主体、陈述、来源和证据等公共字段。

        Returns:
            补齐目标日的计划条目，尚未与历史证据合并。

        Raises:
            EventOutputError: 计划包含未定义的字段或目标日格式无效。
        """
        _JSON.reject_unknown_fields(item, _ENTRY_FIELDS | {"target_time"}, "计划")
        target = old.target_time if old else None
        if "target_time" in item:
            target = _JSON.read_optional_date(item["target_time"], "target_time")
        return CardPlan(**fields, target_time=target)

    @staticmethod
    def _restore_turn_ids(refs: object, request: EventGenerationRequest) -> tuple[str, ...]:
        """用本次请求的编号表将模型引用还原为真实回合标识。

        Args:
            refs: 模型返回的 source_turn_ids，编号从 1 开始。
            request: 提供本次可引用的当日回合编号表。

        Returns:
            按首次引用顺序去重的真实回合标识。

        Raises:
            EventOutputError: 来源字段不是数组或数组为空。
            ValueError: 编号不是整数或超出编号表范围。
        """
        if not isinstance(refs, list) or not refs:
            raise EventOutputError("source_turn_ids 必须是非空整数数组")
        return tuple(dict.fromkeys(request.numbering.turn_id(ref) for ref in refs))

    @staticmethod
    def _fill_evidence_quotes(turns: dict[int, dict], refs: list[int], actor: CardActor) -> tuple[str, ...]:
        """按行为主体取出所引回合中的证据原话。

        Args:
            turns: 本批当日原文。
            refs: 已核验的模型回合编号。
            actor: 条目描述的行为主体。

        Returns:
            按引用顺序去重的非空原话。

        Raises:
            EventOutputError: 引用的回合中找不到对应主体的非空原话。
        """
        quotes = []
        for number in dict.fromkeys(refs):
            turn = turns[number]
            if actor is CardActor.CHARACTER:
                messages = (turn["accepted_reply"],)
            elif actor is CardActor.USER:
                messages = turn["user_messages"]
            else:
                messages = (*turn["user_messages"], turn["accepted_reply"])
            for message in messages:
                text = message.get("content")
                if isinstance(text, str) and text.strip():
                    quotes.append(text.strip())
        if not quotes:
            raise EventOutputError("引用的回合中没有可用于回填证据的非空原话")
        return tuple(dict.fromkeys(quotes))
