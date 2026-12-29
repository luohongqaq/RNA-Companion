"""定义在线记忆召回模块的数据库迁移与表结构。

由 `app/assembly.py` 在应用启动开放流量前调用。当前包含四张表：
`turn_recall_progress` 保存单回合召回的运行状态、快照锚点、编号表与最终结果；
`recall_branch_progress` 按 `(recall_id, branch)` 隔离保存各并发选材分支的进度与降级状态；
`recall_steps` 按 `(recall_id, branch, step_index)` 保存各分支每步模型输出及工具调用摘要；
`recall_tool_cache` 按 `(character_id, snapshot_version, tool_name, args_hash)`
缓存不依赖临时编号的底层工具结果，供跨回合直接复用。
"""

from infrastructure.sqlite import ModuleSchema, SQLiteDatabase, SchemaMigrator


_V1 = (
    """
    CREATE TABLE IF NOT EXISTS turn_recall_progress (
        recall_id           TEXT PRIMARY KEY,
        character_id        TEXT NOT NULL,
        conversation_id     TEXT NOT NULL,
        turn_id             TEXT NOT NULL,
        input_version       INTEGER NOT NULL,
        job_id              TEXT NOT NULL,
        retry_count         INTEGER NOT NULL DEFAULT 0,
        execution_epoch     INTEGER NOT NULL DEFAULT 1,
        run_status          TEXT NOT NULL CHECK (
            run_status IN ('running', 'completed', 'cancelled')
        ),
        stage               TEXT NOT NULL CHECK (
            stage IN ('initializing', 'preflight', 'exploring', 'summarizing')
        ),
        snapshot_version    INTEGER,
        search_deadline_at  TEXT NOT NULL,
        query_json          TEXT,
        item_numbering_json TEXT,
        cursor_table_json   TEXT,
        selection_json      TEXT,
        result_status       TEXT CHECK (
            result_status IS NULL OR result_status IN ('ready', 'empty', 'incomplete')
        ),
        reason              TEXT CHECK (
            reason IS NULL OR reason IN (
                'no_memory_needed', 'selected', 'no_relevant_memory', 'empty_store', 'incomplete'
            )
        ),
        summary_text        TEXT,
        error_type          TEXT,
        error_message       TEXT,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL,
        completed_at        TEXT,
        UNIQUE (character_id, conversation_id, turn_id, input_version)
    )
    """,
    # 供 Memory 定期清理快照历史时毫秒级查询角色最早活跃依赖版本。
    """
    CREATE INDEX IF NOT EXISTS ix_turn_recall_progress_pinned
        ON turn_recall_progress(character_id, run_status, snapshot_version)
    """,
    # 供跨对话回合读取最近 3 个回合的召回轨迹与按回合回取结果，无需外传 recall_id。
    """
    CREATE INDEX IF NOT EXISTS ix_turn_recall_progress_turn
        ON turn_recall_progress(conversation_id, turn_id, input_version)
    """,
    # 供孤儿回收任务快速扫描超期滞留的 running 记录。
    """
    CREATE INDEX IF NOT EXISTS ix_turn_recall_progress_running_deadline
        ON turn_recall_progress(run_status, search_deadline_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS recall_steps (
        recall_id              TEXT NOT NULL REFERENCES turn_recall_progress(recall_id) ON DELETE CASCADE,
        step_index             INTEGER NOT NULL,
        assistant_output_json  TEXT NOT NULL,
        tool_executions_json   TEXT NOT NULL,
        created_at             TEXT NOT NULL,
        PRIMARY KEY (recall_id, step_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recall_tool_cache (
        character_id      TEXT NOT NULL,
        snapshot_version  INTEGER NOT NULL,
        tool_name         TEXT NOT NULL,
        args_hash         TEXT NOT NULL,
        args_json         TEXT NOT NULL,
        payload_json      TEXT NOT NULL,
        created_at        TEXT NOT NULL,
        PRIMARY KEY (character_id, snapshot_version, tool_name, args_hash)
    )
    """,
    # 供快照水位推进后按版本区间清理过期的跨回合工具缓存。
    """
    CREATE INDEX IF NOT EXISTS ix_recall_tool_cache_version
        ON recall_tool_cache(character_id, snapshot_version)
    """,
)

_V2 = (
    # SQLite 不支持 ALTER TABLE 修改主键：重建 recall_steps 升级主键为 (recall_id, branch, step_index)，
    # 历史单路步骤统一迁移为 branch='memory'。
    """
    CREATE TABLE recall_steps_new (
        recall_id              TEXT NOT NULL REFERENCES turn_recall_progress(recall_id) ON DELETE CASCADE,
        branch                 TEXT NOT NULL DEFAULT 'memory',
        step_index             INTEGER NOT NULL,
        assistant_output_json  TEXT NOT NULL,
        tool_executions_json   TEXT NOT NULL,
        created_at             TEXT NOT NULL,
        PRIMARY KEY (recall_id, branch, step_index)
    )
    """,
    """
    INSERT INTO recall_steps_new (
        recall_id, branch, step_index, assistant_output_json, tool_executions_json, created_at
    )
    SELECT recall_id, 'memory', step_index, assistant_output_json, tool_executions_json, created_at
    FROM recall_steps
    """,
    "DROP TABLE recall_steps",
    "ALTER TABLE recall_steps_new RENAME TO recall_steps",
    # 新增并发选材分支进度子表，各分支独立读写各自 (recall_id, branch) 行，互不覆盖。
    """
    CREATE TABLE IF NOT EXISTS recall_branch_progress (
        recall_id            TEXT NOT NULL REFERENCES turn_recall_progress(recall_id) ON DELETE CASCADE,
        branch               TEXT NOT NULL,
        stage                TEXT NOT NULL CHECK (
            stage IN ('initializing', 'preflight', 'exploring', 'summarizing')
        ),
        item_numbering_json  TEXT,
        cursor_table_json    TEXT,
        selection_json       TEXT,
        degraded             INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0, 1)),
        error_type           TEXT,
        error_message        TEXT,
        updated_at           TEXT NOT NULL,
        PRIMARY KEY (recall_id, branch)
    )
    """,
)

