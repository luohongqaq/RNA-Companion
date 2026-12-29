"""管理正式记忆和快照目录共用的分页规则。

查询服务按本次请求构造游标的适用范围。普通目录只绑定类型，快照目录还要
锁定角色、目录版本和筛选范围。仓储只接收解码后的排序值和文档标识。
"""

import base64
from collections.abc import Sequence
import json
from dataclasses import dataclass
from datetime import date, datetime

from contracts.memory import DateFilterKind, MemoryDocumentKind
from shared.errors import InvalidInputError

from .snapshot import SnapshotMemoryType

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


def require_id(value: str, label: str) -> str:
    """去除标识首尾空白，空值按调用方提供的字段名报错。

    Args:
        value: 待校验的原始标识文本。
        label: 报错提示中的业务字段名。

    Returns:
        去除首尾空白后的非空标识。

    Raises:
        InvalidInputError: 标识为空或纯空白。
    """
    cleaned = value.strip()
    if not cleaned:
        raise InvalidInputError(f"{label}不能为空。")
    return cleaned


def check_page_limit(limit: int) -> None:
    """校验单页数量，拒绝布尔值和超出范围的整数。

    Args:
        limit: 调用方请求的单页条数上限。

    Raises:
        InvalidInputError: 数量不是整数或超出 1–100 范围。
    """
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
        raise InvalidInputError(f"分页数量 limit 必须在 1 到 {MAX_PAGE_SIZE} 之间。")


def normalize_literal_terms(literal_terms: Sequence[str]) -> tuple[str, ...]:
    """校验并规范化字面关键词，按大小写不敏感去重并稳定排序。

    Args:
        literal_terms: 调用方传入的关键词序列。

    Returns:
        去除首尾空白并按 casefold 去重排序后的关键词元组。

    Raises:
        InvalidInputError: 关键词为空、包含空白词或非字符串。
    """
    if not literal_terms:
        raise InvalidInputError("关键词搜索至少需要提供一个非空关键词。")
    normalized_terms: set[str] = set()
    for raw_term in literal_terms:
        if not isinstance(raw_term, str) or not raw_term.strip():
            raise InvalidInputError("关键词必须为非空文本。")
        normalized_terms.add(raw_term.strip().casefold())
    return tuple(sorted(normalized_terms))


