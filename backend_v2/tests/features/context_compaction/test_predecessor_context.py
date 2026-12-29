"""验证前驱摘要的公开读模型：取最新、按标识重读、四类来源错误。"""

import hashlib
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from contracts.context_compaction import (
    PredecessorContext,
    SnapshotHashMismatch,
    SnapshotNotFound,
    SnapshotOwnershipMismatch,
    SnapshotUnavailable,
)
from features.context_compaction.compaction_store import CompactionStore
from features.context_compaction.domain.policy import HandoffPolicy
from features.context_compaction.domain.summary import SummarySnapshot
from features.context_compaction.service import ContextCompactionService


def snapshot(
    *,
    snapshot_id: str = "s1",
    window_id: str = "w1",
    text: str = "今天聊了项目进展。",
    state: str = "ready",
    refs: tuple[str, ...] = (),
    through_turn_seq: int = 6,
) -> SummarySnapshot:
    """造一份快照，哈希按正文计算。"""
    summary_json = (
        {"commitments": [{"source_refs": [{"turn_id": ref, "revision": 1} for ref in refs]}]}
        if refs else {}
    )
    return SummarySnapshot(
        snapshot_id=snapshot_id,
        window_id=window_id,
        summary_text=text,
        summary_json=summary_json,
        from_turn_seq=1,
        through_turn_seq=through_turn_seq,
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        state=state,
    )


def service(store) -> ContextCompactionService:
    """装配一个只用来读快照的服务。"""
    return ContextCompactionService(
        AsyncMock(), AsyncMock(), AsyncMock(), HandoffPolicy(), store=store,
    )


def store() -> AsyncMock:
    """按端口形状造一个异步仓储替身。"""
    return AsyncMock(spec=CompactionStore)


async def test_missing_snapshot_returns_none():
    stub = store()
    stub.read_inherited_snapshot.return_value = None

    context = await service(stub).read_predecessor_context("w1")

    assert context is None


async def test_latest_snapshot_is_projected_to_public_type():
    stub = store()
    stub.read_inherited_snapshot.return_value = snapshot(refs=("t2", "t1"))

    context = await service(stub).read_predecessor_context("w1")

    assert isinstance(context, PredecessorContext)
    assert context.window_id == "w1"
    assert context.snapshot_id == "s1"
    assert (context.from_turn_seq, context.through_turn_seq) == (1, 6)
    assert context.source_turn_ids == ("t1", "t2")
    assert context.summary_json is not None


async def test_explicit_snapshot_id_reads_exactly_that_version():
    stub = store()
    stub.read_snapshot.return_value = snapshot(snapshot_id="old", through_turn_seq=3)

    context = await service(stub).read_predecessor_context("w1", snapshot_id="old")

    assert context.snapshot_id == "old"
    assert context.through_turn_seq == 3
    stub.read_inherited_snapshot.assert_not_awaited()


async def test_unknown_snapshot_raises_not_found():
    stub = store()
    stub.read_snapshot.return_value = None

    with pytest.raises(SnapshotNotFound):
        await service(stub).read_predecessor_context("w1", snapshot_id="missing")


async def test_snapshot_of_another_window_is_rejected():
    stub = store()
    stub.read_snapshot.return_value = snapshot(window_id="w2")

    with pytest.raises(SnapshotOwnershipMismatch):
        await service(stub).read_predecessor_context("w1", snapshot_id="s1")


async def test_discarded_snapshot_is_unavailable():
    stub = store()
    stub.read_snapshot.return_value = snapshot(state="discarded")

    with pytest.raises(SnapshotUnavailable):
        await service(stub).read_predecessor_context("w1", snapshot_id="s1")


async def test_hash_mismatch_is_reported():
    stub = store()
    stub.read_inherited_snapshot.return_value = replace(snapshot(), content_hash="bad")

    with pytest.raises(SnapshotHashMismatch):
        await service(stub).read_predecessor_context("w1")


async def test_text_only_snapshot_has_no_source_refs():
    stub = store()
    stub.read_inherited_snapshot.return_value = snapshot()

    context = await service(stub).read_predecessor_context("w1")

    assert context.source_turn_ids == ()
    assert context.summary_json is None
