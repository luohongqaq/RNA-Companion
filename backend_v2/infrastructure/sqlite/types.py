"""自定义列类型。"""

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Text
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator):
    """把带时区的 UTC 时间存成 ISO 8601 文本。

    库里统一存文本，时间比较就是字符串比较，所以必须是固定格式的 UTC。
    """

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: object) -> str | None:
        """写入前转成 UTC 文本。

        Args:
            value: 待写入的时间。
            dialect: SQLAlchemy 方言，这里不用。

        Returns:
            ISO 8601 文本，或 None。

        Raises:
            TypeError: 传入的时间没有时区，说明调用方漏了时区，属于程序错误。
        """
        if value is None:
            return None
        if value.tzinfo is None:
            raise TypeError("写入的时间必须带时区")
        return value.astimezone(timezone.utc).isoformat()

    def process_result_value(self, value: str | None, dialect: object) -> datetime | None:
        """读出后转回带时区的时间。

        Args:
            value: 库里的文本。
            dialect: SQLAlchemy 方言，这里不用。

        Returns:
            带时区的 UTC 时间，或 None。
        """
        if value is None:
            return None
        return datetime.fromisoformat(value)

class JSONText(TypeDecorator):
    """把 JSON 值存成文本。

    库里是 TEXT，读写时由这里做一次序列化；调用方拿到的始终是 Python 值。
    """

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: object) -> str | None:
        """写入前序列化。

        Args:
            value: 任意可 JSON 化的值。
            dialect: SQLAlchemy 方言，这里不用。

        Returns:
            JSON 文本，或 None。
        """
        if value is None:
            return None
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def process_result_value(self, value: str | None, dialect: object) -> Any:
        """读出后反序列化。

        Args:
            value: 库里的文本。
            dialect: SQLAlchemy 方言，这里不用。

        Returns:
            反序列化后的 Python 值，或 None。
        """
        if value is None:
            return None
        return json.loads(value)
