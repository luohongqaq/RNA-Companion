"""验证按发布登记、领取取材、退避接管和结算后续跑。"""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text, update

from features.memory import MEMORY_SCHEMA, migrate
from features.memory.domain.event.delta import EventDeltaKind, EventSettlementState
from features.memory.domain.job import MemoryTaskKind
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryEventDeltaRow, MemoryJobRow
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite
from shared.errors import StoredPayloadError, TemporaryFailure
from shared.jobs import JobFailure, Phase
from shared.time import BackendTime


DAY = date(2026, 8, 12)
KIND = MemoryTaskKind.CONSOLIDATE_TOPIC
KINDS = frozenset({KIND})


async def _insert_delta(
    database,
    *,
    delta_id: str,
    character_id: str,
    card_id: str,
    source_job_id: str,
    source_window_id: str = "w1",
    prev_revision: int | None = None,
    next_revision: int = 1,
    delta_kind: EventDeltaKind = EventDeltaKind.CREATE,
    created_at: datetime,
    settlement_state: EventSettlementState = EventSettlementState.PENDING,
) -> None:
    async with database.transaction() as session:
        session.add(MemoryEventDeltaRow(
            delta_id=delta_id,
            character_id=character_id,
            card_id=card_id,
            acquire_date=DAY,
            source_window_id=source_window_id,
            source_job_id=source_job_id,
            prev_revision=prev_revision,
            next_revision=next_revision,
            delta_kind=delta_kind.value,
            changes_json={"changed_entry_ids": ["e1"]},
            settlement_state=settlement_state.value,
            created_at=created_at,
        ))


@pytest.mark.parametrize("published", [False, True])
async def test_v17_finishes_only_published_topics_and_preserves_usage(tmp_path, published):
    async with open_sqlite(tmp_path / "v17.db") as db:
        await SchemaMigrator(db).apply((ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:16]),))
        await _insert_delta(db, delta_id="d", character_id="c", card_id="a",
                            source_job_id="ej", created_at=BackendTime.now())
        key = await SQLiteMemoryStore(db).register_topic_job("c")
        async with db.transaction() as session:
            row = await session.get(MemoryJobRow, key)
            row.stage = "activate"
            data = {"pending_card_ids": []}
            if published:
                data["metadata_sync_pending"] = True
            row.result_json = {"schema_version": 1, "usage": [{"stage": "generate"}], "progress": data}
        await migrate(db)
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, key)
            expected = ("activate", Phase.DONE) if published else ("index", Phase.READY)
            assert (row.stage, row.state) == expected
            assert row.result_json["usage"] == [{"stage": "generate"}]
            assert "metadata_sync_pending" not in row.result_json["progress"]


async def test_upgrade_keeps_unsettled_deltas_and_job_progress(tmp_path):
    async with open_sqlite(tmp_path / "upgrade.db") as db:
        await SchemaMigrator(db).apply((ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:13]),))
        store = SQLiteMemoryStore(db)
        await _insert_delta(db, delta_id="d1", character_id="c1", card_id="a",
                            source_job_id="j1", created_at=BackendTime.now())
        key = await store.register_topic_job("c1")
        async with db.transaction() as session:
            await session.execute(text("UPDATE memory_event_deltas SET topic_batch_id = 'old'"))
            row = await session.get(MemoryJobRow, key)
            row.result_json = {"schema_version": 1, "usage": [{"stage": "generate"}], "progress": {
                "batch_id": "old", "delta_ids": ["d1"], "card_ids": ["a"], "pending": [1],
            }}
        await migrate(db)
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, key)
            assert KIND.restore_progress(row.result_json).delta_ids == ("d1",)
            assert KIND.restore_progress(row.result_json).pending_card_ids == ("a",)
            updated = KIND.result_for_update(row.result_json)
            assert updated.progress["pending_card_ids"] == ["a"]
            assert "pending" not in updated.progress
            assert row.result_json["usage"] == [{"stage": "generate"}]
            columns = await session.execute(text("PRAGMA table_info(memory_event_deltas)"))
            assert "topic_batch_id" not in {col.name for col in columns}
        assert await store.list_characters_with_pending_event_deltas() == ("c1",)


async def test_v15_retires_window_publication_and_recovers_unsettled_draft(tmp_path):
    async with open_sqlite(tmp_path / "v15.db") as db:
        await SchemaMigrator(db).apply((ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:14]),))
        store = SQLiteMemoryStore(db)
        await _insert_delta(db, delta_id="d", character_id="c", card_id="a",
                            source_job_id="ej", created_at=BackendTime.now())
        old_id = await store.register_topic_job("c")
        async with db.transaction() as session:
            old = await session.get(MemoryJobRow, old_id)
            old.stage, old.state = "draft", Phase.DONE
            session.add(MemoryJobRow(
                job_id="pub", job_type="publish_topic_window", character_id="c", window_id="w",
                stage="collect", state=Phase.READY, dedupe_key="pub", target_key="c", serial_key="c",
                available_at=old.available_at, created_at=old.created_at, updated_at=old.updated_at,
            ))
        await migrate(db)
        async with db.db_session() as session:
            assert (await session.get(MemoryJobRow, "pub")).state == Phase.OBSOLETE
        assert await store.register_topic_job("c")
        assert await store.register_topic_job("c") is None


