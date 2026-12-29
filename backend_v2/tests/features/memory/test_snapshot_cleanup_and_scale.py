"""验证快照目录 24 小时清理边界、活跃引用保护、索引查询计划与大规模写入恒定性。"""

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from contracts.memory import SnapshotUnavailableError
from features.memory import build_memory_snapshot_service, migrate
from features.memory.domain.daily.document import DailyDocument, DailyMoment, MomentKind
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.store.orm_models import MemoryDocumentVersionRow, MemorySnapshotRow
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from infrastructure.sqlite import open_sqlite


def _ts(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 3, 20, hour, minute, second, tzinfo=timezone.utc)


def _daily(day: date, title: str) -> DailyDocument:
    return DailyDocument(
        memory_date=day,
        title=title,
        source_window_ids=("w1",),
        memorable_moments=(
            DailyMoment(kind=MomentKind.RELATIONSHIP, text=f"{title}瞬间", source_turn_ids=("t1",), evidence_quotes=("原话",)),
        ),
    )


async def test_cleanup_respects_24h_boundary_and_active_pinned_version(tmp_path):
    async with open_sqlite(tmp_path / "cleanup.db") as db:
        await migrate(db)
        earliest_version = None

        async def read_earliest_version(character_id: str) -> int | None:
            assert character_id == "c1"
            return earliest_version

        service = build_memory_snapshot_service(db, read_earliest_pinned_version=read_earliest_version)

        # 构造 4 个目录版本：
        # v1 (08:00): A@1, B@1
        # v2 (09:00): A@2 (A@1 区间 [1,2) invalidated_at=09:00)
        # v3 (10:00): A@3 (A@2 区间 [2,3) invalidated_at=10:00)
        # v4 (11:00): B@2 (B@1 区间 [1,4) invalidated_at=11:00)
        docs = [
            ("A", 1, _daily(date(2026, 3, 1), "A1"), _ts(8)),
            ("B", 1, _daily(date(2026, 3, 2), "B1"), _ts(8)),
            ("A", 2, _daily(date(2026, 3, 1), "A2"), _ts(9)),
            ("A", 3, _daily(date(2026, 3, 1), "A3"), _ts(10)),
            ("B", 2, _daily(date(2026, 3, 2), "B2"), _ts(11)),
        ]
        async with db.transaction() as session:
            for doc_id, rev, doc, created in docs:
                session.add(MemoryDocumentVersionRow(
                    document_id=doc_id, revision=rev, kind="daily",
                    parent_revision=rev - 1 if rev > 1 else None,
                    content_hash=doc.content_hash(), document_json=doc.to_json(),
                    format_version=1, created_at=created,
                ))
            updater = SnapshotUpdating(session)
            assert await updater.run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "A", 1, memory_date=date(2026, 3, 1), updated_at=_ts(8)),
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "B", 1, memory_date=date(2026, 3, 2), updated_at=_ts(8)),
            ], _ts(8)) == 1
            assert await updater.run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "A", 2, memory_date=date(2026, 3, 1), updated_at=_ts(9)),
            ], _ts(9)) == 2
            assert await updater.run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "A", 3, memory_date=date(2026, 3, 1), updated_at=_ts(10)),
            ], _ts(10)) == 3
            assert await updater.run("c1", [
                MemorySnapshotChange(SnapshotMemoryType.DAILY, "B", 2, memory_date=date(2026, 3, 2), updated_at=_ts(11)),
            ], _ts(11)) == 4

        # 恰好 24 小时（次日 09:00:00）：A@1 恰好满 24h，必须保留
        exact_24h = _ts(9) + timedelta(hours=24)
        res_exact = await service.cleanup_snapshot_history("c1", now=exact_24h)
        assert res_exact.deleted_rows == 0
        assert res_exact.oldest_available_version == 0

        # 超过 24 小时后（次日 12:00:00）：所有 3 条历史区间均超 24h
        after_all = _ts(12) + timedelta(hours=24)

        # 未接入引用查询和引用查询失败时，都不可删除历史。
        readonly = build_memory_snapshot_service(db)
        assert (await readonly.cleanup_snapshot_history("c1", now=after_all)).deleted_rows == 0

        async def unavailable(character_id: str) -> int | None:
            raise TimeoutError(character_id)

        with pytest.raises(TimeoutError):
            await build_memory_snapshot_service(db, read_earliest_pinned_version=unavailable).cleanup_snapshot_history(
                "c1", now=after_all,
            )

        # 1) 存在初始化中任务（回调返回 0）→ 保守跳过
        earliest_version = 0
        res_init = await service.cleanup_snapshot_history("c1", now=after_all)
        assert res_init.deleted_rows == 0
        assert res_init.oldest_available_version == 0

        # 2) 最早活跃召回依赖版本 3 → 只删 [1,2) 和 [2,3)，保留 [1,4) 以保护版本 3
        earliest_version = 3
        res_v3 = await service.cleanup_snapshot_history("c1", now=after_all)
        assert res_v3.deleted_rows == 2
        assert res_v3.oldest_available_version == 3

        # v1/v2 已被清理不可读；v3 仍完整可读（A@3 与 B@1）
        with pytest.raises(SnapshotUnavailableError):
            await service.list_snapshot_dailies("c1", 2)
        v3_page = await service.list_snapshot_dailies("c1", 3)
        assert [(i.document_id, i.revision) for i in v3_page.items] == [("B", 1), ("A", 3)]

        # 3) 释放活跃引用（回调返回 None）→ [1,4) 被回收，oldest_available_version 推进到 4
        earliest_version = None
        res_v4 = await service.cleanup_snapshot_history("c1", now=after_all)
        assert res_v4.deleted_rows == 1
        assert res_v4.oldest_available_version == 4

        with pytest.raises(SnapshotUnavailableError):
            await service.list_snapshot_dailies("c1", 3)
        v4_page = await service.list_snapshot_dailies("c1", 4)
        assert [(i.document_id, i.revision) for i in v4_page.items] == [("B", 2), ("A", 3)]


