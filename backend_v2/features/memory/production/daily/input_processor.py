"""组装日记生成、审核、返工与纠错阶段的模型输入。

选择归属日尚未发布的窗口，由公共处理器合并原文和前情。
日记处理器读取同日正式底稿、维护回合编号表并构造各阶段请求。
"""

import json
from copy import deepcopy

from contracts.character import CharacterProfile
from contracts.conversation import InheritedSource, TurnSource
from shared.time import BackendTime

from ...domain.daily.document import ENTRY_FIELDS, DailyDocument, DailyEntryError
from ...domain.daily.generation import (
    DailyGenerationRequest, DailyInput, DailyReviewInput, DailyWindowMeta, MaterialNumbering,
)
from ...domain.daily.review import DailyReviewIssue, DailyReviewResult
from ...domain.job import ClaimedMemoryJob
from ...prompts import render_prompt
from .prompts.generation import ENTRY_CORRECTION_PROMPT, GENERATION_PROMPT, REVISION_PROMPT
from .prompts.review import REVIEW_PROMPT
from ..input_processor import MemoryInputProcessor


class DailyInputProcessor(MemoryInputProcessor):
    """为日记生成、审核、修改和纠错准备材料与请求。"""

    async def prepare_daily(
        self, job: ClaimedMemoryJob,
    ) -> DailyInput[TurnSource, InheritedSource, CharacterProfile]:
        """按任务归属日取材，首次生成和同日续写共用这条路径。

        Args:
            job: 提供角色、窗口和日记归属日期的已领取任务。

        Returns:
            角色资料、归属日及其时区、窗口材料和可选的同日正式底稿。

        Raises:
            MemorySourceChanged: 窗口来源不完整、归属不符或前情不可用。
            StoredPayloadError: 同日正式底稿损坏。
        """
        day = job.daily_progress.memory_date
        # 只有生成才需要现查窗口，审核续跑直接使用进度中的材料。
        window_ids = await self._store.read_pending_daily_windows(job.job_id)
        conversation_id, context = await self._merge_pending_window_contexts(job.character_id, window_ids, day)
        profile = await self._read_profile(job.character_id)
        # 同日已有正式日记时取作续写底稿，版本引用随候选一起提交。
        base = await self._store.read_published_daily(job.character_id, day)
        local = BackendTime.local(context.current_turns[0].user_messages[0].created_at)
        window = DailyWindowMeta(
            job.window_id, conversation_id, job.character_id, day,
            local.tzname() or local.strftime("%z"),
        )
        return DailyInput(window, profile, context, base)

    @staticmethod
    def build_daily_request(
        daily_input: DailyInput[TurnSource, InheritedSource, CharacterProfile],
    ) -> DailyGenerationRequest:
        """把一次日记生成的材料排成模型输入。

        Args:
            daily_input: 角色、归属日期、窗口材料与同日底稿。

        Returns:
            可以直接交给模型和解析器的请求。
        """
        window = daily_input.window
        profile = daily_input.profile
        context = daily_input.window_context
        predecessor = context.predecessor_source
        summary = context.predecessor_summary
        base_daily = daily_input.base.document if daily_input.base else None
        # 编号顺序固定为本日归属轮、同窗背景轮、前驱原文。
        material_turns = context.current_turns + context.earlier_date_turns + (
            predecessor.complete_turns if predecessor else ()
        )
        # 原文、摘要和旧底稿可能引用同一轮，统一编号后同一回合只占一个编号。
        numbering = MaterialNumbering.build(
            turn_ids=[
                *(turn.turn_id for turn in material_turns),
                *(summary.source_turn_ids if summary else ()),
                *(sorted(base_daily.collect_source_turn_ids()) if base_daily is not None else ()),
            ],
        )
        # 每条证据引用所属回合，消息仅保留内容、说话人和时间。
        payload: dict[str, object] = {
            "CHARACTER_CONTEXT": {
                "name": profile.name,
                "user_appellation": profile.user_appellation,
                "card": profile.card,
            },
            "WINDOW_META": window.to_payload(),
            "WINDOW_TURNS": [
                DailyInputProcessor._turn_payload(turn, numbering.turn_number(turn.turn_id))
                for turn in context.current_turns
            ],
            "BASE_DAILY": (
                DailyInputProcessor._base_daily_payload(base_daily, numbering) if base_daily is not None else None
            ),
            "EARLIER_DATE_TURNS": [
                DailyInputProcessor._turn_payload(turn, numbering.turn_number(turn.turn_id)) for turn in context.earlier_date_turns
            ],
            "CONTINUATION_EPISODE_SUMMARY": summary.text if summary else None,
            "INHERITED_CONTEXT": DailyInputProcessor._inherited_payload(predecessor, numbering),
            "ALLOWED_SOURCE_TURN_IDS": numbering.allowed_turn_numbers(),
        }
        return DailyGenerationRequest(
            system_prompt=render_prompt(GENERATION_PROMPT, profile.user_appellation),
            payload=payload,
            memory_date=window.memory_date,
            source_window_ids=tuple(dict.fromkeys(
                (*(base_daily.source_window_ids if base_daily is not None else ()),
                 *(turn.window_id for turn in context.current_turns))
            )),
            numbering=numbering,
        )

    @staticmethod
    def build_entry_correction_feedback(
        original: DailyGenerationRequest, invalid_entries: tuple[DailyEntryError, ...],
        *, review: DailyReviewResult | None = None,
    ) -> str | None:
        """仅追加待修条目和相关审核意见，沿用对话开头的完整材料。

        Args:
            original: 首次生成、审核或修改的请求，沿用其原文和编号表。
            invalid_entries: 本次解析失败的条目，按原始位置排列。
            review: 审核模型直接修改时返回的意见，供纠正其修改操作时使用。

        Returns:
            追加到历史的纠错消息。没有可定位的条目或目标缺失时返回 None。
        """
        # 修改数组的下标和日记编号没有对应关系，不能用下标补出缺失的目标。
        if not invalid_entries or any(item.entry_id is None for item in invalid_entries):
            return None

        payload = {}
        payload["INVALID_ENTRIES"] = [
            {
                "field_name": item.field_name, "index": item.index, "entry_id": item.entry_id,
                "raw": deepcopy(item.raw), "errors": list(item.errors),
            }
            for item in invalid_entries
        ]

        # 直接审核的意见来自响应，返工的意见已经随原请求完成了来源回填。
        targets = {item.entry_id for item in invalid_entries}
        if review is not None:
            payload["REVIEW_SUMMARY"] = review.summary
            payload["REVIEW_ISSUES"] = DailyInputProcessor._review_issue_payloads(
                original.payload, original.numbering, review.issues,
            )
        elif "REVIEW_ISSUES" in original.payload:
            payload["REVIEW_ISSUES"] = original.payload["REVIEW_ISSUES"]
        if "REVIEW_ISSUES" in payload:
            payload["REVIEW_ISSUES"] = [
                issue for issue in payload["REVIEW_ISSUES"] if issue["entry_id"] in targets
            ]

        character = original.payload["CHARACTER_CONTEXT"]
        name = character.get("user_appellation") if isinstance(character, dict) else None
        return render_prompt(ENTRY_CORRECTION_PROMPT, name or "") + "\n" + json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def build_review_request(source: DailyReviewInput) -> DailyGenerationRequest:
        """为审核模型组装候选和原始材料。

        Args:
            source: 从日记进度恢复的候选、材料和编号表。

        Returns:
            包含带编号候选和审核提示词的请求。
        """
        payload = dict(source.payload)
        payload["CANDIDATE"] = DailyInputProcessor._assign_entry_ids(source)
        return DailyInputProcessor._build_daily_request_from_snapshot(source, REVIEW_PROMPT, payload)

    @staticmethod
    def _build_daily_request_from_snapshot(
        source: DailyReviewInput, prompt: str, payload: dict[str, object],
    ) -> DailyGenerationRequest:
        """用候选快照补齐模型请求的元数据。

        Args:
            source: 候选日记及生成时的编号表。
            prompt: 当前阶段使用的提示词模板。
            payload: 已按阶段整理的材料。

        Returns:
            替换角色称呼并沿用原归属日、来源窗口和回合编号表的请求。
        """
        character = payload["CHARACTER_CONTEXT"]
        name = character.get("user_appellation") if isinstance(character, dict) else None
        return DailyGenerationRequest(
            system_prompt=render_prompt(prompt, name or ""), payload=payload,
            memory_date=source.candidate.memory_date,
            source_window_ids=source.candidate.source_window_ids, numbering=source.numbering,
        )

    @staticmethod
    def _assign_entry_ids(source: DailyReviewInput) -> dict[str, object]:
        """在候选副本上按栏目和原位置编号。

        Args:
            source: 待审核或修改的候选及其回合编号表。

        Returns:
            带临时条目编号和回合序号的正文，不含内部窗口标识和归属日。
        """
        body = DailyInputProcessor._base_daily_payload(source.candidate, source.numbering)
        body.pop("memory_date", None)
        ids = iter(source.candidate.assign_entry_ids())
        for field in ENTRY_FIELDS:
            for entry in body[field]:  # type: ignore[union-attr]
                entry["entry_id"] = next(ids)
        return body

    @staticmethod
    def build_revision_request(
        source: DailyReviewInput, *, review_summary: str, review_issues: tuple[DailyReviewIssue, ...],
    ) -> DailyGenerationRequest:
        """给修改模型提供原始对话、上次日记和逐条审核意见。

        Args:
            source: 生成时保存的材料、编号表和候选。
            review_summary: 上次审核的总体意见。
            review_issues: 指定修改位置、原因和参考来源的逐条意见。

        Returns:
            沿用原回合编号、只要求返回指定修改项的请求。
        """
        payload = dict(source.payload)
        payload["PREVIOUS_DAILY"] = DailyInputProcessor._assign_entry_ids(source)
        payload["REVIEW_SUMMARY"] = review_summary
        payload["REVIEW_ISSUES"] = DailyInputProcessor._review_issue_payloads(
            payload, source.numbering, review_issues,
        )
        return DailyInputProcessor._build_daily_request_from_snapshot(source, REVISION_PROMPT, payload)

    @staticmethod
    def _review_issue_payloads(
        payload: dict[str, object], numbering: MaterialNumbering, review_issues: tuple[DailyReviewIssue, ...],
    ) -> list[dict[str, object]]:
        """为返工和局部纠错统一还原审核意见的回合编号和原文。

        Args:
            payload: 生成时提供给模型的对话和前情材料。
            numbering: 真实回合标识对应的编号表。
            review_issues: 已解析的逐条审核意见。

        Returns:
            带回合序号和可用原文的意见列表，引用为空时仍保留意见描述。
        """
        # 只回填能找到的原文。旧底稿可能只有引用，仍保留审核意见。
        inherited = payload.get("INHERITED_CONTEXT") or {}
        turns = {
            turn["turn"]: turn
            for group in (payload["WINDOW_TURNS"], payload["EARLIER_DATE_TURNS"], inherited.get("complete_turns", []))
            for turn in group
        }
        issues = []
        for issue in review_issues:
            refs = [numbering.turn_number(ref) for ref in issue.source_turn_ids]
            issues.append({
                "entry_id": issue.entry_id, "severity": issue.severity, "type": issue.type,
                "description": issue.description, "source_turn_ids": refs,
                "source_turns": [turns[ref] for ref in refs if ref in turns],
            })
        return issues

    @staticmethod
    def _base_daily_payload(
        base_daily: DailyDocument, numbering: MaterialNumbering,
    ) -> dict[str, object]:
        """把同日底稿里的旧引用也换成编号。

        Args:
            base_daily: 同日已有日记。
            numbering: 本次请求的编号表。

        Returns:
            不含窗口标识、来源为编号的底稿。
        """
        body: dict[str, object] = dict(base_daily.to_json())
        # 续写时去掉内部窗口标识，把底稿中的旧引用也换成本次请求的编号。
        body.pop("source_window_ids", None)
        for field in ENTRY_FIELDS:
            body[field] = [
                {
                    **entry,
                    "source_turn_ids": [
                        numbering.turn_number(ref) for ref in entry["source_turn_ids"]
                    ],
                }
                for entry in body[field]  # type: ignore[union-attr]
            ]
        return body

    @staticmethod
    def _inherited_payload(
        inherited: InheritedSource | None, numbering: MaterialNumbering,
    ) -> dict[str, object] | None:
        """返回模型协议里的前情原文。

        Args:
            inherited: 前驱窗口的材料；没有前驱时为 None。
            numbering: 本次请求的编号表。

        Returns:
            只有继承回合的字典，或 None。
        """
        if inherited is None:
            return None
        return {
            "complete_turns": [
                MemoryInputProcessor._turn_payload(turn, numbering.turn_number(turn.turn_id))
                for turn in inherited.complete_turns
            ],
        }