async def test_activation_conflict_rolls_back_entire_settlement(tmp_path):
    async with open_sqlite(tmp_path / "atomic.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        for key in ("a", "b"):
            await _insert_delta(db, delta_id=key, character_id="c", card_id=key,
                                source_job_id="ej", created_at=BackendTime.now())
        job_id = await store.register_topic_job("c")
        job = await store.claim_memory_job(job_id, KINDS)
        await store.complete_memory_stage(job_id, job.attempt, job.topic_progress)
        reviewed = replace(job.topic_progress, assessed_delta_ids=("a", "b"))
        for _ in ("review", "segment", "index"):
            await store.complete_memory_stage(job_id, job.attempt, reviewed)
        async with db.transaction() as session:
            (await session.get(MemoryEventDeltaRow, "b")).settlement_state = EventSettlementState.INTEGRATED
        with pytest.raises(StoredPayloadError, match="不能重复结算"):
            await store.complete_memory_stage(job_id, job.attempt, reviewed)
        async with db.db_session() as session:
            assert (await session.get(MemoryEventDeltaRow, "a")).settlement_state == EventSettlementState.PENDING
            assert (await session.get(MemoryJobRow, job_id)).state == Phase.RUNNING


async def test_pending_characters_include_those_after_first_32(tmp_path):
    async with open_sqlite(tmp_path / "characters.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        characters = tuple(f"c{i:02}" for i in range(33))
        for key in characters:
            await _insert_delta(db, delta_id=key, character_id=key, card_id=key,
                                source_job_id=key, created_at=datetime(2026, 8, 12, tzinfo=timezone.utc))
        assert await store.list_characters_with_pending_event_deltas() == characters


async def test_claim_merges_same_card_deltas_and_continues_after_settlement(tmp_path):
    t0 = datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc)
    async with open_sqlite(tmp_path / "topic_batch.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)

        # 卡 A 有 3 条增量，只占一个卡名额。
        await _insert_delta(db, delta_id="d1", character_id="c1", card_id="card-a", source_job_id="j1",
                            prev_revision=None, next_revision=1, delta_kind=EventDeltaKind.CREATE, created_at=t0)
        await _insert_delta(db, delta_id="d2", character_id="c1", card_id="card-a", source_job_id="j2",
                            prev_revision=1, next_revision=2, delta_kind=EventDeltaKind.UPDATE,
                            created_at=t0 + timedelta(minutes=1))
        await _insert_delta(db, delta_id="d3", character_id="c1", card_id="card-a", source_job_id="j3",
                            prev_revision=2, next_revision=2, delta_kind=EventDeltaKind.EVIDENCE_ONLY,
                            created_at=t0 + timedelta(minutes=2))
        # 再放 5 张其他卡（card-b .. card-f），总共 6 张卡，每批上限 5 张 → card-f 留到下一批。
        for idx, cid in enumerate(("card-b", "card-c", "card-d", "card-e", "card-f"), start=3):
            await _insert_delta(
                db, delta_id=f"d{idx + 1}", character_id="c1", card_id=cid,
                source_job_id=f"j{idx + 1}", created_at=t0 + timedelta(minutes=idx),
            )

        assert await store.list_characters_with_pending_event_deltas() == ("c1",)

        job_id = await store.register_topic_job("c1")
        assert job_id is not None

        # 已有已到期批次时，重复通知不会再建第二批。
        assert await store.register_topic_job("c1") is None
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, job_id)
            assert row.dedupe_key == "j8"
            assert not KIND.restore_progress(row.result_json).delta_ids

        claimed = await store.claim_memory_job(job_id, KINDS)
        assert claimed is not None
        progress = claimed.topic_progress
        assert progress.card_ids == ("card-a", "card-b", "card-c", "card-d", "card-e")
        assert progress.delta_ids == ("d1", "d2", "d3", "d4", "d5", "d6", "d7")

        # 生成后由审核确认本批保持独立，索引完成也不能提前续跑。
        await store.complete_memory_stage(job_id, claimed.attempt, progress)
        progress = replace(progress, assessed_delta_ids=progress.delta_ids)
        for _ in ("review", "segment", "index"):
            await store.complete_memory_stage(job_id, claimed.attempt, progress)
        assert await store.register_topic_job("c1") is None
        await store.complete_memory_stage(job_id, claimed.attempt, progress)
        next_id = await store.register_topic_job("c1")
        assert next_id and next_id != job_id
        assert (await store.claim_memory_job(next_id, KINDS)).topic_progress.delta_ids == ("d8",)


async def test_new_publication_takes_over_during_backoff(tmp_path):
    t0 = datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc)
    async with open_sqlite(tmp_path / "topic_backoff.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)

        # 卡 A 到达并登记为批次 1，随后执行失败进入退避。
        await _insert_delta(db, delta_id="d1", character_id="c1", card_id="card-a", source_job_id="j1", created_at=t0)
        batch1_job_id = await store.register_topic_job("c1")
        assert batch1_job_id is not None
        batch1 = await store.claim_memory_job(batch1_job_id, KINDS)
        assert batch1 is not None
        await store.fail_memory_job(
            batch1.job_id, batch1.attempt, JobFailure.from_exception(TemporaryFailure("限流")),
        )

        assert await store.register_topic_job("c1") is None
        # 新发布触发接管，登记后、领取前到达的卡 B 也应纳入本轮。
        await _insert_delta(db, delta_id="d2", character_id="c1", card_id="card-a", source_job_id="j2",
                            prev_revision=1, next_revision=2, delta_kind=EventDeltaKind.UPDATE,
                            created_at=t0 + timedelta(minutes=1))
        batch2_job_id = await store.register_topic_job("c1")
        await _insert_delta(db, delta_id="d3", character_id="c1", card_id="card-b", source_job_id="j3",
                            created_at=t0 + timedelta(minutes=2))

        assert batch2_job_id is not None and batch2_job_id != batch1_job_id

        batch2 = await store.claim_memory_job(batch2_job_id, KINDS)
        assert batch2 is not None
        assert batch2.topic_progress.card_ids == ("card-a", "card-b")
        assert batch2.topic_progress.delta_ids == ("d1", "d2", "d3")
        async with db.transaction() as session:
            await session.execute(update(MemoryEventDeltaRow).values(settlement_state=EventSettlementState.ASSESSED))
            old = await session.get(MemoryJobRow, batch1_job_id)
            old.available_at = BackendTime.now() - timedelta(seconds=1)
        assert await store.claim_memory_job(batch1_job_id, KINDS) is None
        async with db.db_session() as session:
            assert (await session.get(MemoryJobRow, batch1_job_id)).state == Phase.OBSOLETE


async def test_reclaim_rebuilds_partially_settled_draft_and_keeps_backoff(tmp_path):
    async with open_sqlite(tmp_path / "resume.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        t0 = BackendTime.now()
        await _insert_delta(db, delta_id="d1", character_id="c1", card_id="a", source_job_id="j1", created_at=t0)
        key = await store.register_topic_job("c1")
        await _insert_delta(db, delta_id="d2", character_id="c1", card_id="b", source_job_id="j2",
                            created_at=t0 + timedelta(seconds=1))
        job = await store.claim_memory_job(key, KINDS)
        assert job.topic_progress.delta_ids == ("d1", "d2")
        await store.complete_memory_stage(key, job.attempt, job.topic_progress)
        await store.fail_memory_job(key, job.attempt, JobFailure.from_exception(TemporaryFailure("retry")))
        assert await store.register_topic_job("c1") is None
        async with db.transaction() as session:
            (await session.get(MemoryEventDeltaRow, "d1")).settlement_state = EventSettlementState.ASSESSED
            (await session.get(MemoryJobRow, key)).available_at = t0
        resumed = await store.claim_memory_job(key, KINDS)
        assert resumed.stage == "generate"
        assert resumed.topic_progress.delta_ids == ("d2",)


async def test_concurrent_registration_is_safe_and_characters_run_in_parallel(tmp_path):
    t0 = datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc)
    async with open_sqlite(tmp_path / "topic_parallel.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)

        await _insert_delta(db, delta_id="d1", character_id="c1", card_id="card-1", source_job_id="j1", created_at=t0)
        await _insert_delta(db, delta_id="d2", character_id="c2", card_id="card-2", source_job_id="j2", created_at=t0)

        # 两个并发登记请求同时针对 c1，最多只有一个成功创建批次。
        r1, r2 = await asyncio.gather(store.register_topic_job("c1"), store.register_topic_job("c1"))
        created_c1 = [item for item in (r1, r2) if item is not None]
        assert len(created_c1) == 1

        job_c2 = await store.register_topic_job("c2")
        assert job_c2 is not None

        # c1 和 c2 可以同时领取并并行运行。
        claimed_c1 = await store.claim_memory_job(created_c1[0], KINDS)
        claimed_c2 = await store.claim_memory_job(job_c2, KINDS)
        assert claimed_c1 is not None and claimed_c2 is not None
        assert claimed_c1.character_id == "c1" and claimed_c2.character_id == "c2"

        # c1 正在运行期间，即便 c1 有新独立卡增量到达，也不会新建或并行领取第二批。
        await _insert_delta(db, delta_id="d3", character_id="c1", card_id="card-3", source_job_id="j3",
                            created_at=t0 + timedelta(minutes=1))
        assert await store.register_topic_job("c1") is None
