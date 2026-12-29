r"""本地全量回放：把历史对话表按原始时间重放进 V2 后端并记录全过程。

本脚本在当前进程内托管独立的 V2 ASGI 应用与隔离数据目录，不碰日常使用的
`memory_record/database`。执行时仅将历史时间注入对话消息、召回提示词、
回复当前时间、留存冷却与记忆元数据，任务租约、退避重试与日志仍沿用墙钟时间。

产物默认写入 `backend_v2/var/replay-out`，报告渲染与就绪统计由
`scripts/replay_report.py` 负责，并排对比由 `scripts/replay_compare.py` 负责。

用法（在 `backend_v2/` 下）：
    python scripts\replay_eval.py --xlsx ..\backend\var\messages.xlsx --data-root var\replay-smoke\db --output var\replay-smoke\out --limit 1
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from contextlib import ExitStack, closing
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import httpx
import openpyxl
from dotenv import dotenv_values

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts.replay_report import DEFAULT_DATABASE_NAME, TranscriptWriter, write_readiness_report  # noqa: E402
from shared.time import BackendTime  # noqa: E402

API_PREFIX = "/api/v1"
REPLY_TIMEOUT_SECONDS = 180.0
REPLY_POLL_SECONDS = 0.5
# 单轮回复把自动重试耗尽后，允许再手动触发重试的次数。
REPLY_MANUAL_RETRIES = 2
SEAL_TIMEOUT_SECONDS = 180.0
SEAL_POLL_SECONDS = 1.5
MEMORY_WAIT_POLL_SECONDS = 2.0
# 无待办任务后额外静默确认的秒数，避免事件刚落库、主题登记协程尚未被唤醒就提前放行。
MEMORY_SETTLE_GRACE_SECONDS = 3.0


@dataclass(slots=True)
class Message:
    """源表里的一条历史消息。"""

    role: str
    content: str
    created_at: datetime


@dataclass(slots=True)
class Segment:
    """一段历史会话：按源表 `session_id` 分组的一段连续对话。"""

    session_id: int
    messages: list[Message] = field(default_factory=list)

    def turns(self) -> list[tuple[Message, datetime | None]]:
        """逐条整理用户发言，并为紧随其后的首条角色回复保留原始时间。

        Returns:
            `(用户消息, 原回复时间或 None)` 列表。
        """
        pairs: list[tuple[Message, datetime | None]] = []
        for message in self.messages:
            if message.role == "user":
                pairs.append((message, None))
            elif message.role in ("character", "assistant") and pairs and pairs[-1][1] is None:
                pairs[-1] = (pairs[-1][0], message.created_at)
        return pairs


@dataclass(slots=True)
class TurnResult:
    """一轮回放的历史时点与实际生成产物。"""

    turn_id: str
    moment: datetime
    query: str
    reply: str
    audit: dict | None
    seconds: float
    memory_text: str = ""
    reply_at: datetime | None = None


@dataclass(slots=True)
class ReplayOptions:
    """命令行解析后的回放配置。"""

    xlsx: Path | None
    data_root: Path
    character: str
    api: str
    output: Path
    limit: int
    skip: int
    resume: bool
    report_only: bool = False
    compare_with: Path | None = None
    label: str = ""
    wait_memory_timeout: float = 300.0
    max_turns_per_segment: int = 0
    env_file: Path | None = None

    @classmethod
    def parse(cls) -> "ReplayOptions":
        """解析命令行参数并校验必填项。

        Returns:
            校验后的 `ReplayOptions` 实例。
        """
        parser = argparse.ArgumentParser(description="把旧对话按原始时间重放进 V2 后端")
        parser.add_argument("--xlsx", type=Path, help="旧桌宠导出的 messages.xlsx")
        parser.add_argument("--data-root", type=Path, required=True, help="独立的 V2 回放数据目录")
        parser.add_argument(
            "--character",
            default="char_ae0eda80",
            help="回放使用的角色 ID 或角色名（自动从 resources/characters 登记进隔离库）",
        )
        parser.add_argument("--api", default="http://127.0.0.1:8766", help="进程内 ASGI 客户端的基准 URL")
        parser.add_argument(
            "--output",
            type=Path,
            default=BACKEND_ROOT / "var" / "replay-out",
            help="回放产物目录，默认放在 backend_v2/var/replay-out",
        )
        parser.add_argument("--limit", type=int, default=0, help="最多回放的段数，0 表示跑到结尾")
        parser.add_argument("--skip", type=int, default=0, help="跳过前 N 段，用于分批接力或冒烟")
        parser.add_argument("--resume", action="store_true", help="接着上次的回放库和产物继续跑")
        parser.add_argument("--report-only", action="store_true", help="仅从已有回放库重算就绪指标")
        parser.add_argument(
            "--compare-with",
            type=Path,
            default=None,
            help="对照组产物目录；提供时每轮同步更新 compare.html",
        )
        parser.add_argument("--label", default="", help="本次回放在对比页里的展示名")
        parser.add_argument(
            "--wait-memory-timeout",
            type=float,
            default=300.0,
            help="每段封存后等待四条记忆链完成的最长秒数（默认 300）",
        )
        parser.add_argument(
            "--max-turns-per-segment",
            type=int,
            default=0,
            help="每段最多回放的前 N 轮（0 表示不截断，仅建议用于快速冒烟）",
        )
        parser.add_argument(
            "--env-file",
            type=Path,
            default=None,
            help="额外的模型覆盖配置（如 scripts/gemma-local.env），仅作用于本次回放进程，不改 .env",
        )
        arguments = parser.parse_args()
        if arguments.xlsx is None and not arguments.report_only:
            parser.error("重放需要 --xlsx；只重算指标时请使用 --report-only")
        return cls(
            xlsx=arguments.xlsx,
            data_root=arguments.data_root,
            character=arguments.character,
            api=arguments.api,
            output=arguments.output,
            limit=arguments.limit,
            skip=arguments.skip,
            resume=arguments.resume,
            report_only=arguments.report_only,
            compare_with=arguments.compare_with,
            label=arguments.label,
            wait_memory_timeout=arguments.wait_memory_timeout,
            max_turns_per_segment=arguments.max_turns_per_segment,
            env_file=arguments.env_file,
        )


class SpreadsheetReader:
    """把历史对话表读取为按 `session_id` 分组、按时间排序的对话段列表。"""

    def __init__(self, path: Path) -> None:
        """保存历史对话表格路径。

        Args:
            path: `messages.xlsx` 路径。
        """
        self._path = path

    def segments(self) -> list[Segment]:
        """读取 `messages` 工作表并按原始时间顺序组织对话段。

        Returns:
            按源段号升序排列的 `Segment` 列表。
        """
        workbook = openpyxl.load_workbook(self._path, read_only=True, data_only=True)
        try:
            sheet = workbook["messages"] if "messages" in workbook.sheetnames else workbook[workbook.sheetnames[0]]
            all_rows = [row for row in sheet.iter_rows(values_only=True) if any(cell is not None for cell in row)]
        finally:
            workbook.close()
        if not all_rows:
            return []

        header = [str(cell).strip() if cell is not None else "" for cell in all_rows[0]]
        column_index = {name: idx for idx, name in enumerate(header)}
        session_col = column_index.get("session_id", 1)
        role_col = column_index.get("role", 2)
        content_col = column_index.get("content", 3)
        created_col = column_index.get("created_at", 4)

        grouped: dict[int, list[Message]] = {}
        for row in all_rows[1:]:
            content = str(row[content_col] or "").strip()
            if not content:
                continue
            grouped.setdefault(int(row[session_col]), []).append(
                Message(
                    role=str(row[role_col]).strip(),
                    content=content,
                    created_at=self._parse_timestamp(row[created_col]),
                )
            )
        return [
            Segment(session_id, sorted(items, key=lambda item: item.created_at))
            for session_id, items in sorted(grouped.items())
        ]

    @staticmethod
    def _parse_timestamp(raw_value: object) -> datetime:
        """解析单元格里的墙钟时间，同时兼容 `datetime` 对象与常见字符串格式。"""
        if isinstance(raw_value, datetime):
            return raw_value
        text = str(raw_value).strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return datetime.fromisoformat(text)


def historical_time(moment: datetime) -> datetime:
    """用后端本机时区解释源表时间，保留原始历史日志的日历日期。

    Args:
        moment: 源表读取出的时间（无时区时按本机时区解释）。

    Returns:
        带后端本机时区的 `datetime`。
    """
    return moment.astimezone()


def with_summary_time(payload: dict, user_at: datetime) -> dict:
    """为独立总结模型补充历史当前时间锚点与相对日期说明。

    Args:
        payload: `RecallSummaryInputProcessor.build_summary_payload()` 的原始载荷。
        user_at: 本轮用户发言的历史时间。

    Returns:
        附加 `NOW`、`BACKEND_LOCAL_DATE` 和 `DATE_GUIDANCE` 的新载荷字典。
    """
    local_moment = BackendTime.local(user_at)
    return {
        **payload,
        "NOW": local_moment.isoformat(),
        "BACKEND_LOCAL_DATE": local_moment.date().isoformat(),
        "DATE_GUIDANCE": (
            "本轮当前时间以 NOW 为准。当前与过去对话里的相对日期以各自发言时间解释。"
            "已知的发生日期照实保留，日期不明确时不要补一个日期。"
        ),
    }


class ReplayTime:
    """仅在独立回放进程中为 V2 业务记录、模型材料和留存时钟注入历史时间。

    不修改任务租约、重试退避、搜索截止时钟与运行日志的时间轴，
    确保后台调度与延迟观测保持真实墙钟语义。
    """

    def __init__(self, first_at: datetime, reply_times: dict[str, datetime | None]) -> None:
        """用初始历史进度与请求原回复时间映射初始化回放时钟。

        Args:
            first_at: 续跑进度或首轮用户发言的历史时间。
            reply_times: `request_id -> 原回复历史时间或 None` 映射。
        """
        self.progress = first_at
        self.reply_times = reply_times
        self.recall_durations: dict[tuple[str, int], float] = {}
        self._reply_at: ContextVar[datetime | None] = ContextVar("v2_replay_reply_at", default=None)
        self._recall_user_at: ContextVar[datetime | None] = ContextVar("v2_replay_recall_user_at", default=None)

    def install(self, stack: ExitStack) -> None:
        """向退出栈注册时间注入补丁与 SQLAlchemy 写入钩子，退出时自动还原。

        Args:
            stack: 覆盖独立回放应用生命周期的退出栈。
        """
        from sqlalchemy import event, inspect, select
        from sqlalchemy.orm import Session

        from features.conversation.reply_job_store_sqlite import SQLiteReplyJobStore
        from features.conversation.store.orm_models import (
            ConversationEventRow,
            ConversationRow,
            MessageRow,
            TurnRow,
            WindowRow,
        )
        from features.memory.memory_retention_service import MemoryRetentionService
        from features.memory.store.orm_models import (
            MemoryDailyRow,
            MemoryDocumentVersionRow,
            MemoryEventCardRow,
            MemorySnapshotRow,
            MemoryTopicRow,
            UserProfileFactRow,
        )
        from features.recall.branches.memory.preflight_service import MemoryPreflightService
        from features.recall.input_processors.summary import RecallSummaryInputProcessor
        from features.recall.recall_progress_service import RecallProgressService
        from features.recall.recall_service import RecallService
        from features.reply.input_processor import ReplyInputProcessor

        original_build_sections = ReplyInputProcessor.build_sections
        original_preflight_prepare = MemoryPreflightService.prepare
        original_summary_payload = RecallSummaryInputProcessor.build_summary_payload
        original_recall = RecallService.recall
        original_complete_recall = RecallProgressService.complete_recall_progress
        original_adopt_reply = SQLiteReplyJobStore.adopt_reply
        original_cool_all = MemoryRetentionService.cool_all_characters
        replay = self

        def replay_build_sections(
            material,
            history,
            current_input,
            now=None,
            inherited_summary=None,
            recall_summary=None,
            **kwargs,
        ):
            """让回复提示词中的当前时间锚点跟随本轮最后一条用户消息的历史时间。"""
            user_at = (
                current_input[-1].created_at
                if current_input and current_input[-1].created_at is not None
                else None
            )
            effective_now = BackendTime.utc(user_at) if user_at is not None else now
            return original_build_sections(
                material,
                history,
                current_input,
                now=effective_now,
                inherited_summary=inherited_summary,
                recall_summary=recall_summary,
                **kwargs,
            )

        async def replay_preflight_prepare(
            service,
            *,
            context,
            recent_turn_histories=(),
            numbering=None,
            cursor_table=None,
            existing_query_record=None,
            remaining_search_seconds=None,
            now=None,
            **kwargs,
        ):
            """保留墙钟剩余搜索预算，把首屏查询与选材的当前时间锚点设为历史发言时间。"""
            wall_remaining = (
                context.remaining_search_seconds(now=now or BackendTime.now())
                if remaining_search_seconds is None
                else remaining_search_seconds
            )
            user_at = (
                context.current_input_messages[-1].created_at
                if context.current_input_messages and context.current_input_messages[-1].created_at is not None
                else None
            )
            anchored = BackendTime.utc(user_at) if user_at is not None else now
            return await original_preflight_prepare(
                service,
                context=context,
                recent_turn_histories=recent_turn_histories,
                numbering=numbering,
                cursor_table=cursor_table,
                existing_query_record=existing_query_record,
                remaining_search_seconds=wall_remaining,
                now=anchored,
                **kwargs,
            )

        def replay_summary_payload(*, context, prepared_materials, **kwargs):
            """为记忆总结模型注入历史当前时间与相对日期口径。"""
            payload = original_summary_payload(
                context=context,
                prepared_materials=prepared_materials,
                **kwargs,
            )
            user_at = (
                context.current_input_messages[-1].created_at
                if context.current_input_messages and context.current_input_messages[-1].created_at is not None
                else None
            )
            return with_summary_time(payload, user_at) if user_at is not None else payload

        async def replay_recall(service, request):
            """记录本次召回的真实墙钟耗时，并把本轮用户发言的历史时间透传给完成落库。"""
            started_at = time.monotonic()
            user_at = replay.progress
            try:
                turn_context = await service._context_input_processor._get_turn_context(
                    request.conversation_id,
                    request.turn_id,
                )
                if turn_context.current_input and turn_context.current_input[-1].created_at is not None:
                    user_at = turn_context.current_input[-1].created_at
            except Exception:
                user_at = replay.progress

            token = replay._recall_user_at.set(user_at)
            try:
                result = await original_recall(service, request)
                replay.recall_durations[(request.turn_id, request.input_version)] = (
                    time.monotonic() - started_at
                )
                return result
            finally:
                replay._recall_user_at.reset(token)

        async def replay_complete_recall(
            service,
            recall_id,
            *,
            execution_epoch,
            result_status,
            reason,
            summary_text="",
            error_type=None,
            error_message=None,
            now=None,
        ):
            """将已完成召回的 `completed_at` 写成历史时间，保证留存服务近期命中判断准确。"""
            historical_completed_at = BackendTime.utc(replay._recall_user_at.get() or replay.progress)
            return await original_complete_recall(
                service,
                recall_id,
                execution_epoch=execution_epoch,
                result_status=result_status,
                reason=reason,
                summary_text=summary_text,
                error_type=error_type,
                error_message=error_message,
                now=historical_completed_at,
            )

        async def replay_adopt_reply(store, claimed, content, pose_name, expression_name, now, turn_tokens=0):
            """根据本轮用户消息的 `request_id` 查回原回复时间，再执行采用事务。"""
            async with store._database.db_session() as session:
                row = (
                    await session.execute(
                        select(MessageRow.request_id, MessageRow.client_created_at, MessageRow.created_at)
                        .where(MessageRow.turn_id == claimed.turn_id, MessageRow.role == "user")
                        .order_by(MessageRow.message_seq.desc())
                        .limit(1)
                    )
                ).one_or_none()

            historical_reply_at = None
            if row is not None and row.request_id in replay.reply_times:
                # 源表缺失原回复时退回该条用户消息的历史时间，避免时间轴跳回真实运行日。
                historical_reply_at = (
                    replay.reply_times[row.request_id] or row.client_created_at or row.created_at
                )
            if historical_reply_at is not None:
                replay.progress = max(replay.progress, historical_reply_at)

            token = replay._reply_at.set(historical_reply_at)
            try:
                return await original_adopt_reply(
                    store, claimed, content, pose_name, expression_name, now, turn_tokens,
                )
            finally:
                replay._reply_at.reset(token)

        async def replay_cool_all(service, *, today=None):
            """后台维护轮询触发留存冷却时，默认使用当前回放历史日期而非真实今天。"""
            effective_today = today or historical_time(replay.progress).date()
            return await original_cool_all(service, today=effective_today)

        def set_business_dates(session, flush_context, instances) -> None:
            """在同一 SQLAlchemy 写事务刷盘前同步业务表与记忆表的历史时间戳。"""
            progress_utc = BackendTime.utc(replay.progress)
            reply_at = replay._reply_at.get()
            reply_utc = BackendTime.utc(reply_at) if reply_at is not None else None

            for row in tuple(session.new):
                if isinstance(row, ConversationRow):
                    row.created_at = progress_utc
                elif isinstance(row, WindowRow):
                    row.created_at = progress_utc
                elif isinstance(row, TurnRow):
                    row.created_at = progress_utc
                    row.updated_at = progress_utc
                elif (
                    isinstance(row, MessageRow)
                    and row.role == "user"
                    and row.request_id in replay.reply_times
                    and row.client_created_at is not None
                ):
                    message_utc = BackendTime.utc(row.client_created_at)
                    row.created_at = message_utc
                    turn = session.get(TurnRow, row.turn_id)
                    if turn is not None:
                        if row.message_seq == 1:
                            turn.created_at = message_utc
                        turn.updated_at = message_utc
                        if turn.turn_seq == 1 and row.message_seq == 1:
                            window = session.get(WindowRow, turn.window_id)
                            if window is not None:
                                window.created_at = message_utc
                                if window.window_seq == 1:
                                    conversation = session.get(ConversationRow, window.conversation_id)
                                    if conversation is not None:
                                        conversation.created_at = message_utc
                elif isinstance(row, MessageRow) and row.role == "character" and reply_utc is not None:
                    row.created_at = reply_utc
                elif (
                    isinstance(row, ConversationEventRow)
                    and row.kind == "reply_completed"
                    and reply_utc is not None
                ):
                    row.created_at = reply_utc
                elif isinstance(row, (MemoryDailyRow, MemoryTopicRow)):
                    row.created_at = progress_utc
                    row.updated_at = progress_utc
                    row.published_at = progress_utc
                elif isinstance(row, MemoryEventCardRow):
                    row.created_at = progress_utc
                    row.updated_at = progress_utc
                    if row.published_at is not None:
                        row.published_at = progress_utc
                elif isinstance(row, UserProfileFactRow):
                    row.created_at = progress_utc
                    row.updated_at = progress_utc
                elif isinstance(row, MemoryDocumentVersionRow):
                    row.created_at = progress_utc
                elif isinstance(row, MemorySnapshotRow) and row.memory_type != "profile":
                    row.updated_at = progress_utc

            for row in tuple(session.dirty):
                if isinstance(row, WindowRow) and row.sealed_at is not None:
                    if inspect(row).attrs.sealed_at.history.has_changes():
                        row.sealed_at = progress_utc
                elif isinstance(row, TurnRow) and row.completed_at is not None and reply_utc is not None:
                    if inspect(row).attrs.completed_at.history.has_changes():
                        row.completed_at = reply_utc
                        row.updated_at = reply_utc
                elif isinstance(row, (MemoryDailyRow, MemoryTopicRow, MemoryEventCardRow)):
                    row.updated_at = progress_utc
                    if row.published_at is not None and inspect(row).attrs.published_at.history.has_changes():
                        row.published_at = progress_utc
                elif isinstance(row, UserProfileFactRow):
                    row.updated_at = progress_utc

        for target, attribute, replacement in (
            (ReplyInputProcessor, "build_sections", staticmethod(replay_build_sections)),
            (MemoryPreflightService, "prepare", replay_preflight_prepare),
            (RecallSummaryInputProcessor, "build_summary_payload", staticmethod(replay_summary_payload)),
            (RecallService, "recall", replay_recall),
            (RecallProgressService, "complete_recall_progress", replay_complete_recall),
            (SQLiteReplyJobStore, "adopt_reply", replay_adopt_reply),
            (MemoryRetentionService, "cool_all_characters", replay_cool_all),
        ):
            stack.enter_context(patch.object(target, attribute, replacement))
        event.listen(Session, "before_flush", set_business_dates)
        stack.callback(event.remove, Session, "before_flush", set_business_dates)


class ReplayDatabase:
    """只读或轻量查询独立 V2 回放库，供流程推进、召回审计和记忆面板使用。"""

    def __init__(self, path: Path) -> None:
        """保存回放业务库路径。

        Args:
            path: 回放 `companion.db` 路径。
        """
        self._path = path

    def turn_window(self, request_id: str) -> str | None:
        """按幂等请求标识查找该轮已落库的窗口标识。"""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT t.window_id FROM turns t JOIN messages m USING (turn_id) WHERE m.request_id = ?",
                (request_id,),
            ).fetchone()
        return row[0] if row is not None else None

    def window_sealed(self, window_id: str) -> bool:
        """判断指定窗口是否已经封存。"""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT status FROM windows WHERE window_id = ?",
                (window_id,),
            ).fetchone()
        return row == ("sealed",)

    def failed_reply_job(self, turn_id: str) -> str | None:
        """查询该回合是否已有耗尽自动重试的失败回复任务。"""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT job_id FROM reply_jobs WHERE turn_id = ? AND state = 'failed' "
                "ORDER BY expected_input_version DESC LIMIT 1",
                (turn_id,),
            ).fetchone()
        return row[0] if row is not None else None

    def last_message_time(self) -> datetime | None:
        """续跑时读取回放库里最晚一条消息的历史时间。"""
        if not self._path.is_file():
            return None
        with closing(self._connect()) as connection:
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'messages'").fetchone() is None:
                return None
            value, = connection.execute("SELECT max(created_at) FROM messages").fetchone()
        return datetime.fromisoformat(value) if value else None

    def audit(
        self,
        turn_id: str,
        recall_durations: dict[tuple[str, int], float] | None = None,
    ) -> dict | None:
        """汇总本轮 V2 双路在线召回的完整审计信息。

        Args:
            turn_id: 目标回合标识。
            recall_durations: 内存记录的 `(turn_id, input_version) -> 墙钟秒数` 映射。

        Returns:
            同时兼容 `replay_compare.py` 和 `replay.html` 的召回审计字典；无记录时返回 None。
        """
        with closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            progress = connection.execute(
                """
                SELECT recall_id, input_version, run_status, stage, snapshot_version,
                       result_status, reason, summary_text, error_type, error_message
                FROM turn_recall_progress
                WHERE turn_id = ?
                ORDER BY input_version DESC
                LIMIT 1
                """,
                (turn_id,),
            ).fetchone()
            if progress is None:
                return None

            recall_id = progress["recall_id"]
            branch_rows = connection.execute(
                """
                SELECT branch, stage, progress_json, degraded, error_type, error_message
                FROM recall_branch_progress
                WHERE recall_id = ?
                """,
                (recall_id,),
            ).fetchall()
            step_rows = connection.execute(
                """
                SELECT branch, step_index, assistant_output_json, tool_executions_json
                FROM recall_steps
                WHERE recall_id = ?
                ORDER BY branch, step_index
                """,
                (recall_id,),
            ).fetchall()

        steps_by_branch: dict[str, list[dict]] = {"memory": [], "user_profile": []}
        for step_row in step_rows:
            assistant_output = json.loads(step_row["assistant_output_json"] or "{}")
            tool_executions = json.loads(step_row["tool_executions_json"] or "[]")
            steps_by_branch.setdefault(step_row["branch"], []).append({
                "step_index": step_row["step_index"],
                "assistant_text": assistant_output.get("assistant_text", ""),
                "submission_only": bool(assistant_output.get("submission_only", False)),
                "tool_executions": tool_executions,
            })

        query_record = None
        selected_memories: list[dict] = []
        selected_profiles: list[dict] = []
        source_refs: list[dict] = []
        branches_summary: dict[str, dict] = {}

        for branch_row in branch_rows:
            branch_name = branch_row["branch"]
            payload = json.loads(branch_row["progress_json"] or "{}")
            final_selection = payload.get("final_selection") or {}
            branches_summary[branch_name] = {
                "stage": branch_row["stage"],
                "reason": final_selection.get("reason"),
                "degraded": bool(branch_row["degraded"]),
                "error_type": branch_row["error_type"],
                "error_message": branch_row["error_message"],
                "unresolved": final_selection.get("unresolved") or [],
                "next_turn_hint": final_selection.get("next_turn_hint") or "",
            }

            if branch_name == "memory":
                query_record = payload.get("query_record")
                numbering_map = {
                    item.get("item_id", item.get("id")): item
                    for item in (payload.get("numbering") or [])
                    if isinstance(item, dict)
                }
                for item in final_selection.get("selected") or []:
                    resolved = numbering_map.get(item.get("id")) or {}
                    record = {
                        "id": item.get("id"),
                        "kind": item.get("kind") or resolved.get("kind"),
                        "document_id": resolved.get("document_id"),
                        "title": resolved.get("title"),
                        "acquire_date": resolved.get("acquire_date"),
                        "reason": item.get("reason"),
                        "include_daily": item.get("include_daily"),
                    }
                    selected_memories.append(record)
                    source_refs.append({
                        "kind": record["kind"],
                        "id": record["document_id"] or record["id"],
                    })
            elif branch_name == "user_profile":
                numbering_map = {
                    item.get("item_id", item.get("id")): item
                    for item in (payload.get("numbering") or [])
                    if isinstance(item, dict)
                }
                for item in final_selection.get("selected") or []:
                    resolved = numbering_map.get(item.get("id")) or {}
                    record = {
                        "id": item.get("id"),
                        "fact_id": resolved.get("fact_id"),
                        "category": resolved.get("category"),
                        "name": resolved.get("name"),
                        "reason": item.get("reason"),
                    }
                    selected_profiles.append(record)
                    source_refs.append({
                        "kind": "profile",
                        "id": record["fact_id"] or record["id"],
                    })

        duration_key = (turn_id, int(progress["input_version"]))
        total_seconds = (recall_durations or {}).get(duration_key, 0.0)
        return {
            "recall_id": recall_id,
            "status": progress["result_status"] or progress["run_status"],
            "reason_code": progress["reason"] or "",
            "snapshot_version": progress["snapshot_version"],
            "total_seconds": round(float(total_seconds), 3),
            "selected_count": len(selected_memories) + len(selected_profiles),
            "source_refs": source_refs,
            "query_record": query_record,
            "selected_memories": selected_memories,
            "selected_profiles": selected_profiles,
            "branches": branches_summary,
            "memory_steps": steps_by_branch.get("memory", []),
            "profile_steps": steps_by_branch.get("user_profile", []),
            "error_type": progress["error_type"],
            "error_message": progress["error_message"],
        }

    def memory_text(self, turn_id: str) -> str:
        """读取本轮真正注入回复提示词的召回记忆总结正文。"""
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT result_status, summary_text FROM turn_recall_progress
                WHERE turn_id = ?
                ORDER BY input_version DESC
                LIMIT 1
                """,
                (turn_id,),
            ).fetchone()
        if row is None or row[0] != "ready" or not row[1]:
            return ""
        return str(row[1])

    def memories(self) -> list[dict]:
        """读取已发布的日记、事件卡、主题和用户画像正文，供回放页面展示。"""
        items: list[dict] = []
        with closing(self._connect()) as connection:
            for memory_date, title, doc_json in connection.execute("""
                SELECT d.memory_date, d.title, v.document_json
                FROM memory_dailies d
                JOIN memory_document_versions v
                  ON v.document_id = d.document_id AND v.revision = d.current_revision
                ORDER BY d.memory_date
            """):
                items.append({
                    "kind": "daily",
                    "label": str(memory_date),
                    "title": title,
                    "doc": json.loads(doc_json),
                })

            for acquire_date, name, state, pool, doc_json in connection.execute("""
                SELECT e.acquire_date, e.name, e.state, e.pool, v.document_json
                FROM memory_event_cards e
                JOIN memory_document_versions v
                  ON v.document_id = e.card_id AND v.revision = e.current_revision
                WHERE e.state != 'discarded'
                ORDER BY e.acquire_date, e.created_at
            """):
                items.append({
                    "kind": "event",
                    "label": str(acquire_date or "未定日"),
                    "title": name,
                    "meta": f"{state}/{pool}",
                    "doc": json.loads(doc_json),
                })

            for name, pool, doc_json in connection.execute("""
                SELECT t.name, t.pool, v.document_json
                FROM memory_topics t
                JOIN memory_document_versions v
                  ON v.document_id = t.topic_id AND v.revision = t.current_revision
                ORDER BY t.published_at
            """):
                items.append({
                    "kind": "topic",
                    "label": "主题",
                    "title": name,
                    "meta": pool,
                    "doc": json.loads(doc_json),
                })

            for category, name, doc_json in connection.execute("""
                SELECT p.category, p.name, v.document_json
                FROM user_profile_facts p
                JOIN memory_document_versions v
                  ON v.document_id = p.fact_id AND v.revision = p.current_revision
                WHERE p.status = 'active'
                ORDER BY p.category, p.acquired_at
            """):
                items.append({
                    "kind": "profile",
                    "label": TranscriptWriter.PROFILE_CATEGORY_LABELS.get(category, category),
                    "title": name,
                    "doc": json.loads(doc_json),
                })
        return items

    def pending_memory_work(self) -> tuple[int, int, int]:
        """统计尚未收尾的封存交付事件、在途记忆任务和待结算事件增量。

        Returns:
            `(未确认封存事件数, 非终态记忆任务数, 待结算事件增量数)`。
        """
        with closing(self._connect()) as connection:
            unacked_events, = connection.execute(
                "SELECT count(*) FROM window_sealed_events WHERE acknowledged_at IS NULL"
            ).fetchone()
            active_jobs, = connection.execute(
                "SELECT count(*) FROM memory_jobs WHERE state NOT IN ('done', 'obsolete', 'failed', 'cancelled')"
            ).fetchone()
            pending_deltas, = connection.execute(
                "SELECT count(*) FROM memory_event_deltas WHERE settlement_state = 'pending'"
            ).fetchone()
        return int(unacked_events), int(active_jobs), int(pending_deltas)

    def counts(self) -> dict[str, int]:
        """统计各类正式记忆数量以及已切分出多段的主题数。"""
        with closing(self._connect()) as connection:
            daily_count, = connection.execute("SELECT count(*) FROM memory_dailies").fetchone()
            event_count, = connection.execute(
                "SELECT count(*) FROM memory_event_cards WHERE state != 'discarded'"
            ).fetchone()
            cold_event_count, = connection.execute(
                "SELECT count(*) FROM memory_event_cards WHERE state != 'discarded' AND pool = 'cold'"
            ).fetchone()
            topic_rows = connection.execute("""
                SELECT v.document_json
                FROM memory_topics t
                JOIN memory_document_versions v
                  ON v.document_id = t.topic_id AND v.revision = t.current_revision
            """).fetchall()
            split_topic_count = sum(
                1 for (doc_json,) in topic_rows
                if len((json.loads(doc_json).get("segments") or ())) > 1
            )
            profile_count, = connection.execute(
                "SELECT count(*) FROM user_profile_facts WHERE status = 'active'"
            ).fetchone()
        return {
            "daily": int(daily_count),
            "event": int(event_count),
            "cold_event": int(cold_event_count),
            "topic": len(topic_rows),
            "split_topic": split_topic_count,
            "profile": int(profile_count),
        }

    def _connect(self) -> sqlite3.Connection:
        """打开带忙等待超时的 SQLite 连接。"""
        connection = sqlite3.connect(self._path, timeout=30)
        connection.execute("PRAGMA busy_timeout=30000")
        return connection


