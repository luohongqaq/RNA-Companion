"""后端时间换算：UTC 是存储口径，本机时区只用于展示和按日归属。"""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from shared.time import BackendTime

SHANGHAI = ZoneInfo("Asia/Shanghai")


def test_now_is_utc():
    value = BackendTime.now()

    assert value.utcoffset() == timezone.utc.utcoffset(None)


def test_utc_converts_and_requires_a_timezone():
    value = datetime(2026, 12, 8, 23, 3, tzinfo=SHANGHAI)

    assert BackendTime.utc(value) == datetime(2026, 12, 8, 15, 3, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="时区"):
        BackendTime.utc(datetime(2026, 12, 8, 23, 3))


def test_local_uses_the_given_zone():
    value = datetime(2026, 12, 8, 15, 3, tzinfo=timezone.utc)

    local = BackendTime.local(value, zone=SHANGHAI)

    assert (local.hour, local.minute, local.day) == (23, 3, 8)


def test_local_date_returns_midnight():
    local = BackendTime.local(date(2026, 12, 8), zone=SHANGHAI)

    assert (local.hour, local.minute, local.second) == (0, 0, 0)
    assert local.date() == date(2026, 12, 8)
