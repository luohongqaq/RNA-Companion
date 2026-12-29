"""租约：默认心跳、到期时间、在租约下等工作。"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from shared.jobs import Lease


def test_heartbeat_defaults_to_a_third_of_the_lease():
    assert Lease(15.0).heartbeat == 5.0
    assert Lease(60.0).heartbeat == 20.0


def test_a_custom_heartbeat_is_kept():
    assert Lease(60.0, heartbeat=2.5).heartbeat == 2.5


@pytest.mark.parametrize(("seconds", "heartbeat"), [(0, None), (-1, None), (60.0, 0)])
def test_bad_lease_numbers_are_rejected(seconds, heartbeat):
    with pytest.raises(ValueError):
        Lease(seconds, heartbeat=heartbeat)


def test_deadline_is_the_lease_length_after_now():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    assert Lease(60.0).deadline(now) == now + timedelta(seconds=60)


async def test_run_under_returns_the_work_result():
    async def work() -> str:
        await asyncio.sleep(0.03)
        return "done"

    async def renew() -> bool:
        return True

    assert await Lease(60.0, heartbeat=0.01).run_under(work(), renew) == "done"


async def test_run_under_cancels_the_work_when_the_lease_is_lost():
    async def work() -> str:
        await asyncio.sleep(10)
        return "late"

    async def renew() -> bool:
        return False

    assert await Lease(60.0, heartbeat=0.01).run_under(work(), renew) is None


async def test_run_under_propagates_work_failures():
    async def work() -> str:
        raise RuntimeError("模型超时")

    async def renew() -> bool:
        return True

    with pytest.raises(RuntimeError):
        await Lease(60.0, heartbeat=0.01).run_under(work(), renew)
