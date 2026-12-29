"""并发池：额度有限，多个派发器可以共用一个。"""

import asyncio

import pytest

from infrastructure.jobs import JobPool


def test_a_bad_pool_is_rejected():
    with pytest.raises(ValueError):
        JobPool("", 1)
    with pytest.raises(ValueError):
        JobPool("background", 0)


async def test_the_pool_bounds_concurrency():
    pool = JobPool("background", 1)

    await pool.acquire()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(pool.acquire(), timeout=0.05)

    pool.release()
    await asyncio.wait_for(pool.acquire(), timeout=0.05)
    pool.release()