"""测试共用的小工具：等条件成立、隔离环境变量。"""

import asyncio


async def wait_until(predicate, timeout=3.0):
    """轮询到条件成立；超时就断言失败。

    Args:
        predicate: 无参函数，返回是否成立；同步和协程函数都接受。
        timeout: 最长等待秒数。

    Raises:
        AssertionError: 超时仍未成立。
    """

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        if loop.time() > deadline:
            raise AssertionError("条件没有在超时前成立")
        await asyncio.sleep(0.02)
