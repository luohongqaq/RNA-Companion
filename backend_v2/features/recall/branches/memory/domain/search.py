"""保存检索预览材料、关键词分页位置与跨回合工具命中缓存记录。

内部文档标识留给编号表和续读逻辑，选材模型只能看到编号后的内容；
跨回合缓存按 `(character_id, snapshot_version, tool_name, args_hash)` 保存
不依赖临时编号的底层工具结果。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from .tools import DateBasis, SelectionKind


@dataclass(frozen=True)
class SearchMaterial:
    """一次可独立选择的卡片、主题日块或概览，正文截短后仍保留原位置。

    Attributes:
        document_id: 正式记忆文档标识。
        revision: 固定快照锁定的文档正文版本号。
        kind: 对应的终选材料类型。
        title: 卡片、主题或日块所属标题。
        acquire_date: 获知日期；纯主题概览时为 None。
        content: 供选材模型阅读的正文或限长预览文本。
        truncated: 正文是否因预算限制而被截短。
        segment_index: 主题日块所属的 1-based 阶段序号；非日块时为 None。
        occurrence_dates: 该材料内各事件条目记录的实际发生日期集合（去重保序），供发生日筛选。
    """

    document_id: str
    revision: int
    kind: SelectionKind
    title: str
    acquire_date: date | None
    content: str
    truncated: bool
    segment_index: int | None = None
    occurrence_dates: tuple[date, ...] = ()

    def group_key(self) -> tuple[SelectionKind, str]:
        """同一主题的概览和所有日块只占一个首轮分组。"""
        kind = SelectionKind.TOPIC_DAY if self.kind is SelectionKind.TOPIC_OVERVIEW else self.kind
        return kind, self.document_id

    def record_key(self) -> str:
        """返回跨数据库翻页稳定的材料标识，同一主题的不同日块分别计数。"""
        return json.dumps([self.kind.value, self.document_id, self.revision, str(self.acquire_date)])


@dataclass(frozen=True)
class KeywordSourcePage:
    """一路字面检索的数据库页，续页时保留实际筛选口径和本页已读标识。"""

    cursor: str | None
    next_cursor: str | None
    basis: DateBasis
    fallback: str | None
    shown: frozenset[str]
    unread: tuple[SearchMaterial, ...]

    def advance(self, selected_keys: set[str]) -> dict[str, Any] | None:
        """根据本页实际展示的材料构造短游标载荷，来源已读完则返回空值。

        Args:
            selected_keys: 三路合并后实际入选的材料标识。

        Returns:
            仍有未读材料时返回续查位置，跨数据库页时清空已读集合。
        """
        keys = {item.record_key() for item in self.unread}
        if keys - selected_keys:
            cursor = self.cursor
            shown = sorted(self.shown | (keys & selected_keys))
        elif self.next_cursor:
            cursor, shown = self.next_cursor, []
        else:
            return None
        return {"cursor": cursor, "basis": self.basis.value, "fallback": self.fallback, "shown": shown}


@dataclass(frozen=True, kw_only=True)
class RecallToolCacheRecord:
    """按固定快照版本跨回合复用的底层工具命中缓存项。

    缓存正文 `payload` 不绑定单回合临时正整数编号 `#id`，命中后由调用方结合
    当前回合的临时编号表重新分配或复用本轮编号，从而安全支持跨多轮对话复用。

    Attributes:
        character_id: 缓存所属角色标识。
        snapshot_version: 缓存对应的记忆目录快照版本号。
        tool_name: 被缓存的工具名称。
        args_hash: 规范化参数 JSON 的 SHA-256 摘要。
        arguments: 原始工具调用参数字典。
        payload: 不含临时编号的底层工具结果字典。
        created_at: 缓存项创建 UTC 时间；未落库时为 None。
    """

    character_id: str
    snapshot_version: int
    tool_name: str
    args_hash: str
    arguments: dict[str, Any]
    payload: dict[str, Any]
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        """校验缓存键字段合法性。"""
        if not self.character_id.strip():
            raise ValueError("工具缓存的角色标识不能为空。")
        if self.snapshot_version < 0:
            raise ValueError("工具缓存的快照版本号不能为负数。")
        if not self.tool_name.strip() or not self.args_hash.strip():
            raise ValueError("工具缓存的工具名和参数哈希不能为空。")

    @staticmethod
    def compute_args_hash(arguments: Mapping[str, Any]) -> str:
        """将工具调用参数规范化序列化并计算 SHA-256 摘要。

        Args:
            arguments: 工具调用参数字典。

        Returns:
            64 位十六进制 SHA-256 参数哈希字符串。
        """
        canonical = json.dumps(
            dict(arguments),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
