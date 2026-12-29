"""组装事件提取阶段的模型输入。

按获知日读取尚未覆盖的同日窗口和同日已发布事件卡，复用公共基类合并原文与前情。
只为本次待提取窗口的当日回合分配可引用编号，背景材料和前情不进入回合编号表。
"""

from copy import deepcopy

from contracts.character import CharacterProfile
from contracts.conversation import InheritedSource, TurnSource

from ...domain.event.card import CardEvent, CardPlan, EventCardBaseline
from ...domain.event.generation import EventGenerationRequest, EventInput, EventNumbering, EventReviewSource
from ...domain.job import ClaimedMemoryJob
from ...prompts import render_prompt
from .prompts.generation import GENERATION_PROMPT
from .prompts.review import REVIEW_PROMPT
from ..input_processor import MemoryInputProcessor


class EventInputProcessor(MemoryInputProcessor):
    """为事件提取准备同日原文、已有卡片、编号表与基线快照。"""

    async def prepare_event(
        self, job: ClaimedMemoryJob,
    ) -> EventInput[TurnSource, InheritedSource, CharacterProfile]:
        """按任务获知日取材，支持后窗补提同日未覆盖的早窗。

        Args:
            job: 提供角色、窗口和获知日的已领取事件任务。

        Returns:
            包含当日合并原文、前情上下文、角色资料与同日已有卡的输入。

        Raises:
            ValueError: 任务缺少获知日。
            StoredPayloadError: 同日正式卡损坏。
            MemorySourceChanged: 窗口来源不完整、归属不符或前情不可用。
        """
        day = job.event_progress.acquire_date
        if day is None:
            raise ValueError("事件提取任务缺少获知日。")
        window_ids = await self._store.read_pending_event_windows(job.job_id)
        conversation_id, context = await self._merge_pending_window_contexts(job.character_id, window_ids, day)
        profile = await self._read_profile(job.character_id)
        same_day_cards = await self._store.read_same_day_event_cards(job.character_id, day)
        return EventInput(
            window_id=job.window_id,
            conversation_id=conversation_id,
            character_id=job.character_id,
            acquire_date=day,
            profile=profile,
            window_context=context,
            source_window_ids=window_ids,
            same_day_cards=same_day_cards,
        )

    @staticmethod
    def build_event_request(
        event_input: EventInput[TurnSource, InheritedSource, CharacterProfile],
    ) -> EventGenerationRequest:
        """把事件材料排成模型输入，并建立回合、卡片、条目三套编号表。

        Args:
            event_input: 事件取材结果。

        Returns:
            可以直接交给模型和解析器的请求对象。
        """
        context = event_input.window_context
        acquire_date_str = event_input.acquire_date.isoformat()

        # 只给本次待提取窗口的当日回合编号，背景与前情不能作为新事实的独立证据。
        cards = [published.card.fill_entry_ids() for published in event_input.same_day_cards]
        numbering = EventNumbering.build(
            turn_ids=(turn.turn_id for turn in context.current_turns),
            card_ids=(card.card_id for card in cards),
            entry_ids=(
                entry.entry_id
                for card in cards
                for entry in card.collect_entries()
                if entry.entry_id is not None
            ),
        )
        window_turns = [
            {
                **EventInputProcessor._turn_payload(turn, numbering.turn_number(turn.turn_id)),
                "acquire_date": turn.user_messages[0].local_date.isoformat(),
            }
            for turn in context.current_turns
        ]
        same_day_payload = [
            {
                "card_ref": numbering.card_number(card.card_id),
                "name": card.name,
                "forgetfulness": card.forgetfulness,
                "acquire_date": acquire_date_str,
                "events": [
                    EventInputProcessor._project_entry(entry, numbering) for entry in card.events
                ],
                "plans": [
                    EventInputProcessor._project_entry(entry, numbering) for entry in card.plans
                ],
            }
            for card in cards
        ]
        payload: dict[str, object] = {
            "WINDOW_TURNS": window_turns,
            "SAME_DAY_EVENT_CARDS": same_day_payload,
            "INHERITED_CONTEXT": EventInputProcessor._inherited_context_payload(context),
        }
        baselines = tuple(
            EventCardBaseline.from_published(published)
            for published in event_input.same_day_cards
        )
        # 窗口按封存顺序复核，回合按原文时间编号。不能从回合顺序反推窗口顺序。
        return EventGenerationRequest(
            system_prompt=render_prompt(GENERATION_PROMPT, event_input.profile.user_appellation),
            payload=payload,
            character_id=event_input.character_id,
            acquire_date=event_input.acquire_date,
            source_window_ids=event_input.source_window_ids,
            numbering=numbering,
            same_day_cards=event_input.same_day_cards,
            candidate_baselines=baselines,
            turn_window_ids=tuple(turn.window_id for turn in context.current_turns),
            user_appellation=event_input.profile.user_appellation,
        )

    @staticmethod
    def build_review_request(
        source: EventReviewSource, candidates: tuple[str, ...],
    ) -> EventGenerationRequest:
        """用生成时保存的审核快照和草稿构造合稿请求。

        Args:
            source: 生成阶段提交的审核快照，不含生成专用提示词。
            candidates: 通过解析校验的模型原始输出，顺序与采样顺序一致。

        Returns:
            附带候选与独立审核提示词的请求，不修改已保存的材料。
        """
        return EventGenerationRequest(
            system_prompt=render_prompt(REVIEW_PROMPT, source.user_appellation),
            payload={**deepcopy(source.payload), "CANDIDATES": list(candidates)},
            character_id=source.character_id,
            acquire_date=source.acquire_date,
            source_window_ids=source.source_window_ids,
            numbering=source.numbering,
            same_day_cards=source.same_day_cards,
            candidate_baselines=source.candidate_baselines,
            turn_window_ids=source.turn_window_ids,
            user_appellation=source.user_appellation,
        )

    @staticmethod
    def _project_entry(
        entry: CardEvent | CardPlan, numbering: EventNumbering,
    ) -> dict[str, object]:
        """把同日旧卡的一条记录投影为带整数编号的模型协议对象。

        Args:
            entry: 旧卡中的进展或计划条目。
            numbering: 本次请求使用的编号表。

        Returns:
            含条目编号、主体、陈述、双日期和更正目标编号的字典。
        """
        if isinstance(entry, CardEvent):
            time_field, other_date = "occurrence_time", entry.occurrence_time
        else:
            time_field, other_date = "target_time", entry.target_time
        return {
            "entry_ref": numbering.entry_number(entry.entry_id or ""),
            "actor": entry.actor.value,
            "statement": entry.statement,
            "acquire_time": entry.acquire_time.isoformat(),
            time_field: other_date.isoformat() if other_date is not None else None,
            "corrects_entry_ref": (
                numbering.entry_number(entry.corrects_entry_id)
                if entry.corrects_entry_id is not None else None
            ),
        }

    @staticmethod
    def _inherited_context_payload(context) -> dict[str, object] | None:
        """构造仅供消歧的背景材料，不分配可引用的回合编号。

        Args:
            context: 合并后的窗口上下文，包含摘要、早先日期轮次和前驱尾部原文。

        Returns:
            背景材料字典；没有任何背景材料时返回 None。
        """
        summary = context.predecessor_summary
        predecessor = context.predecessor_source
        earlier = context.earlier_date_turns
        if summary is None and predecessor is None and not earlier:
            return None
        payload: dict[str, object] = {}
        if summary is not None:
            payload["summary"] = summary.text
        if earlier:
            payload["earlier_date_turns"] = [
                {
                    "user_messages": [EventInputProcessor._message_payload(m) for m in turn.user_messages],
                    "accepted_reply": EventInputProcessor._message_payload(turn.accepted_reply),
                }
                for turn in earlier
            ]
        if predecessor is not None:
            payload["complete_turns"] = [
                {
                    "user_messages": [EventInputProcessor._message_payload(m) for m in turn.user_messages],
                    "accepted_reply": EventInputProcessor._message_payload(turn.accepted_reply),
                }
                for turn in predecessor.complete_turns
            ]
        return payload
