"""验证角色记忆目录快照表结构、约束、已有库幂等迁移与逐版区间查询。"""

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from features.memory import MEMORY_SCHEMA, migrate
from features.memory.script.module_db_schema import _V19
from features.memory.store.orm_models import (
    MemoryDailyRow, MemoryDocumentVersionRow, MemoryEventCardRow,
    MemoryEventDeltaRow, MemorySnapshotRow, MemorySnapshotVersionRow, MemoryTopicRow,
)
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite


def _ts(hour: int) -> datetime:
    return datetime(2026, 3, 15, hour, 0, tzinfo=timezone.utc)


def _schema_up_to(version: int) -> ModuleSchema:
    return ModuleSchema(name=MEMORY_SCHEMA.name, versions=MEMORY_SCHEMA.versions[:version])


async def test_empty_db_migrates_to_v19(tmp_path):
    async with open_sqlite(tmp_path / "empty.db") as db:
        await migrate(db)
        async with db.db_session() as session:
            versions = (await session.scalars(select(MemorySnapshotVersionRow))).all()
            rows = (await session.scalars(select(MemorySnapshotRow))).all()
            assert versions == []
            assert rows == []


async def test_v19_backfills_existing_formal_memories_idempotently(tmp_path):
    async with open_sqlite(tmp_path / "legacy.db") as db:
        await SchemaMigrator(db).apply((_schema_up_to(18),))

        async with db.transaction() as session:
            # 1. 正式日记 A
            session.add(MemoryDailyRow(
                document_id="daily-a", character_id="char-1", memory_date=date(2026, 3, 10),
                title="晴天", current_revision=2, content_hash="h-da2",
                published_at=_ts(8), created_at=_ts(7), updated_at=_ts(8),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="daily-a", revision=2, kind="daily", parent_revision=1,
                content_hash="h-da2", document_json={"title": "晴天"}, format_version=1,
                created_at=_ts(8),
            ))

            # 2. 独立事件 B (staged + 有正式版本)
            session.add(MemoryEventCardRow(
                card_id="card-b", character_id="char-1", name="买麦", state="staged",
                current_revision=1, content_hash="h-cb1", acquire_date=date(2026, 3, 11),
                published_at=_ts(9), created_at=_ts(9), updated_at=_ts(9),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="card-b", revision=1, kind="event", parent_revision=None,
                content_hash="h-cb1", document_json={"name": "买麦"}, format_version=1,
                created_at=_ts(9),
            ))

            # 3. 未发布草稿卡 (staged 但 current_revision 为空) 和废弃卡 (discarded) -> 不应进入快照
            session.add(MemoryEventCardRow(
                card_id="card-draft", character_id="char-1", name="草稿", state="staged",
                current_revision=None, content_hash=None, acquire_date=date(2026, 3, 11),
                created_at=_ts(9), updated_at=_ts(9),
            ))
            session.add(MemoryEventCardRow(
                card_id="card-dead", character_id="char-1", name="废弃", state="discarded",
                current_revision=1, content_hash="h-cd1", acquire_date=date(2026, 3, 11),
                published_at=_ts(9), created_at=_ts(9), updated_at=_ts(9),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="card-dead", revision=1, kind="event", parent_revision=None,
                content_hash="h-cd1", document_json={"name": "废弃"}, format_version=1,
                created_at=_ts(9),
            ))

            # 4. 正式主题 D
            session.add(MemoryTopicRow(
                topic_id="topic-d", character_id="char-1", name="面试", current_revision=3,
                content_hash="h-td3", published_at=_ts(12), created_at=_ts(10), updated_at=_ts(12),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="topic-d", revision=3, kind="topic", parent_revision=2,
                content_hash="h-td3", document_json={"topic": "面试"}, format_version=1,
                created_at=_ts(12),
            ))

            # 5. 已绑定卡 E：rev=1 已结算到 topic-d，随后又产生了 rev=2 的 pending 增量 -> 快照只能用 rev=1
            session.add(MemoryEventCardRow(
                card_id="card-e", character_id="char-1", name="一面", state="linked",
                current_revision=2, content_hash="h-ce2", linked_topic_id="topic-d",
                acquire_date=date(2026, 3, 12), published_at=_ts(13), created_at=_ts(10), updated_at=_ts(13),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="card-e", revision=1, kind="event", parent_revision=None,
                content_hash="h-ce1", document_json={"name": "一面"}, format_version=1,
                created_at=_ts(10),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="card-e", revision=2, kind="event", parent_revision=1,
                content_hash="h-ce2", document_json={"name": "一面补充"}, format_version=1,
                created_at=_ts(13),
            ))
            session.add(MemoryEventDeltaRow(
                delta_id="delta-e1", character_id="char-1", card_id="card-e",
                acquire_date=date(2026, 3, 12), source_window_id="w1", source_job_id="j1",
                prev_revision=None, next_revision=1, delta_kind="create", changes_json={},
                settlement_state="integrated", settled_topic_id="topic-d",
                settled_at=_ts(11), created_at=_ts(10),
            ))
            session.add(MemoryEventDeltaRow(
                delta_id="delta-e2", character_id="char-1", card_id="card-e",
                acquire_date=date(2026, 3, 12), source_window_id="w2", source_job_id="j2",
                prev_revision=1, next_revision=2, delta_kind="update", changes_json={},
                settlement_state="pending", created_at=_ts(13),
            ))

            # 6. 无法证明已结算版本的已绑定卡 F（无 integrated/evidence_only delta）-> 跳过映射并记录告警
            session.add(MemoryEventCardRow(
                card_id="card-f", character_id="char-1", name="旧绑定卡", state="linked",
                current_revision=1, content_hash="h-cf1", linked_topic_id="topic-d",
                acquire_date=date(2026, 3, 12), published_at=_ts(10), created_at=_ts(10), updated_at=_ts(10),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="card-f", revision=1, kind="event", parent_revision=None,
                content_hash="h-cf1", document_json={"name": "旧绑定卡"}, format_version=1,
                created_at=_ts(10),
            ))

        # 升级到 V19
        await migrate(db)

        async with db.db_session() as session:
            ver = await session.get(MemorySnapshotVersionRow, "char-1")
            assert ver is not None
            assert ver.current_version == 1
            assert ver.oldest_available_version == 1
            assert ver.migration_warnings_json == ["card-f"]

            rows = (await session.scalars(
                select(MemorySnapshotRow)
                .where(MemorySnapshotRow.character_id == "char-1")
                .order_by(MemorySnapshotRow.memory_type, MemorySnapshotRow.document_id)
            )).all()
            summary = [
                (r.memory_type, r.document_id, r.revision, r.valid_from, r.valid_until, r.linked_topic_id)
                for r in rows
            ]
            assert summary == [
                ("daily", "daily-a", 2, 1, None, None),
                ("event", "card-b", 1, 1, None, None),
                ("event", "card-e", 1, 1, None, "topic-d"),
                ("topic", "topic-d", 3, 1, None, None),
            ]

        # 模拟重复执行 _V19：不得报错、不得产生重复区间
        async with db.transaction() as session:
            for stmt in _V19:
                await session.execute(text(stmt))

        async with db.db_session() as session:
            rows_after = (await session.scalars(
                select(MemorySnapshotRow).where(MemorySnapshotRow.character_id == "char-1")
            )).all()
            assert len(rows_after) == 4


