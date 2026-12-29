"""定义长期记忆分支的首轮查询生成、首屏预检索准备与选材 Agent 初始输入模型。

由 `MemoryPreflightService`、`MemoryBranchProgress`、`RecallWriter` 与 `MemorySelectionService` 共用。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from features.recall.domain.cursor import RecallCursorTable
from .numbering import MemoryNumbering
from .tools import RecallPage


class QuerySource(StrEnum):
    """首轮预检索查询词的来源分类。"""

    MODEL = "model"
    USER_MESSAGE_FALLBACK = "user_message_fallback"


@dataclass(frozen=True, kw_only=True)
class RecallQueryRecord:
    """首轮预检索阶段保存的查询词及其来源信息。

    Attributes:
        query: 实际用于首轮预检索的查询词；无需检索时为 None。
        source: 查询词来源（模型生成或用户消息兜底）。
        fallback_reason: 发生兜底时的原因说明；未兜底时为 None。
    """

    query: str | None
    source: QuerySource = QuerySource.MODEL
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的 JSON 字典。

        Returns:
            包含查询词、来源枚举及可选兜底原因的字典。
        """
        return {
            "query": self.query,
            "source": self.source.value,
            "fallback_reason": self.fallback_reason,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RecallQueryRecord:
        """从持久化字典还原首轮查询记录。

        Args:
            payload: 数据库 JSON 反序列化后的字典。

        Returns:
            首轮查询记录对象。
        """
        return cls(
            query=payload.get("query"),
            source=QuerySource(payload.get("source", QuerySource.MODEL.value)),
            fallback_reason=payload.get("fallback_reason"),
        )


@dataclass(frozen=True, kw_only=True)
class PreflightQueryInput:
    """首轮预检索查询生成模型的完整输入载荷。"""

    system_prompt: str
    payload: dict[str, Any]
    timeout_seconds: float


@dataclass(frozen=True, kw_only=True)
class MemoryPreflightOutcome:
    """首轮查询生成与首屏预检索完成后的结构化产出。

    Attributes:
        query_record: 本轮保存的查询词及其来源（模型产出 / 兜底）。
        prefetch_page: 首屏预检索结果；查询为 null 或事实库为空时为 None。
        numbering: 首屏展示后更新的本轮临时编号表。
        cursor_table: 首屏签发短游标后的本轮短游标表。
        coverage_summary: 固定快照下三类记忆的数量与日期覆盖范围投影字典。
    """

    query_record: RecallQueryRecord
    prefetch_page: RecallPage | None
    numbering: MemoryNumbering
    cursor_table: RecallCursorTable
    coverage_summary: dict[str, Any]


@dataclass(frozen=True, kw_only=True)
class MemorySelectionInput:
    """交给选材 Agent 启动多步工具循环的完整初始输入。

    Attributes:
        system_prompt: 已替换用户称呼的 `SKILL.md` 正文。
        initial_payload: 包含 `CHARACTER_CONTEXT`、`CHAT_CONTEXT`（含前驱摘要）、
            `CURRENT_INPUT`、`NOW`/`BACKEND_LOCAL_DATE`/`BACKEND_UTC_OFFSET`、
            `MEMORY_TIME_COVERAGE`、`RECENT_SELECTIONS`、`POLICY` 与可选 `PREFETCH` 的字典。
        preflight: 首轮查询与首屏预查结果（含更新后的编号表与短游标表）。
        anchored_at: 本轮统一使用的 UTC 时间锚点。
    """

    system_prompt: str
    initial_payload: dict[str, Any]
    preflight: MemoryPreflightOutcome
    anchored_at: datetime
    user_appellation: str = "对方"
