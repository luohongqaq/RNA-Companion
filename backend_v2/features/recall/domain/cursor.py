"""定义单回合在线召回的短游标（`c1`、`c2`...）签发与校验表。

模型翻页或续读时只需回传简短编号，后端在此表中核对工具类型、快照版本与查询条件，
避免模型复制长串游标出错或跨工具、跨查询条件误用旧游标。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from shared.errors import InvalidInputError


@dataclass(frozen=True, kw_only=True)
class RecallCursorRecord:
    """本轮短游标（如 `c1`、`c2`）到续读位置与绑定查询条件的映射项。

    Attributes:
        cursor_id: 本轮签发的短游标标识（如 `c1`）。
        cursor_kind: 游标归属的工具或续读类型标记。
        snapshot_version: 签发时绑定的固定快照版本号。
        query_binding: 签发时绑定的规范化查询条件字典。
        payload: 实际续读坐标载荷（例如已展示材料的标识、偏移量或字符切片位置）。
    """

    cursor_id: str
    cursor_kind: str
    snapshot_version: int
    query_binding: dict[str, Any]
    payload: dict[str, Any]

    def __post_init__(self) -> None:
        """校验短游标标识、类型与快照版本合法性。"""
        if not self.cursor_id.strip() or not self.cursor_kind.strip():
            raise ValueError("短游标标识和游标类型不能为空。")
        if self.snapshot_version < 0:
            raise ValueError("游标绑定的快照版本不能为负数。")

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的 JSON 字典。

        Returns:
            包含短游标标识、类型、快照版本、查询绑定和续读载荷的字典。
        """
        return {
            "cursor_id": self.cursor_id,
            "cursor_kind": self.cursor_kind,
            "snapshot_version": self.snapshot_version,
            "query_binding": dict(self.query_binding),
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RecallCursorRecord:
        """从持久化字典还原短游标映射项。

        Args:
            payload: 数据库 JSON 反序列化后的字典。

        Returns:
            校验过的短游标映射项。
        """
        return cls(
            cursor_id=str(payload["cursor_id"]),
            cursor_kind=str(payload["cursor_kind"]),
            snapshot_version=int(payload["snapshot_version"]),
            query_binding=dict(payload.get("query_binding") or {}),
            payload=dict(payload.get("payload") or {}),
        )


@dataclass(frozen=True)
class RecallCursorTable:
    """管理单回合在线召回的短游标（`c1`、`c2`...）签发与安全校验。

    Attributes:
        records: 本轮已签发的全部短游标记录元组。
    """

    records: tuple[RecallCursorRecord, ...] = ()

    def issue(
        self,
        *,
        cursor_kind: str,
        snapshot_version: int,
        query_binding: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> tuple[str, RecallCursorTable]:
        """签发新的递增短游标（`c1`、`c2`...），相同状态时复用原短游标。

        Args:
            cursor_kind: 游标类型标记（例如 `semantic_search`、`expand_slice`）。
            snapshot_version: 本轮固定的记忆目录快照版本号。
            query_binding: 绑定在游标上的查询条件字典。
            payload: 实际续读位置载荷（例如已展示材料的标识、偏移量或字符切片位置）。

        Returns:
            `(短游标字符串, 更新后的不可变 RecallCursorTable)`。
        """
        binding_dict = dict(query_binding)
        payload_dict = dict(payload)
        binding_canonical = self._canonical(binding_dict)
        payload_canonical = self._canonical(payload_dict)

        for existing in self.records:
            if (
                existing.cursor_kind == cursor_kind
                and existing.snapshot_version == snapshot_version
                and self._canonical(existing.query_binding) == binding_canonical
                and self._canonical(existing.payload) == payload_canonical
            ):
                return existing.cursor_id, self

        next_number = len(self.records) + 1
        cursor_id = f"c{next_number}"
        created = RecallCursorRecord(
            cursor_id=cursor_id,
            cursor_kind=cursor_kind,
            snapshot_version=snapshot_version,
            query_binding=binding_dict,
            payload=payload_dict,
        )
        return cursor_id, RecallCursorTable(records=(*self.records, created))

    def resolve(
        self,
        cursor_id: str,
        *,
        expected_kind: str,
        expected_snapshot_version: int,
        expected_query_binding: Mapping[str, Any],
    ) -> dict[str, Any]:
        """按短游标查找续读位置，并核对工具类型、快照版本与查询条件一致。

        Args:
            cursor_id: 模型传回的短游标（如 `"c1"`）。
            expected_kind: 当前工具期望的游标类型标记。
            expected_snapshot_version: 本轮固定的记忆目录快照版本号。
            expected_query_binding: 当前请求的核心查询条件字典。

        Returns:
            通过校验的续读位置载荷字典。

        Raises:
            InvalidInputError: 短游标不存在、切换了工具、快照版本失效或查询条件被修改。
        """
        record = next((item for item in self.records if item.cursor_id == cursor_id), None)
        if record is None:
            raise InvalidInputError(f"游标 {cursor_id!r} 无效或不存在，请去掉 cursor 重新查询。")
        if record.cursor_kind != expected_kind:
            raise InvalidInputError("游标与当前工具不匹配，切换工具时请去掉旧 cursor。")
        if record.snapshot_version != expected_snapshot_version:
            raise InvalidInputError("游标对应的快照版本已失效，请去掉 cursor 重新查询。")
        if self._canonical(record.query_binding) != self._canonical(expected_query_binding):
            raise InvalidInputError("游标与当前查询条件不匹配，修改查询条件时请去掉旧 cursor。")
        return dict(record.payload)

    def to_list(self) -> list[dict[str, Any]]:
        """序列化为 JSON 列表，供分支进度持久化。"""
        return [record.to_dict() for record in self.records]

    @classmethod
    def from_list(
        cls, payloads: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    ) -> RecallCursorTable:
        """从持久化 JSON 列表还原短游标表。"""
        return cls(records=tuple(RecallCursorRecord.from_dict(item) for item in payloads))

    @staticmethod
    def _canonical(mapping: Mapping[str, Any]) -> str:
        """将字典规范化为按键排序的紧凑 JSON 字符串，用于等价性比较。

        Args:
            mapping: 待规范化的字典。

        Returns:
            稳定有序的 JSON 字符串。
        """
        return json.dumps(dict(mapping), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
