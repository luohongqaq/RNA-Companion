"""实现在线记忆召回的独立总结编排服务。

由 `RecallService` 在 `MemorySelectionService` 交卷后调用。正式正文装填、自动附带
去重日记与载荷构建委托给 `RecallSummaryInputProcessor`，本服务聚焦于：
1. 对空选结果直接短路（`NO_MEMORY_NEEDED` / `NO_RELEVANT_MEMORY` / `EMPTY_STORE` 返回 `EMPTY`，
   `INCOMPLETE` 返回 `INCOMPLETE`）；
2. 调用 `RecallSummaryInputProcessor` 装填固定快照下的正式记忆材料并构造请求载荷；
3. 首答和纠错共用总结时限。调用失败时只交付已选材料的整体判断，缺少判断则返回未完成。
4. 正常总结附上已选材料的缺口，降级时只附上实际采用的分支判断所对应的缺口。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

from contracts.recall import RecallStatus
from shared.llm import LlmMessage
from shared.tokens import TokenCounter

from .config import RecallConfig
from .diagnostics import logger
from .domain.context import RecallExecutionContext
from .domain.selection import RecallReason
from .domain.summary import (
    RecallMaterialBundle,
    RecallSelections,
    RecallSummaryInput,
    RecallSummaryOutcome,
    RecallSummaryResponse,
)
from .input_processors import (
    ReadSnapshotDaily,
    ReadSnapshotDailyByDate,
    ReadSnapshotEventCard,
    ReadSnapshotTopic,
    ReadSnapshotUserProfile,
    RecallSummaryInputProcessor,
)
from .writer import RecallWriter

_PROMPTS_ROOT = Path(__file__).resolve().parent / "prompts"
_SUMMARY_PROMPT_PATH = _PROMPTS_ROOT / "memory-summary" / "PROMPT.md"
_EMPTY_LIST_PATTERN = re.compile(r"\[\s*\]")



class RecallSummaryService:
    """协调正式记忆装填与独立总结模型调用的公开服务。"""

    def __init__(
        self,
        *,
        read_daily: ReadSnapshotDaily,
        read_daily_by_date: ReadSnapshotDailyByDate,
        read_event_card: ReadSnapshotEventCard,
        read_topic: ReadSnapshotTopic,
        writer: RecallWriter,
        counter: TokenCounter,
        read_user_profile: ReadSnapshotUserProfile | None = None,
        config: RecallConfig | None = None,
        summary_prompt_path: Path = _SUMMARY_PROMPT_PATH,
    ) -> None:
        """注入固定快照正文读取回调、统一召回模型写入器、分词计数器与提示词路径。

        Args:
            read_daily: 按日记文档标识读取固定快照日记详情的回调。
            read_daily_by_date: 按日记日期读取固定快照日记详情的回调，用于自动附带日记。
            read_event_card: 按独立事件卡标识读取固定快照事件卡详情的回调。
            read_topic: 按主题标识读取固定快照主题详情的回调。
            writer: 在线召回统一模型调用端口。
            counter: 本地分词计数器，用于控制总结输入材料单份与总预算。
            read_user_profile: 可选按用户画像标识读取固定快照公开详情的回调。
            config: 总结材料预算、附带日记篇数、字数上限与重试次数配置。
            summary_prompt_path: 记忆总结提示词模板路径。
        """
        self._config = config or RecallConfig()
        self._writer = writer
        self._input_processor = RecallSummaryInputProcessor(
            read_daily=read_daily,
            read_daily_by_date=read_daily_by_date,
            read_event_card=read_event_card,
            read_topic=read_topic,
            read_user_profile=read_user_profile,
            counter=counter,
            config=self._config,
        )
        self._summary_prompt_template = summary_prompt_path.read_text(encoding="utf-8-sig").strip()

    async def summarize(
        self,
        *,
        context: RecallExecutionContext,
        selections: RecallSelections,
        deadline: float | None = None,
    ) -> RecallSummaryOutcome:
        """根据长期记忆与用户画像双路终选清单装填正式材料并生成合并总结。

        Args:
            context: 整次召回各分支共用的只读执行上下文。
            selections: 两路选材及其各自的临时编号表。
            deadline: 预留提交时间后的单调时钟截止点，独立总结时可省略。

        Returns:
            包含最终状态（`READY`/`EMPTY`/`INCOMPLETE`）、总结正文与装填材料集的 `RecallSummaryOutcome`。
        """
        started_at = time.monotonic()
        limit = asyncio.timeout_at(deadline)
        try:
            if selections.timed_out:
                outcome = RecallSummaryOutcome(
                    status=RecallStatus.INCOMPLETE, error_type="RecallTimeout",
                    error_message="选材耗尽召回预算",
                )
            else:
                async with limit:
                    outcome = await self._summarize_materials(context, selections)
        except TimeoutError:
            if not limit.expired():
                raise
            logger.warning("recall.work_timeout stage=summary")
            outcome = RecallSummaryOutcome(
                status=RecallStatus.INCOMPLETE, error_type="RecallTimeout",
                error_message="总结耗尽召回预算",
            )

        # 主动空选和正文全部不可用时不回填判断，以免重新引入无依据的内容。
        if outcome.status is RecallStatus.INCOMPLETE and outcome.error_type:
            outcome = outcome.with_selection_summaries(selections, max_chars=self._config.summary_max_chars)
            logger.warning(
                "recall.summary_fallback error_type=%s delivered_branches=%d retry_count=%d duration_ms=%.0f",
                outcome.error_type, outcome.delivered_branches, outcome.retry_count,
                (time.monotonic() - started_at) * 1000,
            )
        return self._record_summary(outcome, started_at)

    async def _summarize_materials(
        self, context: RecallExecutionContext, selections: RecallSelections,
    ) -> RecallSummaryOutcome:
        """装填已选正文并调用模型，保留原始选材缺口。

        Args:
            context: 当前回合的固定快照和对话背景。
            selections: 在时限内返回的分支结果。

        Returns:
            总结校验结果，异常降级由调用方统一处理。
        """
        if selections.memory is None:
            return RecallSummaryOutcome(status=RecallStatus.INCOMPLETE)
        final_selection = selections.memory.final_selection
        profile = selections.user_profile
        user_profile_selection = profile.final_selection if profile else None
        selected_profiles = user_profile_selection.selected if user_profile_selection is not None else ()

        # 1. 双路均空选时快速短路：长期记忆未完成返回 INCOMPLETE，否则返回 EMPTY（画像分支降级兜底为无画像）。
        if not final_selection.selected and not selected_profiles:
            status = (
                RecallStatus.INCOMPLETE
                if final_selection.reason is RecallReason.INCOMPLETE
                else RecallStatus.EMPTY
            )
            return RecallSummaryOutcome(status=status)

        # 2. 按固定快照版本号装填选中的长期用户画像与长期记忆，并为事件/主题日块自动附带去重日记。
        prepared_materials = await self._input_processor.prepare_materials(
            character_id=context.character_id,
            snapshot_version=context.snapshot_version,
            selected_items=final_selection.selected,
            numbering=selections.memory.numbering,
            selected_user_profiles=selected_profiles,
            user_profile_numbering=profile.numbering if profile else None,
            user_appellation=context.user_appellation,
        )
        if not prepared_materials.has_any_materials():
            outcome = RecallSummaryOutcome(
                status=RecallStatus.INCOMPLETE,
                summary="",
                material_bundle=prepared_materials,
                error_message="选材清单中的所有编号均未能装填出正式记忆或用户画像正文。",
            )
            return outcome

        # 3. 组装独立总结模型的系统提示词与两段式结构化输入载荷。
        system_prompt = context.render_user_name(self._summary_prompt_template)
        user_payload = self._input_processor.build_summary_payload(
            context=context,
            prepared_materials=prepared_materials,
            memory_selection_summary=final_selection.selection_summary,
            user_profile_selection_summary=user_profile_selection.selection_summary if user_profile_selection else "",
        )

        # 4. SDK 的单次超时不能约束两次请求的合计耗时。
        try:
            async with asyncio.timeout(self._config.summary_timeout_seconds):
                outcome = await self._invoke_summary_with_retry(
                    system_prompt=system_prompt,
                    user_payload=user_payload,
                    prepared_materials=prepared_materials,
                )
        except TimeoutError:
            outcome = RecallSummaryOutcome(
                status=RecallStatus.INCOMPLETE, material_bundle=prepared_materials,
                error_type="SummaryTimeout", error_message="总结模型超过总时限",
            )
        # 5. 让回复模型直接看到选材时的原话。空选降级时 unresolved 可能是内部错误，
        # 不能因为另一分支有可用材料，就把这条错误也交给回复模型。
        unresolved = final_selection.unresolved if final_selection.selected else ()
        if user_profile_selection is not None and user_profile_selection.selected:
            unresolved += user_profile_selection.unresolved
        return outcome.with_unresolved(unresolved, max_chars=self._config.summary_max_chars)

    @staticmethod
    def _record_summary(outcome: RecallSummaryOutcome, started_at: float) -> RecallSummaryOutcome:
        """记录实际装填量，空选和装填失败也使用相同的统计口径。

        Args:
            outcome: 本轮总结结果。
            started_at: 总结阶段的单调时钟起点。

        Returns:
            原总结结果。
        """
        prepared_materials = outcome.material_bundle
        logger.info(
            "recall.summary_done status=%s items=%s profiles=%s attached_dailies=%s summary_chars=%s duration_ms=%.0f",
            outcome.status.value,
            len(prepared_materials.items) if prepared_materials else 0,
            len(prepared_materials.user_profiles) if prepared_materials else 0,
            len(prepared_materials.attached_daily_dates) if prepared_materials else 0,
            len(outcome.summary),
            (time.monotonic() - started_at) * 1000,
        )
        return outcome

    async def _invoke_summary_with_retry(
        self,
        *,
        system_prompt: str,
        user_payload: dict[str, Any],
        prepared_materials: RecallMaterialBundle,
    ) -> RecallSummaryOutcome:
        """执行独立总结模型调用，不合规时有限次反馈纠错，失败时降级为空总结。

        Args:
            system_prompt: 已替换称呼的总结系统提示词。
            user_payload: 结构化的总结输入字典。
            prepared_materials: 已装填完成的正式材料集合。

        Returns:
            最终的 `RecallSummaryOutcome`。
        """
        messages: list[LlmMessage] = [
            LlmMessage("system", system_prompt),
            LlmMessage("user", json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))),
        ]
        max_attempts = 1 + self._config.max_summary_retries
        last_error = "记忆总结生成失败。"

        for attempt in range(max_attempts):
            try:
                response = await self._writer.generate_summary(
                    RecallSummaryInput(
                        messages=tuple(messages),
                        timeout_seconds=self._config.summary_timeout_seconds,
                    ),
                )
            except asyncio.CancelledError:
                # 严禁吞掉取消信号，确保用户追加消息或取消回合时立即退出。
                raise
            except Exception as exc:
                logger.warning(
                    "recall.summary_failed attempt=%d error_type=%s location=%s",
                    attempt + 1, type(exc).__name__, logger.location(exc),
                )
                return RecallSummaryOutcome(
                    status=RecallStatus.INCOMPLETE,
                    summary="",
                    material_bundle=prepared_materials,
                    retry_count=attempt,
                    error_message=f"总结模型调用异常: {type(exc).__name__}",
                    error_type=type(exc).__name__,
                )

            validated_outcome, feedback_error = self._validate_summary_response(
                response=response,
                prepared_materials=prepared_materials,
                retry_count=attempt,
            )
            if validated_outcome is not None:
                return validated_outcome

            last_error = feedback_error or last_error
            logger.warning(
                "recall.summary_invalid attempt=%d finish_reason=%s chars=%d will_retry=%s",
                attempt + 1, response.finish_reason, len(response.content or ""), attempt + 1 < max_attempts,
            )
            if attempt + 1 < max_attempts:
                messages.append(LlmMessage("assistant", response.content or ""))
                messages.append(
                    LlmMessage(
                        "user",
                        f"上一份总结未通过校验：{last_error} 请直接输出修正后的总结正文（若无可补充回忆则只输出 null）。",
                    )
                )

        return RecallSummaryOutcome(
            status=RecallStatus.INCOMPLETE,
            summary="",
            material_bundle=prepared_materials,
            retry_count=self._config.max_summary_retries,
            error_message=last_error,
            error_type="InvalidSummaryOutput",
        )

    def _validate_summary_response(
        self,
        *,
        response: RecallSummaryResponse,
        prepared_materials: RecallMaterialBundle,
        retry_count: int,
    ) -> tuple[RecallSummaryOutcome | None, str | None]:
        """校验总结模型单次输出是否完整、非空且不超字数上限。

        Args:
            response: 模型返回的原始总结响应。
            prepared_materials: 本次装填完成的正式材料集合。
            retry_count: 当前已经发生的纠错次数。

        Returns:
            `(校验通过时的 RecallSummaryOutcome 或 None, 失败时的纠错提示或 None)`。
        """
        if response.finish_reason is not None and response.finish_reason != "stop":
            return None, f"输出未完整结束（finish_reason={response.finish_reason!r}），请精简后重新完整输出。"

        cleaned = response.content.strip()
        if not cleaned:
            return None, "输出为空白，请输出简明记忆总结正文，若无可补充内容请只输出 null。"

        if cleaned.lower() == "null" or _EMPTY_LIST_PATTERN.fullmatch(cleaned):
            return (
                RecallSummaryOutcome(
                    status=RecallStatus.EMPTY,
                    summary="",
                    material_bundle=prepared_materials,
                    retry_count=retry_count,
                ),
                None,
            )

        if len(cleaned) > self._config.summary_max_chars:
            return (
                None,
                f"总结长度 {len(cleaned)} 字，超过 {self._config.summary_max_chars} 字上限，请压缩冗余表述后重新输出。",
            )

        return (
            RecallSummaryOutcome(
                status=RecallStatus.READY,
                summary=cleaned,
                material_bundle=prepared_materials,
                retry_count=retry_count,
            ),
            None,
        )