async def test_query_plans_use_snapshot_indexes_and_single_update_is_constant(tmp_path):
    """验证日期目录、主题更新目录和清理查询均命中设计索引，且大目录下单篇续写只写 2 行。"""
    async with open_sqlite(tmp_path / "scale.db") as db:
        await migrate(db)
        base_day = date(2024, 1, 1)
        t0 = _ts(8)

        # 批量写入 1,000 条正式目录项（500 日记 + 500 主题）
        async with db.transaction() as session:
            updater = SnapshotUpdating(session)
            changes = [
                MemorySnapshotChange(
                    SnapshotMemoryType.DAILY, f"d-{i:04d}", 1,
                    memory_date=base_day + timedelta(days=i), updated_at=t0,
                )
                for i in range(500)
            ] + [
                MemorySnapshotChange(
                    SnapshotMemoryType.TOPIC, f"t-{i:04d}", 1,
                    updated_at=t0 + timedelta(seconds=i),
                )
                for i in range(500)
            ]
            assert await updater.run("c1", changes, t0) == 1

        # 单篇续写只增加 1 条新行并关闭 1 条旧行（总行数 1000 -> 1001）
        async with db.transaction() as session:
            v2 = await SnapshotUpdating(session).run("c1", [
                MemorySnapshotChange(
                    SnapshotMemoryType.TOPIC, "t-0001", 2,
                    updated_at=t0 + timedelta(hours=1),
                ),
            ], t0 + timedelta(hours=1))
        assert v2 == 2

        async with db.db_session() as session:
            total = len((await session.scalars(select(MemorySnapshotRow))).all())
            assert total == 1001

            # 验证三个核心查询的 EXPLAIN QUERY PLAN 全部命中对应索引
            plan_date = " ".join(
                str(r[3]) for r in (await session.execute(text(
                    "EXPLAIN QUERY PLAN "
                    "SELECT document_id, revision, memory_date, updated_at "
                    "FROM memory_snapshots "
                    "WHERE character_id = 'c1' AND memory_type = 'daily' "
                    "  AND linked_topic_id IS NULL "
                    "  AND valid_from <= 2 AND (valid_until IS NULL OR valid_until > 2) "
                    "ORDER BY memory_date DESC, document_id DESC LIMIT 20"
                ))).all()
            )
            assert "ix_memory_snapshots_date" in plan_date

            plan_topic = " ".join(
                str(r[3]) for r in (await session.execute(text(
                    "EXPLAIN QUERY PLAN "
                    "SELECT document_id, revision, updated_at "
                    "FROM memory_snapshots "
                    "WHERE character_id = 'c1' AND memory_type = 'topic' "
                    "  AND linked_topic_id IS NULL "
                    "  AND valid_from <= 2 AND (valid_until IS NULL OR valid_until > 2) "
                    "ORDER BY updated_at DESC, document_id DESC LIMIT 20"
                ))).all()
            )
            assert "ix_memory_snapshots_updated" in plan_topic

            plan_cleanup = " ".join(
                str(r[3]) for r in (await session.execute(text(
                    "EXPLAIN QUERY PLAN "
                    "SELECT memory_type, document_id, valid_from, valid_until "
                    "FROM memory_snapshots "
                    "WHERE character_id = 'c1' AND valid_until IS NOT NULL "
                    "  AND valid_until <= 2 AND invalidated_at < '2026-03-22T00:00:00+00:00' "
                    "ORDER BY valid_until ASC LIMIT 500"
                ))).all()
            )
            assert "ix_memory_snapshots_cleanup" in plan_cleanup
