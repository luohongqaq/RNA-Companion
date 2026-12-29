"""定义压缩任务与摘要快照的数据库迁移。

应用启动时先检查旧版对话库留下的快照表，必要时补齐结构化摘要列，
再由 SQLite 迁移机制登记压缩模块的版本。任务推进与摘要发布留给运行期仓储。
"""

from sqlalchemy import text

from infrastructure.sqlite import ModuleSchema, SQLiteDatabase, SchemaMigrator


_V1 = (
    """
    CREATE TABLE IF NOT EXISTS context_jobs (
        job_id                  TEXT PRIMARY KEY,
        session_id              TEXT NOT NULL REFERENCES sessions(session_id),
        frozen_through_turn_seq INTEGER NOT NULL,
        state                   TEXT NOT NULL CHECK (
            state IN ('ready', 'running', 'done', 'failed', 'obsolete', 'cancelled')
        ),
        available_at            TEXT NOT NULL,
        lease_until             TEXT,
        retry_count             INTEGER NOT NULL DEFAULT 0,
        failure_count           INTEGER NOT NULL DEFAULT 0,
        failure_json            TEXT,
        created_at              TEXT NOT NULL,
        updated_at              TEXT NOT NULL,
        finished_at             TEXT,
        UNIQUE (session_id, frozen_through_turn_seq)
    )
    """,
    # 同一个窗口最多一个没跑完的摘要任务：水位反复越过 80% 也只登记一次。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_context_jobs_live
        ON context_jobs(session_id) WHERE state IN ('ready', 'running')
    """,
    # 后台扫描候选：状态 → 到期时间 → 创建顺序。
    """
    CREATE INDEX IF NOT EXISTS ix_context_jobs_ready
        ON context_jobs(state, available_at, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS context_snapshots (
        snapshot_id      TEXT PRIMARY KEY,
        session_id       TEXT NOT NULL REFERENCES sessions(session_id),
        job_id           TEXT NOT NULL REFERENCES context_jobs(job_id),
        summary_text     TEXT NOT NULL,
        from_turn_seq    INTEGER NOT NULL,
        through_turn_seq INTEGER NOT NULL,
        content_hash     TEXT NOT NULL,
        state            TEXT NOT NULL CHECK (state IN ('ready', 'adopted', 'discarded')),
        created_at       TEXT NOT NULL,
        adopted_at       TEXT,
        summary_json     TEXT,
        UNIQUE (session_id, through_turn_seq)
    )
    """,
)

# 旧库外键已随对话 V23 更新，空库此时才建 V1，仍指向旧表。
# 统一按新外键重建两张表。先复制父表，再复制快照，最后按相反顺序清理旧表。
_V2 = (
    "ALTER TABLE context_snapshots RENAME TO old_context_snapshots",
    "ALTER TABLE context_jobs RENAME TO old_context_jobs",
    _V1[0].replace("sessions(session_id)", "windows(window_id)").replace("session_id", "window_id"),
    _V1[3].replace("sessions(session_id)", "windows(window_id)").replace("session_id", "window_id"),
    """INSERT INTO context_jobs
       SELECT job_id, session_id, frozen_through_turn_seq, state, available_at, lease_until,
              retry_count, failure_count, failure_json, created_at, updated_at, finished_at
       FROM old_context_jobs""",
    """INSERT INTO context_snapshots
       SELECT snapshot_id, session_id, job_id, summary_text, from_turn_seq, through_turn_seq,
              content_hash, state, created_at, adopted_at, summary_json
       FROM old_context_snapshots""",
    "DROP TABLE old_context_snapshots",
    "DROP TABLE old_context_jobs",
    _V1[1].replace("session_id", "window_id"),
    _V1[2],
)

# 保存发起封存的请求标识，跨重启选择短重试策略并精确通知原请求。
_V3 = ("ALTER TABLE context_jobs ADD COLUMN seal_request_id TEXT",)

COMPACTION_SCHEMA = ModuleSchema(name="context_compaction", versions=(_V1, _V2, _V3), rebuilds=(2,))


async def migrate(database: SQLiteDatabase) -> None:
    """原地认领旧版压缩表，再登记压缩模块的表版本。"""
    async with database.transaction() as session:
        columns = (await session.execute(text("PRAGMA table_info(context_snapshots)"))).all()
        # 对话第 14 版已有快照表，第 15 版才补上结构化摘要字段。
        if columns and all(column[1] != "summary_json" for column in columns):
            await session.execute(text("ALTER TABLE context_snapshots ADD COLUMN summary_json TEXT"))
    await SchemaMigrator(database).apply((COMPACTION_SCHEMA,))