_V3 = (
    # 1. 重建 recall_branch_progress，将各分支编号/游标/查询词/终选统一收口进 progress_json。
    """
    CREATE TABLE recall_branch_progress_v3 (
        recall_id      TEXT NOT NULL REFERENCES turn_recall_progress(recall_id) ON DELETE CASCADE,
        branch         TEXT NOT NULL,
        stage          TEXT NOT NULL CHECK (
            stage IN ('initializing', 'preflight', 'exploring', 'summarizing')
        ),
        progress_json  TEXT NOT NULL,
        degraded       INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0, 1)),
        error_type     TEXT,
        error_message  TEXT,
        updated_at     TEXT NOT NULL,
        PRIMARY KEY (recall_id, branch)
    )
    """,
    # 2. 迁移已有 recall_branch_progress 行到 progress_json。
    """
    INSERT INTO recall_branch_progress_v3 (
        recall_id, branch, stage, progress_json, degraded, error_type, error_message, updated_at
    )
    SELECT
        bp.recall_id,
        bp.branch,
        bp.stage,
        CASE
            WHEN bp.branch = 'memory' THEN json_object(
                'query_record', CASE WHEN tp.query_json IS NOT NULL THEN json(tp.query_json) ELSE NULL END,
                'numbering', json(COALESCE(bp.item_numbering_json, '[]')),
                'cursor_table', json(COALESCE(bp.cursor_table_json, '[]')),
                'final_selection', CASE WHEN bp.selection_json IS NOT NULL THEN json(bp.selection_json) ELSE NULL END
            )
            ELSE json_object(
                'numbering', json(COALESCE(bp.item_numbering_json, '[]')),
                'cursor_table', json(COALESCE(bp.cursor_table_json, '[]')),
                'final_selection', CASE WHEN bp.selection_json IS NOT NULL THEN json(bp.selection_json) ELSE NULL END
            )
        END,
        bp.degraded,
        bp.error_type,
        bp.error_message,
        bp.updated_at
    FROM recall_branch_progress AS bp
    LEFT JOIN turn_recall_progress AS tp ON tp.recall_id = bp.recall_id
    """,
    # 3. 补迁仅存在主表 turn_recall_progress 中的历史单路 memory 分支状态。
    """
    INSERT INTO recall_branch_progress_v3 (
        recall_id, branch, stage, progress_json, degraded, error_type, error_message, updated_at
    )
    SELECT
        tp.recall_id,
        'memory',
        tp.stage,
        json_object(
            'query_record', CASE WHEN tp.query_json IS NOT NULL THEN json(tp.query_json) ELSE NULL END,
            'numbering', json(COALESCE(tp.item_numbering_json, '[]')),
            'cursor_table', json(COALESCE(tp.cursor_table_json, '[]')),
            'final_selection', CASE WHEN tp.selection_json IS NOT NULL THEN json(tp.selection_json) ELSE NULL END
        ),
        0,
        NULL,
        NULL,
        tp.updated_at
    FROM turn_recall_progress AS tp
    WHERE NOT EXISTS (
        SELECT 1 FROM recall_branch_progress_v3 AS v3
        WHERE v3.recall_id = tp.recall_id AND v3.branch = 'memory'
    )
      AND (
        tp.query_json IS NOT NULL
        OR tp.selection_json IS NOT NULL
        OR COALESCE(tp.item_numbering_json, '[]') != '[]'
        OR COALESCE(tp.cursor_table_json, '[]') != '[]'
      )
    """,
    "DROP TABLE recall_branch_progress",
    "ALTER TABLE recall_branch_progress_v3 RENAME TO recall_branch_progress",
    # 4. 清理主表 turn_recall_progress 上的单路历史列，主表只管整场召回的生命周期与最终总结。
    "ALTER TABLE turn_recall_progress DROP COLUMN query_json",
    "ALTER TABLE turn_recall_progress DROP COLUMN item_numbering_json",
    "ALTER TABLE turn_recall_progress DROP COLUMN cursor_table_json",
    "ALTER TABLE turn_recall_progress DROP COLUMN selection_json",
)

RECALL_SCHEMA = ModuleSchema(name="recall", versions=(_V1, _V2, _V3))


async def migrate(database: SQLiteDatabase) -> None:
    """将在线召回模块的表结构迁移到最新版本。

    Args:
        database: 已打开的应用 SQLite 数据库实例。
    """
    await SchemaMigrator(database).apply((RECALL_SCHEMA,))