class ChatApi:
    """封装回放主循环需要调用的 V2 HTTP 接口。"""

    def __init__(self, client: httpx.AsyncClient, character_id: str) -> None:
        """保存进程内 HTTP 客户端与回放角色标识。"""
        self._client = client
        self._character_id = character_id

    async def open_conversation(self) -> str:
        """按角色获取或创建在用的对话，返回 `conversation_id`。"""
        response = await self._client.post(
            f"{API_PREFIX}/conversations",
            json={"character_id": self._character_id},
        )
        response.raise_for_status()
        return response.json()["conversation_id"]

    async def conversation(self, conversation_id: str) -> dict:
        """读取对话概览（包含 `current_window_id` 与 `sealed_at`）。"""
        response = await self._client.get(f"{API_PREFIX}/conversations/{conversation_id}")
        response.raise_for_status()
        return response.json()

    async def send(
        self,
        conversation_id: str,
        content: str,
        request_id: str,
        user_at: datetime,
    ) -> dict:
        """提交一条带原始历史时间与稳定幂等键的用户消息。"""
        response = await self._client.post(
            f"{API_PREFIX}/conversations/{conversation_id}/messages",
            json={
                "request_id": request_id,
                "content": content,
                "client_created_at": user_at.isoformat(),
                "character_id": self._character_id,
            },
        )
        response.raise_for_status()
        return response.json()

    async def messages(self, conversation_id: str, limit: int = 20) -> list[dict]:
        """读取对话最近一页消息。"""
        response = await self._client.get(
            f"{API_PREFIX}/conversations/{conversation_id}/messages",
            params={"limit": limit},
        )
        response.raise_for_status()
        return response.json()["items"]

    async def retry_reply(self, conversation_id: str) -> dict:
        """把当前回合里失败的回复放回待领，语义与前端重试按钮一致。"""
        response = await self._client.post(f"{API_PREFIX}/conversations/{conversation_id}/retry")
        response.raise_for_status()
        return response.json()

    async def request_seal(self, conversation_id: str, request_id: str) -> dict:
        """发起窗口级手动封存（`target='window'`）。"""
        response = await self._client.post(
            f"{API_PREFIX}/conversations/{conversation_id}/seal",
            json={"request_id": request_id, "target": "window"},
        )
        response.raise_for_status()
        return response.json()

    async def read_seal(self, conversation_id: str) -> dict | None:
        """查询该对话最近一次封存请求的当前状态。"""
        response = await self._client.get(f"{API_PREFIX}/conversations/{conversation_id}/seal")
        response.raise_for_status()
        return response.json()["seal"]