async def test_four_publish_versions_and_constraints(tmp_path):
    """复现计划第 1 节四次发布，逐版核对独立目录与关联映射，并检验约束。"""
    async with open_sqlite(tmp_path / "intervals.db") as db:
        await migrate(db)
        async with db.transaction() as session:
            session.add(MemorySnapshotVersionRow(
                character_id="c1", current_version=4, oldest_available_version=1, updated_at=_ts(12),
            ))
            session.add_all([
                MemorySnapshotRow(
                    character_id="c1", memory_type="daily", document_id="A", revision=1,
                    valid_from=1, valid_until=2, invalidated_at=_ts(9),
                    memory_date=date(2026, 3, 1), updated_at=_ts(8),
                ),
                MemorySnapshotRow(
                    character_id="c1", memory_type="daily", document_id="A", revision=2,
                    valid_from=2, valid_until=None, invalidated_at=None,
                    memory_date=date(2026, 3, 1), updated_at=_ts(9),
                ),
                MemorySnapshotRow(
                    character_id="c1", memory_type="event", document_id="B", revision=1,
                    valid_from=1, valid_until=4, invalidated_at=_ts(12),
                    memory_date=date(2026, 3, 2), updated_at=_ts(8),
                ),
                MemorySnapshotRow(
                    character_id="c1", memory_type="event", document_id="C", revision=1,
                    valid_from=1, valid_until=None, invalidated_at=None,
                    memory_date=date(2026, 3, 2), updated_at=_ts(8),
                ),
                MemorySnapshotRow(
                    character_id="c1", memory_type="topic", document_id="D", revision=1,
                    valid_from=1, valid_until=4, invalidated_at=_ts(12),
                    memory_date=None, updated_at=_ts(8),
                ),
                MemorySnapshotRow(
                    character_id="c1", memory_type="event", document_id="E", revision=1,
                    valid_from=3, valid_until=4, invalidated_at=_ts(12),
                    memory_date=date(2026, 3, 3), updated_at=_ts(10),
                ),
                MemorySnapshotRow(
                    character_id="c1", memory_type="topic", document_id="D", revision=2,
                    valid_from=4, valid_until=None, invalidated_at=None,
                    memory_date=None, updated_at=_ts(12),
                ),
                MemorySnapshotRow(
                    character_id="c1", memory_type="event", document_id="B", revision=1,
                    valid_from=4, valid_until=None, invalidated_at=None,
                    linked_topic_id="D", memory_date=date(2026, 3, 2), updated_at=_ts(12),
                ),
                MemorySnapshotRow(
                    character_id="c1", memory_type="event", document_id="E", revision=1,
                    valid_from=4, valid_until=None, invalidated_at=None,
                    linked_topic_id="D", memory_date=date(2026, 3, 3), updated_at=_ts(12),
                ),
            ])

        async def query_version(v: int) -> tuple[list[tuple[str, int]], list[tuple[str, int, str]]]:
            async with db.db_session() as session:
                rows = (await session.scalars(
                    select(MemorySnapshotRow)
                    .where(
                        MemorySnapshotRow.character_id == "c1",
                        MemorySnapshotRow.valid_from <= v,
                        (MemorySnapshotRow.valid_until.is_(None)) | (MemorySnapshotRow.valid_until > v),
                    )
                    .order_by(MemorySnapshotRow.document_id)
                )).all()
            readable = [(r.document_id, r.revision) for r in rows if r.linked_topic_id is None]
            linked = [(r.document_id, r.revision, r.linked_topic_id) for r in rows if r.linked_topic_id is not None]
            return readable, linked

        assert await query_version(1) == ([("A", 1), ("B", 1), ("C", 1), ("D", 1)], [])
        assert await query_version(2) == ([("A", 2), ("B", 1), ("C", 1), ("D", 1)], [])
        assert await query_version(3) == ([("A", 2), ("B", 1), ("C", 1), ("D", 1), ("E", 1)], [])
        assert await query_version(4) == ([("A", 2), ("C", 1), ("D", 2)], [("B", 1, "D"), ("E", 1, "D")])

        # 约束 1：同一文档不能同时有两条 valid_until IS NULL 的活跃行
        with pytest.raises(IntegrityError):
            async with db.transaction() as session:
                session.add(MemorySnapshotRow(
                    character_id="c1", memory_type="daily", document_id="A", revision=3,
                    valid_from=5, valid_until=None, invalidated_at=None,
                    memory_date=date(2026, 3, 1), updated_at=_ts(14),
                ))

        # 约束 2：valid_until 和 invalidated_at 必须同时为空或同时有值
        with pytest.raises(IntegrityError):
            async with db.transaction() as session:
                session.add(MemorySnapshotRow(
                    character_id="c1", memory_type="topic", document_id="T-bad", revision=1,
                    valid_from=1, valid_until=2, invalidated_at=None,
                    memory_date=None, updated_at=_ts(14),
                ))

        # 约束 3：非 event 不能设置 linked_topic_id
        with pytest.raises(IntegrityError):
            async with db.transaction() as session:
                session.add(MemorySnapshotRow(
                    character_id="c1", memory_type="daily", document_id="D-bad", revision=1,
                    valid_from=1, valid_until=None, invalidated_at=None,
                    linked_topic_id="D", memory_date=date(2026, 3, 1), updated_at=_ts(14),
                ))
