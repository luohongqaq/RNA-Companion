"""验证公共轮询器的通知合并、实例隔离与退出行为。"""

import asyncio

import pytest

from infrastructure.polling import PollingWorker


async def test_notifications_during_work_trigger_one_more_pass():
    started = asyncio.Event()
    release = asyncio.Event()
    repeated = asyncio.Event()
    other = asyncio.Event()
    calls = 0

    async def handle():
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        else:
            repeated.set()

    async def unrelated():
        other.set()

    async with asyncio.timeout(3):
        async with PollingWorker(unrelated, polling_interval=60, name="other", run_immediately=False):
            async with PollingWorker(handle, polling_interval=60, name="memory") as polling_worker:
                await started.wait()
                polling_worker.wake()
                polling_worker.wake()
                release.set()
                await repeated.wait()
            assert calls == 2
            assert not other.is_set()


async def test_exit_finishes_current_pass_and_discards_pending_wakeup():
    started = asyncio.Event()
    release = asyncio.Event()
    finished = []

    async def handle():
        started.set()
        await release.wait()
        finished.append(True)

    polling_worker = PollingWorker(handle, polling_interval=60, name="close")
    async with asyncio.timeout(3):
        async with polling_worker:
            await started.wait()
            polling_worker.wake()
            asyncio.get_running_loop().call_soon(release.set)
        assert finished == [True]
        async with polling_worker:
            with pytest.raises(RuntimeError):
                async with polling_worker:
                    pytest.fail("重复进入不应再启动协程")
            await asyncio.sleep(0)
        assert finished == [True, True]
