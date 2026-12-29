"""把模型给的 JSON 读成可信的值。

日记、事件和主题的正文都从同一形状的输入来：对象、数组、枚举、日期、标识。
这里收齐共用的取值与校验动作，出错时抛各链自己的错误类型；调用方只管把哪个
字段交给哪个动作。这一层不碰数据库、不调模型。
"""

from datetime import date
from enum import StrEnum
from typing import TypeVar

from shared.errors import BusinessError


_EnumT = TypeVar("_EnumT", bound=StrEnum)


class JsonReader:
    """按一条链的模型输出错误读取字段。

    Args:
        error: 这条链的错误类型，读坏了抛它。
    """

    def __init__(self, error: type[BusinessError]) -> None:
        """指定当前记忆类型解析失败时使用的异常。

        Args:
            error: 读取或校验字段失败时抛出的业务异常类型。
        """
        self._error = error

    def read_entries(self, value: dict, field: str) -> list:
        """读取一个栏目，省略或 null 都当成空列表。

        Args:
            value: 模型输出。
            field: 栏目名。

        Returns:
            条目列表。

        Raises:
            BusinessError: 栏目不是数组。
        """

        items = value.get(field)
        if items is None:
            return []
        if not isinstance(items, list):
            raise self._error(f"{field} 必须是数组。")
        return items

    def read_entry(self, value: object, field: str, keys: set[str]) -> dict:
        """读取一个条目并要求它的键与协议完全一致。

        Args:
            value: 条目。
            field: 所属栏目名。
            keys: 协议规定的键。

        Returns:
            条目字典。

        Raises:
            BusinessError: 不是对象，或多键、少键。
        """

        if not isinstance(value, dict):
            raise self._error(f"{field} 的条目必须是对象。")
        if set(value) != keys:
            errors = []
            if missing := keys - value.keys():
                errors.append("缺少字段 " + "、".join(sorted(missing)))
            if extra := value.keys() - keys:
                errors.append("多余字段 " + "、".join(sorted(extra)))
            raise self._error(f"{field} 的条目结构不符合约定：" + "；".join(errors))
        return value

    def reject_unknown_fields(self, value: dict, allowed: set[str], name: str) -> None:
        """拒绝协议外的键。

        Args:
            value: 待检查的字典。
            allowed: 协议里允许的键。
            name: 出错时报的对象名。

        Raises:
            BusinessError: 出现了协议外的键。
        """

        unknown = set(value) - allowed
        if unknown:
            raise self._error(f"{name}包含协议外字段：" + "、".join(sorted(unknown)))

    def read_text(self, value: object, name: str) -> str:
        """读取非空文本并去掉首尾空白。

        Args:
            value: JSON 里的值。
            name: 出错时报的字段名。

        Returns:
            非空文本。

        Raises:
            BusinessError: 不是非空文本。
        """

        if not isinstance(value, str) or not value.strip():
            raise self._error(f"{name}不能为空。")
        return value.strip()

    def read_enum(self, kind: type[_EnumT], value: object, name: str) -> _EnumT:
        """把模型给的字符串转成指定枚举。

        Args:
            kind: 枚举类型。
            value: 模型给的值。
            name: 出错时报的字段名。

        Returns:
            枚举成员。

        Raises:
            BusinessError: 不是该枚举的成员。
        """

        try:
            return kind(value)
        except ValueError as error:
            raise self._error(f"{name}不合法：{value!r}，允许值为 " + "、".join(kind)) from error

    def read_optional_date(self, value: object, name: str) -> date | None:
        """读取计划日期，允许 null。

        Args:
            value: 模型给的值。
            name: 出错时报的字段名。

        Returns:
            日期，或 None。

        Raises:
            BusinessError: 既不是 ISO 日期也不是 null。
        """

        if value is None:
            return None
        if not isinstance(value, str):
            raise self._error(f"{name}必须是 ISO 日期或 null。")
        try:
            return date.fromisoformat(value)
        except ValueError as error:
            raise self._error(f"{name}必须是 ISO 日期或 null：{value!r}") from error

    def read_identifiers(self, value: object, name: str) -> tuple[str, ...]:
        """读取一组标识，要求非空、去重、都是非空字符串。

        来源回合、来源消息和来源窗口都是这个形状。

        Args:
            value: 模型给的值。
            name: 出错时报的字段名。

        Returns:
            标识元组。

        Raises:
            BusinessError: 不是非空且不重复的字符串数组。
        """

        if (
            not isinstance(value, list)
            or not value
            or any(not isinstance(item, str) or not item for item in value)
            or len(value) != len(set(value))
        ):
            raise self._error(f"{name}必须是非空且不重复的标识。")
        return tuple(value)

    def read_evidence_quotes(self, value: object, name: str) -> tuple[str, ...]:
        """读取证据原话，要求至少一条非空文本。

        Args:
            value: 模型给的值。
            name: 出错时报的字段名。

        Returns:
            证据原话。

        Raises:
            BusinessError: 不是至少一条非空文本。
        """

        if (
            not isinstance(value, list)
            or not value
            or any(not isinstance(item, str) or not item.strip() for item in value)
        ):
            raise self._error(f"{name}必须附至少一条非空原话。")
        return tuple(item.strip() for item in value)
