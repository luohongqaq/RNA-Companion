"""后端时间的统一口径：存库存 UTC，按日归属和提示词用本机时区。"""

from datetime import date, datetime, time, timezone, tzinfo


# 提示词里标注一条消息的时间只到分钟：秒对判断"多久以前"没有意义。
MESSAGE_TIME_FORMAT = "%Y-%m-%d %H:%M"


def render_message_time(created_at: datetime) -> str:
    """把一条消息的落库时间写成提示词里的前缀。

    Args:
        created_at: 落库时间（UTC）。

    Returns:
        形如 `[2026-12-11 00:25] ` 的前缀，按本机时区显示到分钟。
    """

    return f"[{BackendTime.local(created_at):{MESSAGE_TIME_FORMAT}}] "


class BackendTime:
    """时间戳换算：UTC 和后端本机时区之间。"""

    @staticmethod
    def now() -> datetime:
        """返回当前 UTC 时间。

        Returns:
            带时区的时间戳。
        """

        return datetime.now(timezone.utc)

    @staticmethod
    def utc(value: datetime) -> datetime:
        """把带时区的时间戳换成 UTC。

        Args:
            value: 待换算的时间戳。

        Returns:
            UTC 时间戳。

        Raises:
            ValueError: 时间戳没有时区——存库和比较之前必须先确定是哪个时区。
        """

        if value.utcoffset() is None:
            raise ValueError("时间戳必须带时区。")
        return value.astimezone(timezone.utc)

    @staticmethod
    def local(value: datetime | date, *, zone: tzinfo | None = None) -> datetime:
        """换成后端本机时区；传日期时返回当地零点。

        Args:
            value: 时间戳，或要取当地零点的日期。
            zone: 指定时区；None 表示后端这台电脑的时区。

        Returns:
            带时区的本机时间。
        """

        if isinstance(value, datetime):
            return BackendTime.utc(value).astimezone(zone)
        midnight = datetime.combine(value, time.min)
        return midnight.astimezone() if zone is None else midnight.replace(tzinfo=zone)
