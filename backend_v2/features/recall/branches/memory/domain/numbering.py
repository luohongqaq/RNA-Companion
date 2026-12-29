"""定义单回合在线召回的临时正整数编号映射与分配表。

保证同一份正式记忆材料在本轮多次展示时始终复用同一正整数编号，并支持从
数据库持久化进度中恢复后继续顺延编号，防止模型直接接触内部文档标识。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from .tools import SelectionKind


@dataclass(frozen=True, kw_only=True)
class NumberedRecallItem:
    """本轮临时正整数编号到固定快照正式材料的映射项。

    `range_start_date` 与 `range_end_date` 仅对 `topic_overview` 有效，用于区分
    同一主题在不同时间段列举出的概览范围。

    Attributes:
        item_id: 本回合分配的临时正整数编号。
        kind: 对应的终选材料类型。
        document_id: 快照中的正式记忆文档标识。
        revision: 固定快照锁定的文档正文版本号。
        title: 展示给模型的材料标题。
        acquire_date: 日记日期或事件/日块的获知日期；跨日主题概览为 None。
        segment_index: 主题日块所属的 1-based 阶段序号；非主题日块时为 None。
        range_start_date: 主题概览查询范围的起始日期；非概览时为 None。
        range_end_date: 主题概览查询范围的结束日期；非概览时为 None。
    """

    item_id: int
    kind: SelectionKind
    document_id: str
    revision: int
    title: str
    acquire_date: date | None = None
    segment_index: int | None = None
    range_start_date: date | None = None
    range_end_date: date | None = None

    def __post_init__(self) -> None:
        """校验编号与正式标识的合法性。"""
        if self.item_id <= 0:
            raise ValueError("临时编号必须为正整数。")
        if not self.document_id.strip():
            raise ValueError("正式文档标识不能为空。")
        if self.revision < 1:
            raise ValueError("正式文档版本号必须为正整数。")

    def identity_key(self) -> tuple[object, ...]:
        """返回用于判定“是否为同一项展示材料”的稳定业务键。

        Returns:
            由材料类型、正式标识及定位字段组成的哈希键。
        """
        if self.kind is SelectionKind.TOPIC_OVERVIEW:
            return (
                self.kind,
                self.document_id,
                self.range_start_date,
                self.range_end_date,
            )
        if self.kind is SelectionKind.TOPIC_DAY:
            return (self.kind, self.document_id, self.acquire_date)
        return (self.kind, self.document_id)

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的 JSON 字典。

        Returns:
            包含编号、类型、正式标识、版本号及可选日期/阶段/范围的字典。
        """
        return {
            "item_id": self.item_id,
            "kind": self.kind.value,
            "document_id": self.document_id,
            "revision": self.revision,
            "title": self.title,
            "acquire_date": self.acquire_date.isoformat() if self.acquire_date else None,
            "segment_index": self.segment_index,
            "range_start_date": self.range_start_date.isoformat() if self.range_start_date else None,
            "range_end_date": self.range_end_date.isoformat() if self.range_end_date else None,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> NumberedRecallItem:
        """从持久化字典还原临时编号映射项。

        Args:
            payload: 数据库 JSON 反序列化后的字典。

        Returns:
            校验过的临时编号映射项。
        """
        raw_date = payload.get("acquire_date")
        raw_start = payload.get("range_start_date")
        raw_end = payload.get("range_end_date")
        return cls(
            item_id=int(payload["item_id"]),
            kind=SelectionKind(payload["kind"]),
            document_id=str(payload["document_id"]),
            revision=int(payload["revision"]),
            title=str(payload["title"]),
            acquire_date=date.fromisoformat(raw_date) if raw_date else None,
            segment_index=int(payload["segment_index"]) if payload.get("segment_index") is not None else None,
            range_start_date=date.fromisoformat(raw_start) if raw_start else None,
            range_end_date=date.fromisoformat(raw_end) if raw_end else None,
        )


@dataclass(frozen=True)
class MemoryNumbering:
    """管理单回合在线召回的临时正整数编号分配与反向解析。

    Attributes:
        items: 本回合已分配的全部临时编号映射项元组。
    """

    items: tuple[NumberedRecallItem, ...] = ()

    def resolve(self, item_id: int) -> NumberedRecallItem | None:
        """按本轮正整数编号反查对应的正式材料定位信息。

        Args:
            item_id: 模型提交或展开时传入的正整数编号。

        Returns:
            已展示过时返回对应的 `NumberedRecallItem`，否则返回 None。
        """
        for entry in self.items:
            if entry.item_id == item_id:
                return entry
        return None

    def assign(
        self,
        *,
        kind: SelectionKind,
        document_id: str,
        revision: int,
        title: str,
        acquire_date: date | None = None,
        segment_index: int | None = None,
        range_start_date: date | None = None,
        range_end_date: date | None = None,
    ) -> tuple[int, MemoryNumbering]:
        """为展示材料复用已有编号或分配下一个递增正整数编号。

        Args:
            kind: 材料类型。
            document_id: 正式记忆文档标识。
            revision: 固定快照下的正文版本号。
            title: 材料展示标题。
            acquire_date: 可选获知日或日记日期。
            segment_index: 可选主题阶段序号。
            range_start_date: 可选主题概览的查询起始日。
            range_end_date: 可选主题概览的查询结束日。

        Returns:
            `(分配或复用的 item_id, 更新后的 MemoryNumbering)`。
        """
        probe = NumberedRecallItem(
            item_id=1,
            kind=kind,
            document_id=document_id,
            revision=revision,
            title=title,
            acquire_date=acquire_date,
            segment_index=segment_index,
            range_start_date=range_start_date,
            range_end_date=range_end_date,
        )
        probe_key = probe.identity_key()
        for existing in self.items:
            if existing.identity_key() == probe_key:
                return existing.item_id, self

        next_id = max((entry.item_id for entry in self.items), default=0) + 1
        created = NumberedRecallItem(
            item_id=next_id,
            kind=kind,
            document_id=document_id,
            revision=revision,
            title=title,
            acquire_date=acquire_date,
            segment_index=segment_index,
            range_start_date=range_start_date,
            range_end_date=range_end_date,
        )
        return next_id, MemoryNumbering(items=(*self.items, created))

    def to_list(self) -> list[dict[str, Any]]:
        """序列化为 JSON 列表，供分支进度持久化。"""
        return [item.to_dict() for item in self.items]

    @classmethod
    def from_list(
        cls, payloads: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> MemoryNumbering:
        """从持久化 JSON 列表还原编号表。"""
        return cls(items=tuple(NumberedRecallItem.from_dict(item) for item in payloads))
