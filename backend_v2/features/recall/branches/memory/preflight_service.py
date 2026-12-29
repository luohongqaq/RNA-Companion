"""组织在线记忆召回的首轮查询生成、首屏预检索准备与选材 Agent 初始输入组装。

由 `MemoryRecallService` 在锁定快照版本后调用。本服务负责：
1. 读取固定快照下三类记忆的覆盖范围（`MEMORY_TIME_COVERAGE`）；
2. 用整窗对话历史（含可选前驱窗口摘要）与角色边界调用 `RecallWriter.generate_preflight_query()` 生成首轮查询词；
   - 模型返回 `null` 时尊重其判断，跳过首屏预检索，仍交给选材 Agent 最终确认；
   - 模型超时（默认 5 秒）或格式异常时，用最近 6 条对话消息加本轮输入兜底生成查询词；
3. 当查询词非空且存在可检索的事件卡或主题时，复用 `SemanticSearchToolHandler.build_preflight_page()`
   生成首屏材料并同步更新临时编号表与短游标表；
4. 格式化最近三轮已采用回合的选材备忘（含 `next_turn_hint`）并组装完整的 `MemorySelectionInput`。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from pathlib import Path

from contracts.memory import MemorySnapshotCoverage
from shared.time import BackendTime

from features.recall.config import RecallConfig
from features.recall.diagnostics import logger
from features.recall.domain.context import RecallChatMessage, RecallExecutionContext
from .domain.execution import MemoryToolContext
from .domain.preparation import (
    MemoryPreflightOutcome,
    MemorySelectionInput,
    PreflightQueryInput,
    QuerySource,
    RecallQueryRecord,
)
from .selection_input_processor import MemorySelectionInputProcessor
from features.recall.domain.cursor import RecallCursorTable
from .domain.numbering import MemoryNumbering
from features.recall.domain.progress import RecallTurnHistory
from .domain.tools import RecallPage
from .tools.semantic_search_handler import SemanticSearchToolHandler
from features.recall.writer import RecallWriter

ReadSnapshotCoverage = Callable[[str, int], Awaitable[MemorySnapshotCoverage]]

_PROMPTS_ROOT = Path(__file__).resolve().parent / "prompts"
_SKILL_PATH = _PROMPTS_ROOT / "memory-selection" / "SKILL.md"
_QUERY_PROMPT_PATH = _PROMPTS_ROOT / "query-generation" / "PROMPT.md"

class MemoryPreflightService:
    """负责单回合在线召回的首轮查询生成、首屏预检索与选材输入组装。"""

    def __init__(
        self,
        *,
        read_snapshot_coverage: ReadSnapshotCoverage,
        writer: RecallWriter | None = None,
        semantic_search_handler: SemanticSearchToolHandler | None = None,
        config: RecallConfig | None = None,
        skill_path: Path = _SKILL_PATH,
        query_prompt_path: Path = _QUERY_PROMPT_PATH,
    ) -> None:
        """注入快照覆盖查询、召回模型写入器、首屏语义搜索处理器与提示词路径。

        Args:
            read_snapshot_coverage: 读取固定快照三类记忆数量与日期覆盖范围的回调。
            writer: 可选的召回模型调用端口；省略时跳过模型查询生成并走最近对话兜底。
            semantic_search_handler: 可选的语义搜索处理器，用于生成首屏 `PREFETCH`。
            config: 超时、兜底条数与终选额度配置。
            skill_path: 选材 `SKILL.md` 路径。
            query_prompt_path: 首轮查询生成提示词模板路径。
        """
        self._read_snapshot_coverage = read_snapshot_coverage
        self._writer = writer
        self._semantic_search_handler = semantic_search_handler
        self._config = config or RecallConfig()
        self._input_processor = MemorySelectionInputProcessor(self._config)
        self._skill_template = self._load_skill_body(skill_path)
        self._query_prompt_template = query_prompt_path.read_text(encoding="utf-8-sig").strip()

    async def prepare(
        self,
        *,
        context: RecallExecutionContext,
        recent_turn_histories: Sequence[RecallTurnHistory] = (),
        numbering: MemoryNumbering | None = None,
        cursor_table: RecallCursorTable | None = None,
        existing_query_record: RecallQueryRecord | None = None,
        remaining_search_seconds: float | None = None,
        now: datetime | None = None,
    ) -> MemorySelectionInput:
        """执行首轮查询生成、首屏预检索并组装选材 Agent 的完整初始输入。

        Args:
            context: 整次召回各分支共用的只读执行上下文。
            recent_turn_histories: 最近最多 3 个已采用对话回合的召回轨迹（旧到新）。
            numbering: 当前轮次的临时编号表（恢复时传入已有编号表）。
            cursor_table: 当前轮次的短游标表（恢复时传入已有游标表）。
            existing_query_record: 崩溃恢复时已落库的查询记录；非空时直接复用不再调模型。
            remaining_search_seconds: 写入初始 `POLICY` 的搜索剩余秒数，省略时按上下文截止时间计算。
            now: 本轮统一使用的当前时间锚点，省略时取后端当前时间。

        Returns:
            可直接启动选材 Agent 循环的 `MemorySelectionInput`。
        """
        started_at = time.monotonic()
        anchored_at = BackendTime.utc(now or BackendTime.now())
        active_numbering = numbering or MemoryNumbering()
        active_cursor_table = cursor_table or RecallCursorTable()

        search_seconds = (
            context.remaining_search_seconds(now=anchored_at)
            if remaining_search_seconds is None
            else max(0.0, remaining_search_seconds)
        )

        # 1. 读取固定快照下三类记忆的覆盖范围，同时判断是否存在可语义检索的事实记忆。
        coverage = await self._read_snapshot_coverage(context.character_id, context.snapshot_version)

        # 2. 查询和选材共用同一份对话与时间信息。
        query_input = self._input_processor.build_query_input(context, self._query_prompt_template, anchored_at)

        # 3. 确定本轮首屏查询词：恢复时复用已落库记录；无事实记忆时跳过；否则调模型或按最近 6 条兜底。
        query_record = await self._resolve_initial_query_record(
            existing_query_record=existing_query_record,
            coverage=coverage,
            query_input=query_input,
            remaining_seconds=search_seconds - (time.monotonic() - started_at),
            history_messages=context.history,
        )

        # 4. 当查询词非空且事实库非空时，复用语义搜索处理器生成首屏材料并更新编号/游标表。
        prefetch_page: RecallPage | None = None
        if (
            query_record.query is not None
            and coverage.has_searchable_facts
            and self._semantic_search_handler is not None
        ):
            tool_context = MemoryToolContext(
                character_id=context.character_id,
                snapshot_version=context.snapshot_version,
                numbering=active_numbering,
                cursor_table=active_cursor_table,
                user_appellation=context.user_appellation,
            )
            try:
                # 查询词生成也消耗搜索时间，首屏精排不能重新拿到完整预算。
                remaining = search_seconds - (time.monotonic() - started_at)
                if remaining <= 0:
                    raise TimeoutError("首屏搜索预算已耗尽")
                async with asyncio.timeout(remaining):
                    prefetch_page, active_numbering, active_cursor_table = (
                        await self._semantic_search_handler.build_preflight_page(
                            tool_context, query_record.query,
                        )
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 首屏预查失败不阻断选材循环，把原因留给日志，让选材 Agent 自主决定后续查阅。
                logger.warning(
                    "recall.preflight_failed operation=semantic_search error=%s location=%s duration_ms=%.0f",
                    type(exc).__name__, logger.location(exc), (time.monotonic() - started_at) * 1000,
                )
                prefetch_page = RecallPage(errors=(f"首屏预检索未完成（{type(exc).__name__}），可直接调用工具查阅。",))

        logger.info(
            "recall.preflight_done character_id=%s snapshot_version=%s query_source=%s "
            "has_query=%s prefetch_hits=%s duration_ms=%.0f",
            context.character_id,
            context.snapshot_version,
            query_record.source.value,
            query_record.query is not None,
            len(prefetch_page.items) if prefetch_page is not None else 0,
            (time.monotonic() - started_at) * 1000,
        )

        # 5. 渲染选材 SKILL 系统提示词并组装 8 块结构化初始输入载荷。
        system_prompt = context.render_user_name(self._skill_template)
        preflight = MemoryPreflightOutcome(
            query_record=query_record,
            prefetch_page=prefetch_page,
            numbering=active_numbering,
            cursor_table=active_cursor_table,
            coverage_summary=coverage.to_prompt_dict(),
        )
        return self._input_processor.build_selection_input(
            context, preflight, system_prompt=system_prompt, anchored_at=anchored_at,
            query_input=query_input, recent_turn_histories=recent_turn_histories,
            search_seconds=search_seconds,
        )

    async def _resolve_initial_query_record(
        self,
        *,
        existing_query_record: RecallQueryRecord | None,
        coverage: MemorySnapshotCoverage,
        query_input: PreflightQueryInput,
        remaining_seconds: float,
        history_messages: Sequence[RecallChatMessage],
    ) -> RecallQueryRecord:
        """产出本轮首屏查询记录：优先复用恢复记录，超时或异常时降级为最近 6 条消息兜底。"""
        if existing_query_record is not None:
            return existing_query_record

        # 记忆库中没有任何独立事件卡或主题时，无需发起首屏语义检索。
        if not coverage.has_searchable_facts:
            return RecallQueryRecord(query=None, source=QuerySource.MODEL)

        if self._writer is None:
            return self._build_recent_dialogue_preflight_query(
                history_messages,
                query_input.payload["CURRENT_INPUT"],
                message_limit=self._config.fallback_context_message_limit,
                reason="未配置召回模型写入器",
            )

        try:
            if remaining_seconds <= 0:
                raise TimeoutError("查询生成预算已耗尽")
            async with asyncio.timeout(min(remaining_seconds, query_input.timeout_seconds)):
                return await self._writer.generate_preflight_query(query_input)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("recall.query_generation_fallback error=%s location=%s", type(exc).__name__, logger.location(exc))
            return self._build_recent_dialogue_preflight_query(
                history_messages,
                query_input.payload["CURRENT_INPUT"],
                message_limit=self._config.fallback_context_message_limit,
                reason=type(exc).__name__,
            )

    @staticmethod
    def _build_recent_dialogue_preflight_query(
        history_messages: Sequence[RecallChatMessage],
        current_input_text: str,
        *,
        message_limit: int,
        reason: str,
    ) -> RecallQueryRecord:
        """查询生成超时或异常时，按 `message_limit` 截取最近对话加本轮输入拼接首屏查询词。

        Args:
            history_messages: 当前窗口已完成的历史消息。
            current_input_text: 本轮用户输入文本。
            message_limit: 兜底拼接时最多取用的最近历史消息条数（默认 6 条）。
            reason: 触发兜底的原因标识。

        Returns:
            标记为 `QuerySource.USER_MESSAGE_FALLBACK` 的查询记录。
        """
        tail_messages = history_messages[-message_limit:] if message_limit > 0 else ()
        fallback_query_messages = [
            message.content.strip() for message in tail_messages if message.content.strip()
        ]
        if current_input_text.strip():
            fallback_query_messages.append(current_input_text.strip())
        combined = "\n".join(fallback_query_messages).strip()
        return RecallQueryRecord(
            query=combined or None,
            source=QuerySource.USER_MESSAGE_FALLBACK,
            fallback_reason=reason,
        )

    @staticmethod
    def _load_skill_body(skill_path: Path) -> str:
        """读取 `SKILL.md` 并剥离 YAML frontmatter，返回纯指令正文。

        Args:
            skill_path: `SKILL.md` 文件路径。

        Returns:
            去除 frontmatter 后的 Markdown 指令正文。
        """
        text = skill_path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
        lines = text.splitlines(keepends=True)
        if lines and lines[0].strip() == "---":
            end_index = next((idx for idx in range(1, len(lines)) if lines[idx].strip() == "---"), None)
            if end_index is not None:
                return "".join(lines[end_index + 1:]).strip()
        return text.strip()