@dataclass(frozen=True)
class MemoryCursor:
    """按当前查询的范围编码和核对分页位置。

    Attributes:
        kind: 游标绑定的记忆文档或快照目录类型。
    """

    kind: MemoryDocumentKind | SnapshotMemoryType

    def _scope(self) -> dict[str, str | int | list[str]]:
        """返回普通目录游标绑定的范围字段。

        Returns:
            包含记忆类型键的字典。
        """
        return {"k": self.kind.value}

    def encode(self, order_value: date | datetime, document_id: str) -> str:
        """用当前页最后一项生成下一页游标。

        Args:
            order_value: 日记日期、事件获知日或主题更新时间。
            document_id: 排序值相同时用于定位的文档标识。

        Returns:
            保留现有字段名的 Base64url 游标。
        """
        payload = {**self._scope(), "v": order_value.isoformat(), "id": document_id}
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    def _decode(self, cursor: str) -> tuple[str, str]:
        """解析游标，拒绝跨类型、跨角色、跨版本或变更筛选范围的续读。

        Args:
            cursor: 调用方传入的 Base64url 游标字符串。

        Returns:
            `(排序值字符串, 文档标识)` 元组。

        Raises:
            InvalidInputError: 游标编码损坏、结构非法或与当前查询范围不匹配。
        """
        try:
            payload = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True).decode("utf-8"))
        except ValueError as exc:
            raise InvalidInputError("分页游标格式无效。") from exc
        if not isinstance(payload, dict):
            raise InvalidInputError("分页游标格式无效。")

        order_value = payload.pop("v", None)
        document_id = payload.pop("id", None)
        if (
            payload != self._scope()
            or ("sv" in payload and type(payload["sv"]) is not int)
            or not isinstance(order_value, str)
            or not isinstance(document_id, str)
            or not document_id.strip()
        ):
            raise InvalidInputError("分页游标与当前查询不匹配。")
        return order_value, document_id

    def decode_date(self, cursor: str | None) -> tuple[date, str] | None:
        """还原日记或事件卡的日期位置，首页返回 None。

        Args:
            cursor: 上一页返回的游标字符串，首页为 None。

        Returns:
            `(日期, 文档标识)` 元组；首页返回 None。

        Raises:
            InvalidInputError: 游标损坏、范围不匹配或日期格式非法。
        """
        if cursor is None:
            return None
        order_value, document_id = self._decode(cursor)
        try:
            return date.fromisoformat(order_value), document_id
        except ValueError as exc:
            raise InvalidInputError("分页游标日期无效。") from exc

    def decode_topic(self, cursor: str | None) -> tuple[datetime, str] | None:
        """还原主题的带时区更新时间和标识，首页返回 None。

        Args:
            cursor: 上一页返回的游标字符串，首页为 None。

        Returns:
            `(带时区更新时间, 主题标识)` 元组；首页返回 None。

        Raises:
            InvalidInputError: 游标损坏、范围不匹配或时间戳缺少时区。
        """
        return self.decode_timestamp(cursor, label="主题")

    def decode_timestamp(self, cursor: str | None, *, label: str = "") -> tuple[datetime, str] | None:
        """还原按时间倒序排列的带时区时间戳和标识，首页返回 None。

        Args:
            cursor: 上一页返回的游标字符串，首页为 None。
            label: 可选报错前缀，如 `"主题"`。

        Returns:
            `(带时区时间, 文档标识)` 元组；首页返回 None。

        Raises:
            InvalidInputError: 游标损坏、范围不匹配或时间戳缺少时区。
        """
        if cursor is None:
            return None
        order_value, document_id = self._decode(cursor)
        try:
            updated_at = datetime.fromisoformat(order_value)
        except ValueError as exc:
            raise InvalidInputError(f"{label}分页游标无效。") from exc
        if updated_at.tzinfo is None:
            raise InvalidInputError(f"{label}分页游标缺少时区。")
        return updated_at, document_id


@dataclass(frozen=True)
class SnapshotCursor(MemoryCursor):
    """将本轮召回的分页位置绑定到固定的角色目录版本。

    Attributes:
        kind: 游标绑定的快照记忆类型。
        character_id: 游标绑定的角色标识。
        snapshot_version: 游标锁定的记忆目录快照版本号。
        start_date: 绑定的起始日期筛选条件。
        end_date: 绑定的结束日期筛选条件。
        literal_terms: 绑定的规范化字面关键词元组。
        date_basis: 绑定的日期筛选口径枚举。
        view: 主题目录视图模式标识；不适用时为 None。
    """

    kind: SnapshotMemoryType
    character_id: str
    snapshot_version: int
    start_date: date | None = None
    end_date: date | None = None
    literal_terms: tuple[str, ...] = ()
    date_basis: DateFilterKind | None = None
    view: str | None = None

    def __post_init__(self) -> None:
        """首页和续页使用同样的日期范围校验。"""
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise InvalidInputError("开始日期不能晚于结束日期。")

    def _scope(self) -> dict[str, str | int | list[str]]:
        """返回快照游标绑定的角色、版本、类型、日期范围、关键词、日期口径与视图。

        Returns:
            包含当前快照查询全部绑定条件的字典。
        """
        date_range = ""
        if self.kind not in (SnapshotMemoryType.TOPIC, SnapshotMemoryType.PROFILE) or self.view is not None:
            start = self.start_date.isoformat() if self.start_date else ""
            end = self.end_date.isoformat() if self.end_date else ""
            date_range = f"{start}:{end}"
        scope: dict[str, str | int | list[str]] = {
            "c": self.character_id,
            "sv": self.snapshot_version,
            **super()._scope(),
            "q": date_range,
        }
        if self.literal_terms:
            scope["terms"] = list(self.literal_terms)
        if self.date_basis is not None:
            scope["db"] = self.date_basis.value
        if self.view is not None:
            scope["view"] = self.view
        return scope
