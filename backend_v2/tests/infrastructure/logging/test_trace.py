"""验证阶段记录的父子关系、并发隔离和上下文还原。"""

import asyncio
import logging

import pytest

from infrastructure.logging import LogStage, Trace
from shared.errors import InvalidInputError


STAGE_LOGGER = "rna_companion.stage"


def stage_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """取出本次用例产生的阶段记录。

    Args:
        caplog: pytest 的日志捕获夹具。

    Returns:
        按产生顺序排列的阶段日志记录。
    """
    return [record for record in caplog.records if record.name == STAGE_LOGGER]


def test_sync_stages_nest_under_their_caller(caplog):
    caplog.set_level(logging.INFO, logger=STAGE_LOGGER)

    class Inner:
        @LogStage("inner")
        def run(self) -> str:
            return "inner"

    class Outer:
        @LogStage("outer")
        def run(self) -> str:
            return Inner().run()

    with Trace("req-1") as trace:
        assert Outer().run() == "inner"

    inner, outer = stage_records(caplog)
    assert (inner.operation, outer.operation) == ("inner", "outer")
    assert inner.parent_id == outer.span_id
    assert outer.parent_id == trace.span_id
    assert {inner.http_request_id, outer.http_request_id} == {"req-1"}
    assert inner.duration_ms >= 0


async def test_async_stages_are_awaited(caplog):
    caplog.set_level(logging.INFO, logger=STAGE_LOGGER)

    class Client:
        @LogStage("model.complete")
        async def complete(self) -> dict[str, bool]:
            await asyncio.sleep(0)
            return {"ok": True}

    with Trace("req-2"):
        assert await Client().complete() == {"ok": True}

    (record,) = stage_records(caplog)
    assert record.status == "ok"
    assert record.error_type is None


def test_failure_is_recorded_and_reraised(caplog):
    caplog.set_level(logging.INFO, logger=STAGE_LOGGER)

    @LogStage("settings.get")
    def run() -> None:
        raise InvalidInputError("bad")

    with Trace("req-3"), pytest.raises(InvalidInputError):
        run()

    (record,) = stage_records(caplog)
    assert (record.status, record.error_type) == ("error", "InvalidInputError")


def test_failure_leaves_context_restored(caplog):
    caplog.set_level(logging.INFO, logger=STAGE_LOGGER)

    @LogStage("boom")
    def boom() -> None:
        raise InvalidInputError("bad")

    @LogStage("after")
    def after() -> None:
        return None

    with Trace("req-4") as trace:
        with pytest.raises(InvalidInputError):
            boom()
        after()

    boom_record, after_record = stage_records(caplog)
    # 失败那次也还原了：后一条记录的父节点仍是根节点，不是那个失败的节点。
    assert boom_record.parent_id == trace.span_id
    assert after_record.parent_id == trace.span_id


async def test_concurrent_requests_keep_their_own_chain(caplog):
    caplog.set_level(logging.INFO, logger=STAGE_LOGGER)

    @LogStage("work")
    async def work() -> None:
        await asyncio.sleep(0.01)

    async def handle(request_id: str) -> Trace:
        trace = Trace(request_id)
        with trace:
            await work()
        return trace

    first, second = await asyncio.gather(handle("a"), handle("b"))

    by_request = {record.http_request_id: record for record in stage_records(caplog)}
    assert set(by_request) == {"a", "b"}
    assert by_request["a"].parent_id == first.span_id
    assert by_request["b"].parent_id == second.span_id
    assert by_request["a"].span_id != by_request["b"].span_id


def test_generator_function_is_rejected_when_decorated():
    with pytest.raises(TypeError, match="items"):

        class Rows:
            @LogStage("rows")
            def items(self):
                yield 1


def test_async_generator_function_is_rejected_when_decorated():
    with pytest.raises(TypeError, match="events"):

        class Stream:
            @LogStage("events")
            async def events(self):
                yield b""


def test_stage_outside_a_request_keeps_placeholders(caplog):
    caplog.set_level(logging.INFO, logger=STAGE_LOGGER)

    @LogStage("background.work")
    def run() -> None:
        return None

    run()

    (record,) = stage_records(caplog)
    assert (record.http_request_id, record.parent_id) == ("-", "-")
