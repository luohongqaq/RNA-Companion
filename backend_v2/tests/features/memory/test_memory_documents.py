"""验证三链正文表：唯一键、版本追加、状态约束与版本号只增。"""

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from features.memory import MEMORY_SCHEMA, migrate
from features.memory.domain.daily.document import DailyDocument
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import (
    MemoryDailyRow, MemoryDocumentVersionRow, MemoryEventCardRow, MemoryJobRow,
)
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite
from shared.errors import StoredPayloadError
from shared.ids import IdGenerator


def now() -> datetime:
    """返回一个带时区的固定时间。"""
    return datetime(2026, 1, 3, 12, tzinfo=timezone.utc)


def daily_values(**overrides) -> dict:
    """造一行正式日记。"""
    values = {
        "document_id": "d1",
        "character_id": "c1",
        "memory_date": date(2026, 1, 3),
        "title": "雨停的那天",
        "current_revision": 1,
        "content_hash": "hash-1",
        "published_at": now(),
        "created_at": now(),
        "updated_at": now(),
    }
    values.update(overrides)
    return values


def card_values(**overrides) -> dict:
    """造一行事件卡片。"""
    values = {
        "card_id": "c1",
        "character_id": "c1",
        "name": "跨天事件合并",
        "state": "staged",
        "forgetfulness": 1,
        "created_at": now(),
        "updated_at": now(),
    }
    values.update(overrides)
    return values


def version_values(**overrides) -> dict:
    """造一行正文版本。"""
    values = {
        "document_id": "d1",
        "revision": 1,
        "kind": "daily",
        "content_hash": "hash-1",
        "document_json": {"title": "雨停的那天"},
        "format_version": 1,
        "created_at": now(),
    }
    values.update(overrides)
    return values


def daily_document() -> DailyDocument:
    return DailyDocument.from_stored({
        "memory_date": "2026-01-03",
        "source_window_ids": ["w1", "w2"],
        "title": "雨停的那天",
        "profile_facts": [{
            "kind": "preference", "text": "喜欢靠窗的位置。",
            "source_turn_ids": ["t1"], "evidence_quotes": ["我坐窗边吧"],
        }],
    })


async def test_read_published_daily_follows_pointer_and_preserves_evidence(tmp_path):
    document = daily_document()
    digest = document.content_hash()
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        async with database.transaction() as session:
            session.add(MemoryDailyRow(**daily_values(current_revision=2, content_hash=digest)))
            session.add(MemoryDocumentVersionRow(**version_values()))
            session.add(MemoryDocumentVersionRow(**version_values(
                revision=2, content_hash=digest, document_json=document.to_json(),
            )))
            session.add(MemoryDocumentVersionRow(**version_values(revision=3)))
        assert await store.read_published_daily("c2", document.memory_date) is None
        assert await store.read_published_daily("c1", date(2026, 1, 4)) is None
        base = await store.read_published_daily("c1", document.memory_date)
        assert (base.document_id, base.revision, base.content_hash) == ("d1", 2, digest)
        assert base.document == document


@pytest.mark.parametrize("changes", [
    {"revision": 2},
    {"kind": "event"},
    {"format_version": 99},
    {"document_json": {}},
    {"content_hash": "wrong"},
    {"document_json": {**daily_document().to_json(), "source_window_ids": ["w2"]}},
    {"document_json": {**daily_document().to_json(), "memory_date": "2026-01-04"}},
    {"document_json": {**daily_document().to_json(), "title": "另一天"}},
])
async def test_corrupt_daily_never_becomes_a_blank_base(tmp_path, changes):
    document = daily_document()
    digest = document.content_hash()
    body = version_values(content_hash=digest, document_json=document.to_json())
    body.update(changes)
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryDailyRow(**daily_values(content_hash=digest)))
            session.add(MemoryDocumentVersionRow(**body))
        with pytest.raises(StoredPayloadError):
            await SQLiteMemoryStore(database).read_published_daily("c1", document.memory_date)


async def test_a_character_has_one_daily_per_date(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryDailyRow(**daily_values()))
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(MemoryDailyRow(**daily_values(document_id="d2")))
        async with database.transaction() as session:
            session.add(MemoryDailyRow(**daily_values(
                document_id="d3", memory_date=date(2026, 1, 4),
            )))


async def test_versions_append_per_document_and_revision(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryDocumentVersionRow(**version_values()))
            session.add(MemoryDocumentVersionRow(**version_values(revision=2)))
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(MemoryDocumentVersionRow(**version_values(content_hash="hash-9")))


async def test_versions_of_every_kind_share_one_table(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryDocumentVersionRow(**version_values()))
            session.add(MemoryDocumentVersionRow(**version_values(
                document_id="o1", kind="event",
            )))
        async with database.db_session() as session:
            rows = (await session.execute(
                select(MemoryDocumentVersionRow.kind).order_by(MemoryDocumentVersionRow.kind)
            )).scalars().all()

    assert rows == ["daily", "event"]


async def test_an_unknown_document_kind_is_rejected(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(MemoryDocumentVersionRow(**version_values(kind="review")))


async def test_a_card_state_must_be_known(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        with pytest.raises(IntegrityError):
            async with database.transaction() as session:
                session.add(MemoryEventCardRow(**card_values(state="pending")))


async def test_a_staged_card_has_no_published_version_yet(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await migrate(database)
        async with database.transaction() as session:
            session.add(MemoryEventCardRow(**card_values()))
        async with database.db_session() as session:
            row = await session.get(MemoryEventCardRow, "c1")

    assert row.state == "staged"
    assert row.current_revision is None
    assert row.content_hash is None
    assert row.linked_topic_id is None


async def test_the_upgrade_keeps_existing_jobs(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((
            ModuleSchema(name="memory", versions=MEMORY_SCHEMA.versions[:6]),
        ))
        moment = now()
        async with database.transaction() as session:
            await session.execute(MemoryJobRow.__table__.insert().values(
                job_id=IdGenerator.new("memory_job"), job_type="create_daily",
                character_id="c1", window_id="w1", scope="production",
                stage="generate", state="ready", dedupe_key="2026-01-03",
                target_key="c1:2026-01-03", serial_key="c1:2026-01-03",
                priority=0, attempt=0, failure_count=0,
                available_at=moment, created_at=moment, updated_at=moment,
            ))
        await migrate(database)
        async with database.db_session() as session:
            jobs = (await session.execute(select(MemoryJobRow.window_id))).scalars().all()

    assert jobs == ["w1"]
