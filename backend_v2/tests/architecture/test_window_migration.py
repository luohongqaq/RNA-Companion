"""用改名前的真实表结构验证跨模块升级与历史数据恢复。"""

import json
from dataclasses import replace

from sqlalchemy import text

from features.context_compaction import migrate as migrate_compaction
from features.context_compaction.compaction_store_sqlite import SQLiteCompactionStore
from features.context_compaction.script.module_db_schema import COMPACTION_SCHEMA
from features.conversation import CONVERSATION_SCHEMA
from features.conversation.conversation_store_sqlite import SQLiteConversationStore
from features.memory import MEMORY_SCHEMA
from infrastructure.sqlite import SchemaMigrator, open_sqlite


async def test_upgrade_window_references(tmp_path):
    async with open_sqlite(tmp_path / "legacy.db") as database:
        migrator = SchemaMigrator(database)
        await migrator.apply((
            replace(CONVERSATION_SCHEMA, versions=CONVERSATION_SCHEMA.versions[:22]),
            replace(COMPACTION_SCHEMA, versions=COMPACTION_SCHEMA.versions[:1], rebuilds=()),
            replace(MEMORY_SCHEMA, versions=MEMORY_SCHEMA.versions[:1]),
        ))
        ref = {"turn_id": "t", "revision": 1, "session_id": "session_1"}
        values = {
            "now": "2026-01-01T00:00:00+00:00",
            "summary": json.dumps({"commitments": [{"source_refs": [ref]}]}),
            "payload": json.dumps({"session_id": "session_1", "predecessor_session_id": "old"}),
        }
        async with database.transaction() as session:
            for statement in (
                "INSERT INTO conversations VALUES ('c','char',:now,NULL,NULL)",
                """INSERT INTO sessions (session_id,conversation_id,session_seq,status,created_at)
                   VALUES ('session_1','c',2,'current',:now)""",
                """INSERT INTO conversation_events (conversation_id,kind,payload_json,created_at)
                   VALUES ('c','handoff_ready',:payload,:now)""",
                """INSERT INTO context_jobs (job_id,session_id,frozen_through_turn_seq,state,
                   available_at,created_at,updated_at) VALUES ('j','session_1',1,'done',:now,:now,:now)""",
                """INSERT INTO context_snapshots VALUES
                   ('s','session_1','j','原文',1,1,'hash','ready',:now,NULL,:summary)""",
                """INSERT INTO memory_registrations (session_id,chain,character_id,registered_at)
                   VALUES ('session_1','topic','char',:now)""",
                """INSERT INTO memory_jobs (job_id,job_type,character_id,session_id,stage,state,
                   dedupe_key,target_key,serial_key,available_at,created_at,updated_at)
                   VALUES ('m','publish_topic_session','char','session_1','publish','ready',
                           'key','target','serial',:now,:now,:now)""",
            ):
                await session.execute(text(statement), values)

        for _ in range(2):
            await migrator.apply((CONVERSATION_SCHEMA,))
            await migrate_compaction(database)
            await migrator.apply((MEMORY_SCHEMA,))

        async with database.db_session() as session:
            assert (await session.execute(text("PRAGMA foreign_key_check"))).all() == []
            assert (await session.execute(text(
                "SELECT window_id, job_type, dedupe_key FROM memory_jobs JOIN memory_registrations USING (window_id)"
            ))).one() == ("session_1", "publish_topic_window", "key")
        event, = await SQLiteConversationStore(database).list_events("c", 0, 10)
        assert event.payload == {"window_id": "session_1", "predecessor_window_id": "old"}
        snapshot = await SQLiteCompactionStore(database).read_summary_snapshot("session_1")
        assert snapshot.summary_text == "原文" and snapshot.content_hash == "hash"
        assert snapshot.summary_json["commitments"][0]["source_refs"] == [
            {"turn_id": "t", "revision": 1, "window_id": "session_1"}
        ]
