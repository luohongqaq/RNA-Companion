"""在回复任务的指定阶段模拟接管，验证旧执行器主动停止。"""

import asyncio

from sqlalchemy import text


class BlockedStage:
    """进入目标阶段后等待取消，避免靠心跳次数猜测执行进度。"""

    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = False

    async def wait(self):
        """通知测试已进入阶段，然后一直等待执行器取消。"""
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    async def take_over(self, database, executor, claimed, stage):
        """只接管指定阶段和领取代次的任务，等待旧执行器自行退出。"""
        task = asyncio.create_task(executor.execute(claimed))
        try:
            await asyncio.wait_for(self.started.wait(), timeout=2)
            async with database.transaction() as session:
                result = await session.execute(
                    text(
                        "UPDATE reply_jobs SET retry_count = retry_count + 1"
                        " WHERE job_id = :job AND retry_count = :attempt"
                        " AND stage = :stage AND state = 'running'"
                    ),
                    {"job": claimed.job_id, "attempt": claimed.retry_count, "stage": stage},
                )
                assert result.rowcount == 1

            # wait 超时时不会取消任务，清理动作不能让取消断言误通过。
            done, _ = await asyncio.wait({task}, timeout=2)
            assert task in done, f"接管后旧执行器仍停在 {stage}"
            await task
            assert self.cancelled, f"{stage} 没有收到执行器发出的取消信号"
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
