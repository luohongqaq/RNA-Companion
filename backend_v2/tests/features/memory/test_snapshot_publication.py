"""验证快照目录区间更新器与三条发布链的原子性、并发推进、无空推进和回滚。"""

import asyncio
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from features.memory import migrate
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.store.orm_models import MemorySnapshotRow, MemorySnapshotVersionRow
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from infrastructure.sqlite import open_sqlite


def _ts(minute: int) -> datetime:
    return datetime(2026, 3, 20, 10, minute, tzinfo=timezone.utc)


async def test_updater_handles_lifecycle_noops_and_topic_removal(tmp_path):
    async with open_sqlite(tmp_path / "catalog.db") as db:
        await migrate(db)

        # v1: 首次建档 A(daily), B(event), C(event), D(topic)
        async with db.transaction() as session:
            v1 = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "A", 1, memory_date=date(2026, 3, 1), updated_at=_ts(1)),
                MemorySnapshotChange(SnapshotMemoryType.EVENT, "B", 1, memory_date=date(2026, 3, 2), updated_at=_ts(1)),
                MemorySnapshotChange(SnapshotMemoryType.EVENT, "C", 1, memory_date=date(2026, 3, 2), updated_at=_ts(1)),
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, "D", 1, updated_at=_ts(1)),
            ], _ts(1))
        assert v1 == 1

        # 无实质变化（相同 revision、仅事件刷新时间戳）→ 不推进版本
        async with db.transaction() as session:
            noop = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.EVENT, "B", 1, memory_date=date(2026, 3, 2), updated_at=_ts(2)),
            ], _ts(2))
        assert noop is None

        # v2: 续写 A -> rev 2，同一事务内重复写 A 合并为最终状态
        async with db.transaction() as session:
            v2 = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "A", 2, memory_date=date(2026, 3, 1), updated_at=_ts(3)),
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "A", 3, memory_date=date(2026, 3, 1), updated_at=_ts(3)),
            ], _ts(3))
        assert v2 == 2

        # v3: B 并入主题 D，同时 D 升到 rev 2
        async with db.transaction() as session:
            v3 = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, "D", 2, updated_at=_ts(4)),
                MemorySnapshotChange(
                    SnapshotMemoryType.EVENT, "B", 1,
                    linked_topic_id="D", memory_date=date(2026, 3, 2), updated_at=_ts(4),
                ),
            ], _ts(4))
        assert v3 == 3

        # 已绑定卡 B 纯补证（revision/linked_topic_id 不变）→ 不推进版本
        async with db.transaction() as session:
            noop_linked = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(
                    SnapshotMemoryType.EVENT, "B", 1,
                    linked_topic_id="D", memory_date=date(2026, 3, 2), updated_at=_ts(5),
                ),
            ], _ts(5))
        assert noop_linked is None

        # v4: 已绑定卡 B 正文变更后经 Topic 结算到 rev 2 → 推进版本
        async with db.transaction() as session:
            v4 = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(
                    SnapshotMemoryType.EVENT, "B", 2,
                    linked_topic_id="D", memory_date=date(2026, 3, 2), updated_at=_ts(6),
                ),
            ], _ts(6))
        assert v4 == 4

        # v5: 撤下主题 D → 同步关闭指向 D 的 B 映射，禁止留下悬空映射
        async with db.transaction() as session:
            v5 = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.TOPIC, "D", None),
            ], _ts(7))
        assert v5 == 5

        async with db.db_session() as session:
            ver = await session.get(MemorySnapshotVersionRow, "c1")
            assert ver is not None and ver.current_version == 5
            active = (await session.scalars(
                select(MemorySnapshotRow)
                .where(MemorySnapshotRow.character_id == "c1", MemorySnapshotRow.valid_until.is_(None))
                .order_by(MemorySnapshotRow.document_id)
            )).all()
            assert [(r.document_id, r.revision, r.linked_topic_id) for r in active] == [
                ("A", 3, None),
                ("C", 1, None),
            ]


async def test_updater_rolls_back_cleanly_on_mid_transaction_error(tmp_path):
    async with open_sqlite(tmp_path / "rollback.db") as db:
        await migrate(db)
        async with db.transaction() as session:
            v1 = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "A", 1, memory_date=date(2026, 3, 1), updated_at=_ts(1)),
            ], _ts(1))
        assert v1 == 1

        with pytest.raises(RuntimeError, match="boom"):
            async with db.transaction() as session:
                v2 = await SnapshotUpdating(session).run("c1", [
                    MemorySnapshotChange(SnapshotMemoryType.DAILY, "A", 2, memory_date=date(2026, 3, 1), updated_at=_ts(2)),
                    MemorySnapshotChange(SnapshotMemoryType.TOPIC, "T1", 1, updated_at=_ts(2)),
                ], _ts(2))
                assert v2 == 2
                raise RuntimeError("boom")

        async with db.db_session() as session:
            ver = await session.get(MemorySnapshotVersionRow, "c1")
            assert ver is not None and ver.current_version == 1
            rows = (await session.scalars(
                select(MemorySnapshotRow).where(MemorySnapshotRow.character_id == "c1")
            )).all()
            assert [(r.document_id, r.revision, r.valid_from, r.valid_until) for r in rows] == [
                ("A", 1, 1, None),
            ]


async def test_concurrent_character_publishes_get_distinct_monotonic_versions(tmp_path):
    async with open_sqlite(tmp_path / "concurrent.db") as db:
        await migrate(db)

        async def publish_one(idx: int) -> int:
            async with db.transaction() as session:
                v = await SnapshotUpdating(session).run("c1", [
                    MemorySnapshotChange(
                        SnapshotMemoryType.TOPIC, f"T{idx}", 1, updated_at=_ts(idx),
                    ),
                ], _ts(idx))
                assert v is not None
                return v

        versions = await asyncio.gather(*(publish_one(i) for i in range(1, 7)))
        assert sorted(versions) == [1, 2, 3, 4, 5, 6]

        async with db.db_session() as session:
            ver = await session.get(MemorySnapshotVersionRow, "c1")
            assert ver is not None and ver.current_version == 6
            rows = (await session.scalars(
                select(MemorySnapshotRow).where(MemorySnapshotRow.character_id == "c1")
            )).all()
            assert len(rows) == 6
            assert sorted(r.valid_from for r in rows) == [1, 2, 3, 4, 5, 6]