class ReplayRunner:
    """按原始历史时点逐轮发送消息、推进留存冷却、段末封存并等待记忆链完成。"""

    def __init__(
        self,
        api: ChatApi,
        database: ReplayDatabase,
        writer: TranscriptWriter,
        replay_time: ReplayTime,
        source_id: str,
        *,
        character_id: str,
        run_retention,
        wake_memory_workers,
        conversation_file: Path | None = None,
        wait_memory_timeout: float = 300.0,
        max_turns_per_segment: int = 0,
    ) -> None:
        """绑定 HTTP 接口、回放库、报告器、时钟、留存回调与会话状态。"""
        self._api = api
        self._database = database
        self._writer = writer
        self._time = replay_time
        self._source_id = source_id
        self._character_id = character_id
        self._run_retention = run_retention
        self._wake_memory_workers = wake_memory_workers
        self._wait_memory_timeout = wait_memory_timeout
        self._max_turns_per_segment = max_turns_per_segment
        self._retention_date: date | None = None
        self._conversation_file = conversation_file
        self._conversation_id: str | None = (
            conversation_file.read_text(encoding="utf-8").strip()
            if conversation_file is not None and conversation_file.exists()
            else None
        )

    async def run(self, segments: list[Segment]) -> None:
        """按顺序回放所有目标对话段。"""
        for index, segment in enumerate(segments, start=1):
            await self._replay_segment(segment, index, len(segments))

    @staticmethod
    def request_id(source_id: str, segment: int, position: int) -> str:
        """生成跨进程复用的稳定消息幂等键。"""
        return f"replay-{source_id[:24]}-{segment}-{position}"

    @staticmethod
    def seal_request_id(source_id: str, segment: int) -> str:
        """生成每段封存请求的稳定幂等键。"""
        return f"seal-{source_id[:24]}-{segment}"

    async def _replay_segment(self, segment: Segment, index: int, total: int) -> None:
        """回放一个非空对话段，段末发起窗口封存并等待四条记忆链落库。"""
        turns = segment.turns()
        if self._max_turns_per_segment > 0:
            turns = turns[: self._max_turns_per_segment]
        if not turns:
            return

        # 1. 续跑时校验已完成前缀与源表一致；若整段已完成且窗口已封存，只需等记忆收尾。
        completed = self._writer.completed(segment.session_id)
        expected = [(historical_time(message.created_at), message.content) for message, _ in turns]
        if completed != expected[: len(completed)]:
            raise ValueError(f"段 {segment.session_id} 的已完成前缀和源表不一致")

        last_request = self.request_id(self._source_id, segment.session_id, len(turns))
        last_window = self._database.turn_window(last_request)
        if len(completed) == len(turns) and last_window and self._database.window_sealed(last_window):
            await self._wait_memory()
            return

        # 2. 获取复用的在用对话，逐轮推进历史时间、跨日冷却与回复生成。
        conversation_id = await self._ensure_conversation()
        started_at = asyncio.get_running_loop().time()
        cooled_total = 0

        for position, (message, original_reply_at) in enumerate(turns, start=1):
            if position <= len(completed):
                continue
            moment = historical_time(message.created_at)
            self._time.progress = moment
            if moment.date() != self._retention_date:
                cooled_total += await self._run_retention(self._character_id, today=moment.date())
                self._retention_date = moment.date()
            await self._replay_turn(
                conversation_id, segment, message, original_reply_at, position, len(turns),
            )

        # 3. 段末把历史进度推进到本段末条时间，发起窗口封存并等待摘要换窗与记忆生产完成。
        self._time.progress = historical_time(turns[-1][1] or turns[-1][0].created_at)
        window_id = self._database.turn_window(last_request)
        already_sealed = bool(window_id and self._database.window_sealed(window_id))
        sealed = already_sealed or await self._seal_window(conversation_id, segment.session_id)
        if sealed:
            self._wake_memory_workers()
        waited_seconds = await self._wait_memory()
        elapsed_seconds = asyncio.get_running_loop().time() - started_at
        print(
            f"[{index}/{total}] 段 {segment.session_id}: {len(turns)} 轮，"
            f"降冷 {cooled_total} 条，封存 {'完成' if sealed else '未完成'}，"
            f"等记忆 {waited_seconds:.0f}s，合计 {elapsed_seconds:.0f}s",
            flush=True,
        )

    async def _ensure_conversation(self) -> str:
        """首次进入或已有对话已归档时调用公开入口获取在用对话，并持久化其标识。"""
        if self._conversation_id is not None:
            detail = await self._api.conversation(self._conversation_id)
            if detail.get("sealed_at") is None:
                return self._conversation_id
        conversation_id = await self._api.open_conversation()
        self._conversation_id = conversation_id
        if self._conversation_file is not None:
            self._conversation_file.write_text(conversation_id, encoding="utf-8")
        return conversation_id

    async def _send_with_retry(
        self,
        conversation_id: str,
        content: str,
        request_id: str,
        user_at: datetime,
    ) -> dict:
        """窗口交接或封存刚收尾时若偶发 409，短退避重试几次。"""
        for attempt in range(5):
            try:
                return await self._api.send(conversation_id, content, request_id, user_at)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 409 or attempt == 4:
                    raise
                await asyncio.sleep(3)
        raise RuntimeError("发送消息重试循环异常退出")

    async def _replay_turn(
        self,
        conversation_id: str,
        segment: Segment,
        message: Message,
        original_reply_at: datetime | None,
        position: int,
        total: int,
    ) -> TurnResult:
        """发送单轮消息、等待角色回复、记录审计与记忆注入并立即落盘。"""
        moment = historical_time(message.created_at)
        reply_at = historical_time(original_reply_at) if original_reply_at is not None else None
        request_id = self.request_id(self._source_id, segment.session_id, position)
        started_at = asyncio.get_running_loop().time()

        accepted = await self._send_with_retry(conversation_id, message.content, request_id, moment)
        turn_id = accepted["turn_id"]
        reply = await self._wait_reply(conversation_id, turn_id)
        seconds = asyncio.get_running_loop().time() - started_at

        audit = self._database.audit(turn_id, self._time.recall_durations)
        memory_text = self._database.memory_text(turn_id)
        result = TurnResult(
            turn_id=turn_id,
            moment=moment,
            query=message.content,
            reply=reply,
            audit=audit,
            seconds=seconds,
            memory_text=memory_text,
            reply_at=reply_at,
        )
        self._writer.turn(
            segment.session_id,
            moment,
            message.content,
            reply,
            audit,
            seconds,
            memory_text,
            reply_at=reply_at,
        )
        recall_tag = ""
        if audit:
            recall_tag = f" [召回:{audit.get('status')}/{audit.get('reason_code')} {audit.get('selected_count', 0)}条]"
        print(f"    段 {segment.session_id} {position}/{total} {seconds:.1f}s{recall_tag}", flush=True)
        return result

    async def _wait_reply(self, conversation_id: str, turn_id: str) -> str:
        """轮询等待本轮角色回复；若后台任务进入失败终态则立即触发有限次手动重试。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + REPLY_TIMEOUT_SECONDS
        manual_retries = 0

        while True:
            while loop.time() < deadline:
                await asyncio.sleep(REPLY_POLL_SECONDS)
                for item in await self._api.messages(conversation_id):
                    if item["turn_id"] == turn_id and item["role"] == "character":
                        return item["content"]
                # 发现回复任务已经耗尽自动重试并落为 failed，无需死等到超时。
                failed_job = self._database.failed_reply_job(turn_id)
                if failed_job is not None:
                    if manual_retries >= REPLY_MANUAL_RETRIES:
                        raise TimeoutError(f"回复任务持续失败：turn={turn_id}, job={failed_job}")
                    manual_retries += 1
                    print(f"    ! 回复生成失败，触发手动重试（第 {manual_retries} 次）：{failed_job}", flush=True)
                    await self._api.retry_reply(conversation_id)
                    deadline = loop.time() + REPLY_TIMEOUT_SECONDS
                    break
            else:
                failed_job = self._database.failed_reply_job(turn_id)
                if failed_job is None or manual_retries >= REPLY_MANUAL_RETRIES:
                    raise TimeoutError(f"等待回复超时：turn={turn_id}")
                manual_retries += 1
                print(f"    ! 回复超时且任务失败，触发手动重试（第 {manual_retries} 次）：{failed_job}", flush=True)
                await self._api.retry_reply(conversation_id)
                deadline = loop.time() + REPLY_TIMEOUT_SECONDS

    async def _seal_window(self, conversation_id: str, segment_id: int) -> bool:
        """向 V2 发起窗口级手动封存，并轮询等待交接摘要完成换窗。"""
        seal_id = self.seal_request_id(self._source_id, segment_id)
        try:
            seal_state = await self._api.request_seal(conversation_id, seal_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 409:
                print(f"  ! 段 {segment_id} 封存被拒绝（409）：{exc.response.text[:120]}", flush=True)
                return False
            raise

        if seal_state["state"] == "done":
            return True
        if seal_state["state"] == "cancelled":
            print(f"  ! 段 {segment_id} 封存已取消（摘要可能失败）", flush=True)
            return False

        loop = asyncio.get_running_loop()
        deadline = loop.time() + SEAL_TIMEOUT_SECONDS
        while loop.time() < deadline:
            await asyncio.sleep(SEAL_POLL_SECONDS)
            latest = await self._api.read_seal(conversation_id)
            if latest is None or latest["request_id"] != seal_id:
                continue
            if latest["state"] == "done":
                return True
            if latest["state"] == "cancelled":
                print(f"  ! 段 {segment_id} 手动封存因摘要失败自动解除，继续下一段", flush=True)
                return False
        print(f"  ! 段 {segment_id} 等待窗口封存超时（{SEAL_TIMEOUT_SECONDS:.0f}s）", flush=True)
        return False

    async def _wait_memory(self) -> float:
        """等待未确认封存事件、记忆生产任务与主题增量结算全部稳定收尾。"""
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        idle_since: float | None = None
        stuck_delta_since: float | None = None

        while loop.time() - started_at < self._wait_memory_timeout:
            unacked, active_jobs, pending_deltas = self._database.pending_memory_work()
            if unacked == 0 and active_jobs == 0:
                if pending_deltas == 0:
                    stuck_delta_since = None
                    if idle_since is None:
                        idle_since = loop.time()
                    elif loop.time() - idle_since >= MEMORY_SETTLE_GRACE_SECONDS:
                        break
                else:
                    # 事件卡刚发布时主题任务可能尚未登记，先主动唤醒再观察；
                    # 若长时间无新任务产生（例如前序主题任务已永久失败阻塞），则不死等满超时。
                    idle_since = None
                    if stuck_delta_since is None:
                        stuck_delta_since = loop.time()
                        self._wake_memory_workers()
                    elif loop.time() - stuck_delta_since >= 12.0:
                        break
            else:
                idle_since = None
                stuck_delta_since = None
                if unacked > 0:
                    self._wake_memory_workers()
            await asyncio.sleep(MEMORY_WAIT_POLL_SECONDS)
        return loop.time() - started_at


async def ensure_character_registered(container, selector: str) -> str:
    """确保目标角色已登记进独立回放库，且不改动 `resources/characters` 下的原文件。

    Args:
        container: 已启动的 V2 `ApplicationContainer`。
        selector: 角色 ID、目录名或角色名（如 `char_ae0eda80` 或 `deepseek`）。

    Returns:
        最终登记在隔离库中的 `character_id`。

    Raises:
        ValueError: 找不到匹配的角色包，或角色包校验不通过。
    """
    from contracts.character import Character
    from features.character import CharacterService
    from shared.errors import NotFoundError

    service: CharacterService = container.character_service
    try:
        existing = await service.get_character(selector)
        return existing.character_id
    except NotFoundError:
        pass

    by_name = await service.find_character_by_name(selector)
    if by_name is not None:
        return by_name.character_id

    characters_root: Path = container.settings.characters_path
    if not characters_root.is_dir():
        raise ValueError(f"角色资源目录不存在：{characters_root}")

    matched_dir: Path | None = None
    matched_manifest: dict | None = None
    for candidate_dir in sorted(characters_root.iterdir()):
        manifest_file = candidate_dir / "manifest.json"
        if not candidate_dir.is_dir() or not manifest_file.is_file():
            continue
        manifest_data = json.loads(manifest_file.read_text(encoding="utf-8-sig"))
        manifest_id = str(manifest_data.get("character_id") or "").strip()
        manifest_name = str(manifest_data.get("name") or "").strip()
        if selector in (candidate_dir.name, manifest_id, manifest_name):
            matched_dir = candidate_dir
            matched_manifest = manifest_data
            break

    if matched_dir is None or matched_manifest is None:
        raise ValueError(f"在 {characters_root} 下找不到角色 '{selector}'")

    report = CharacterService.validate_package(matched_dir)
    if not report.ok:
        codes = "、".join(sorted({issue.code for issue in report.errors}))
        raise ValueError(f"角色包 {matched_dir} 校验失败：{codes}")

    character_id = str(matched_manifest.get("character_id") or matched_dir.name).strip()
    character = Character(
        character_id=character_id,
        name=str(matched_manifest["name"]).strip(),
        user_appellation=str(matched_manifest.get("user_appellation") or "").strip(),
        resource_path=matched_dir.name,
    )
    await service._store.create_character(character, BackendTime.now())
    print(f"已在回放库登记角色：{character.character_id}（{character.name}，目录 {matched_dir.name}）", flush=True)
    return character.character_id


class Replay:
    """装配独立 V2 后端、验证续跑清单并驱动完整回放流程。"""

    def __init__(self, options: ReplayOptions) -> None:
        """保存本次回放配置。"""
        self._options = options

    async def run(self) -> int:
        """启动隔离 V2 应用，按原始时间轴运行回放并输出全套产物与就绪报告。"""
        source_path = self._options.xlsx
        if source_path is None:
            raise ValueError("重放需要 --xlsx 源表路径")
        if not source_path.is_file():
            raise FileNotFoundError(f"找不到历史对话表：{source_path}")

        all_segments = SpreadsheetReader(source_path).segments()
        segments = all_segments[self._options.skip :]
        if self._options.limit:
            segments = segments[: self._options.limit]

        source_turns = [
            (segment.session_id, index, message, reply_at)
            for segment in all_segments
            for index, (message, reply_at) in enumerate(segment.turns(), start=1)
        ]
        if not segments or not source_turns:
            print("没有可回放的对话段", file=sys.stderr)
            return 1

        from features.memory.domain.topic.segmentation import MAX_SEGMENT_BLOCKS

        source_id = sha256(source_path.read_bytes()).hexdigest()
        data_root = self._options.data_root.resolve()
        output_dir = self._options.output.resolve()
        default_data_root = (BACKEND_ROOT / "memory_record" / "database").resolve()
        if data_root == default_data_root:
            raise ValueError("回放必须使用独立的数据目录，不能指向日常的 memory_record/database")

        extra_env: dict[str, str] = {}
        env_file_sha256: str | None = None
        if self._options.env_file is not None:
            env_file_path = self._options.env_file.resolve()
            if not env_file_path.is_file():
                raise FileNotFoundError(f"找不到模型覆盖配置文件：{env_file_path}")
            env_file_sha256 = sha256(env_file_path.read_bytes()).hexdigest()
            extra_env = {
                key: value
                for key, value in dotenv_values(env_file_path, encoding="utf-8-sig").items()
                if key and value is not None
            }

        output_dir.mkdir(parents=True, exist_ok=True)
        marker_path = output_dir / "replay-run.json"
        manifest = {
            "backend": "v2",
            "source_sha256": source_id,
            "data_root": str(data_root),
            "character": self._options.character,
            "timeline": "original",
            "topic_segment_max_blocks": MAX_SEGMENT_BLOCKS,
            "max_turns_per_segment": self._options.max_turns_per_segment,
            "env_file_sha256": env_file_sha256,
            "label": self._options.label or output_dir.name,
        }
        database_path = data_root / DEFAULT_DATABASE_NAME
        if self._options.resume:
            if not marker_path.is_file() or json.loads(marker_path.read_text(encoding="utf-8")) != manifest:
                raise ValueError("续跑要求源表、数据目录、角色、分段上限和回放配置完全一致")
        elif marker_path.exists() or database_path.exists() or (output_dir / "replay_turns.json").exists():
            raise ValueError("目标目录已存在旧回放数据，请使用新目录或附加 --resume 续跑")

        data_root.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        database = ReplayDatabase(database_path)
        first_moment = database.last_message_time() or historical_time(source_turns[0][2].created_at)
        reply_times = {
            ReplayRunner.request_id(source_id, segment_id, position): (
                historical_time(reply_at) if reply_at is not None else None
            )
            for segment_id, position, _, reply_at in source_turns
        }
        clock = ReplayTime(first_moment, reply_times)

        env_overrides = {
            **extra_env,
            "RNA_V2_DATA_ROOT": str(data_root),
            "RNA_V2_DB_NAME": DEFAULT_DATABASE_NAME,
            "RNA_V2_QDRANT_DIR": str(data_root / "qdrant"),
            "RNA_V2_LOG_DB_PATH": str(data_root / "logs.sqlite3"),
            "RNA_V2_MEMORY_ENABLED": "1",
            "RNA_V2_REPLY_STUB": "0",
            # 拉高窗口自动交接阈值，避免单段中途自动切窗，统一由段末手动封存触发交接与记忆生产。
            "RNA_V2_HANDOFF_WINDOW_TOKENS": "100000",
            "RNA_V2_DISPATCH_POLLING_INTERVAL": "1",
            "RNA_V2_MEMORY_POLL_SECONDS": "5",
            "RNA_V2_MEMORY_TOPIC_POLL_SECONDS": "10",
        }

        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env_overrides))
            import app.config as config_module
            import app.main as main_module
            from app.request_logging import LogDecorator
            from features.context_compaction import CompactionConfig

            replay_settings = config_module.RuntimeSettings()
            stack.enter_context(patch.object(config_module, "settings", replay_settings))
            stack.enter_context(patch.object(config_module.Settings, "_instance", replay_settings))
            stack.enter_context(patch.object(main_module, "settings", replay_settings))
            clock.install(stack)

            fastapi_app = main_module.create_app()
            logged_app = LogDecorator(fastapi_app)
            async with fastapi_app.router.lifespan_context(fastapi_app):
                container = fastapi_app.state.container
                compaction_cfg = CompactionConfig(_env_file=config_module.ENV_FILE)
                reply_cfg = container._reply_config
                memory_cfg = container._memory_config
                recall_cfg = container._recall_config
                print(
                    f"模型路由：reply={reply_cfg.model}({reply_cfg.reasoning_effort or 'off'})"
                    f" | recall_summary={reply_cfg.model}({recall_cfg.summary_reasoning_effort})"
                    f" | daily={memory_cfg.daily_llm_config().model}({memory_cfg.daily_llm_config().reasoning_effort})"
                    f" | memory={memory_cfg.generation_model}({memory_cfg.generation_reasoning_effort})"
                    f" | compaction={compaction_cfg.model}({compaction_cfg.reasoning_effort})"
                    f" | review/search={memory_cfg.review_model}({memory_cfg.review_reasoning_effort})",
                    flush=True,
                )
                character_id = await ensure_character_registered(container, self._options.character)

                def wake_memory_workers() -> None:
                    """主动唤醒窗口登记与主题登记轮询器，缩短段末等待空窗。"""
                    if container.memory_runtime is not None:
                        container.memory_runtime.notify_window_sealed()
                        if container.memory_runtime.topic_enabled:
                            container.memory_runtime.topic_registration_polling_worker().wake()

                before_counts = database.counts()
                writer = TranscriptWriter(
                    output_dir,
                    resume=self._options.resume,
                    memories=database.memories,
                    compare_with=self._options.compare_with,
                    label=self._options.label or output_dir.name,
                )
                try:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=logged_app),
                        base_url=self._options.api,
                        timeout=300.0,
                    ) as client:
                        runner = ReplayRunner(
                            ChatApi(client, character_id),
                            database,
                            writer,
                            clock,
                            source_id,
                            character_id=character_id,
                            run_retention=container.memory_retention_service.cool_character_event_cards,
                            wake_memory_workers=wake_memory_workers,
                            conversation_file=output_dir / "replay-conversation.txt",
                            wait_memory_timeout=self._options.wait_memory_timeout,
                            max_turns_per_segment=self._options.max_turns_per_segment,
                        )
                        await runner.run(segments)
                finally:
                    writer.close()
                after_counts = database.counts()

        print(
            "记忆产出：" + "，".join(f"{key} {before_counts[key]}→{after_counts[key]}" for key in after_counts),
            flush=True,
        )
        print(f"记忆就绪指标：{write_readiness_report(data_root, output_dir)}", flush=True)
        print(f"产物目录：{output_dir}", flush=True)
        return 0


def main() -> int:
    """命令行入口：支持全量回放与离线重算就绪指标。"""
    options = ReplayOptions.parse()
    if options.report_only:
        print(write_readiness_report(options.data_root.resolve(), options.output.resolve()))
        return 0
    return asyncio.run(Replay(options).run())


if __name__ == "__main__":
    raise SystemExit(main())
