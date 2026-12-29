"""在两路选材的剩余搜索时间内执行单次工具调用。

分支决定哪些调用属于交卷，并各自构造截断回执。这里仅负责计时、
区分本地预算和下游超时，并记录不含工具参数的诊断信息。
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from ..diagnostics import logger

Result = TypeVar("Result")


async def run_selection_tool(
    execute: Callable[[], Awaitable[Result]], *, tool_name: str, remaining_seconds: float | None,
) -> Result | None:
    """在剩余预算内启动工具，仅本轮搜索到期时返回空值。

    Args:
        execute: 延迟创建协程的工具调用，时间耗尽时不启动。
        tool_name: 当前工具名称，不含参数。
        remaining_seconds: 可用秒数，交卷传 None 并继续受外层总时限约束。

    Returns:
        工具结果，搜索时间耗尽时返回 None，由分支补齐截断回执。
    """
    if remaining_seconds is not None and remaining_seconds <= 0:
        logger.info("recall.tool_skipped tool=%s reason=search_deadline", tool_name)
        return None

    loop = asyncio.get_running_loop()
    started = loop.time()
    budget = asyncio.timeout(remaining_seconds)
    try:
        async with budget:
            return await execute()
    except TimeoutError:
        source = "search_deadline" if budget.expired() else "downstream"
        logger.warning(
            "recall.tool_timeout tool=%s source=%s remaining_s=%s duration_ms=%.0f",
            tool_name, source, remaining_seconds, (loop.time() - started) * 1000,
        )
        if not budget.expired():
            raise
        return None
    except asyncio.CancelledError:
        logger.info("recall.tool_cancelled tool=%s duration_ms=%.0f", tool_name, (loop.time() - started) * 1000)
        raise
    except Exception as exc:
        # 分支上层只能看到选材失败，在这里补上具体工具和出错位置。
        logger.warning(
            "recall.tool_failed tool=%s error_type=%s location=%s duration_ms=%.0f",
            tool_name, type(exc).__name__, logger.location(exc), (loop.time() - started) * 1000,
        )
        raise
