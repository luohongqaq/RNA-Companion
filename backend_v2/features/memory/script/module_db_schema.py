"""定义记忆任务与分链登记记录的数据库迁移。

任务表承载四条生产任务的阶段、领取代次和恢复数据；登记记录一窗一链一行，
与这一链登记出的全部任务同事务写入。表结构演进由本文件按版本追加。
"""

from infrastructure.sqlite import ModuleSchema


_V1 = (
    """
    CREATE TABLE IF NOT EXISTS memory_registrations (
        session_id              TEXT NOT NULL,
        chain                   TEXT NOT NULL CHECK (chain IN ('daily', 'event', 'topic')),
        character_id            TEXT NOT NULL,
        predecessor_session_id  TEXT,
        source_order            INTEGER NOT NULL DEFAULT 0,
        registered_at           TEXT NOT NULL,
        result_json             TEXT,
        PRIMARY KEY (session_id, chain)
    )
    """,
    # 扫描器按登记时间复查漏登记的窗口；一窗一链只有一行，重复登记无副作用。
    """
    CREATE INDEX IF NOT EXISTS ix_memory_registrations_chain
        ON memory_registrations(chain, registered_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_jobs (
        job_id          TEXT PRIMARY KEY,
        job_type        TEXT NOT NULL CHECK (
            job_type IN (
                'create_daily', 'extract_events',
                'consolidate_topic', 'publish_topic_session'
            )
        ),
        character_id    TEXT NOT NULL,
        session_id      TEXT NOT NULL,
        scope           TEXT NOT NULL DEFAULT 'production' CHECK (scope IN ('production', 'replay')),
        stage           TEXT NOT NULL,
        state           TEXT NOT NULL CHECK (
            state IN ('ready', 'running', 'done', 'failed', 'obsolete', 'cancelled')
        ),
        dedupe_key      TEXT NOT NULL,
        target_key      TEXT NOT NULL,
        serial_key      TEXT NOT NULL,
        priority        INTEGER NOT NULL DEFAULT 0,
        attempt         INTEGER NOT NULL DEFAULT 0,
        failure_count   INTEGER NOT NULL DEFAULT 0,
        available_at    TEXT NOT NULL,
        lease_until     TEXT,
        failure_json    TEXT,
        result_json     TEXT,
        reopened_reason TEXT,
        reopened_at     TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        finished_at     TEXT,
        UNIQUE (session_id, job_type, scope, dedupe_key)
    )
    """,
    # 同一条业务目标同时只有一条在途任务：较早未结束的日记不能被后一天越过。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_memory_jobs_live_target
        ON memory_jobs(job_type, target_key) WHERE state IN ('ready', 'running')
    """,
    # 兜底扫描按状态 → 到期时间 → 创建顺序取候选。
    """
    CREATE INDEX IF NOT EXISTS ix_memory_jobs_ready
        ON memory_jobs(state, available_at, created_at)
    """,
    # 领取前核对同角色是否已有同类任务在跑（例如事件提取），不必扫全表。
    """
    CREATE INDEX IF NOT EXISTS ix_memory_jobs_character
        ON memory_jobs(character_id, job_type, state)
    """,
)

# 登记记录直接改列名。任务类型受 CHECK 限制，复制任务时一并转换旧枚举值。
_V2 = (
    "ALTER TABLE memory_registrations RENAME COLUMN session_id TO window_id",
    "ALTER TABLE memory_registrations RENAME COLUMN predecessor_session_id TO predecessor_window_id",
    "ALTER TABLE memory_jobs RENAME TO old_memory_jobs",
    _V1[2].replace("session_id", "window_id").replace("publish_topic_session", "publish_topic_window"),
    """INSERT INTO memory_jobs
       SELECT job_id, CASE job_type WHEN 'publish_topic_session' THEN 'publish_topic_window' ELSE job_type END,
              character_id, session_id, scope, stage, state, dedupe_key, target_key, serial_key,
              priority, attempt, failure_count, available_at, lease_until, failure_json, result_json,
              reopened_reason, reopened_at, created_at, updated_at, finished_at
       FROM old_memory_jobs""",
    "DROP TABLE old_memory_jobs",
    *_V1[3:],
)

# 第 3 版：一窗一行的前情引用，记录固定下来的前驱、摘要版本和原文范围。
_V3 = (
    """
    CREATE TABLE IF NOT EXISTS memory_context_refs (
        window_id             TEXT PRIMARY KEY,
        predecessor_window_id TEXT,
        snapshot_id           TEXT,
        summary_hash          TEXT,
        from_turn_seq         INTEGER,
        through_turn_seq      INTEGER,
        selection_hash        TEXT NOT NULL,
        format_version        INTEGER NOT NULL,
        created_at            TEXT NOT NULL
    )
    """,
)

# 第 4 版：把“前情引用”改名为“记忆任务输入引用”，表和哈希列一起换。
_V4 = (
    "ALTER TABLE memory_context_refs RENAME TO memory_job_input_refs",
    "ALTER TABLE memory_job_input_refs RENAME COLUMN selection_hash TO input_hash",
)

# 第 5 版：同日日记允许多个窗口先登记，只有运行中的任务独占目标。
_V5 = (
    "DROP INDEX ux_memory_jobs_live_target",
    """CREATE UNIQUE INDEX ux_memory_jobs_live_target ON memory_jobs(job_type, target_key)
       WHERE state = 'running' OR (job_type != 'create_daily' AND state = 'ready')""",
    """CREATE INDEX ix_memory_daily_queue ON memory_jobs(target_key, window_id)
       WHERE job_type = 'create_daily' AND state IN ('ready', 'running')""",
    "UPDATE memory_jobs SET serial_key = target_key WHERE job_type = 'create_daily'",
)

# 第 6 版：登记行另记来源窗口的封存时间。source_order 只归主题批次，日记的旧行
# 从来没有这个时间，留空即按最早排队；这里不做值转换，免得把批次序号当成时间戳。
_V6 = (
    "ALTER TABLE memory_registrations ADD COLUMN sealed_at TEXT",
)

# 第 7 版：三链的正式正文与版本历史。当前正文一条链一张表（自然键各不相同），
# 版本按文档共用一张，靠 kind 区分；正式正文与激活指针在同一事务里前进。
_V7 = (
    """
    CREATE TABLE IF NOT EXISTS memory_dailies (
        document_id      TEXT PRIMARY KEY,
        character_id     TEXT NOT NULL,
        memory_date      DATE NOT NULL,
        title            TEXT NOT NULL,
        current_revision INTEGER NOT NULL,
        content_hash     TEXT NOT NULL,
        published_at     TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL,
        UNIQUE (character_id, memory_date)
    )
    """,
    # 卡片先入 staged，写点、确认后才落正式版本；两项证据列允许为空。
    """
    CREATE TABLE IF NOT EXISTS memory_event_cards (
        card_id          TEXT PRIMARY KEY,
        character_id     TEXT NOT NULL,
        name             TEXT NOT NULL,
        state            TEXT NOT NULL CHECK (state IN ('staged', 'linked', 'discarded')),
        current_revision INTEGER,
        content_hash     TEXT,
        forgetfulness    INTEGER NOT NULL DEFAULT 1,
        linked_topic_id  TEXT,
        published_at     TEXT,
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_document_versions (
        document_id        TEXT NOT NULL,
        revision           INTEGER NOT NULL,
        kind               TEXT NOT NULL CHECK (kind IN ('daily', 'event', 'topic')),
        parent_revision    INTEGER,
        content_hash       TEXT NOT NULL,
        document_json      TEXT NOT NULL,
        format_version     INTEGER NOT NULL,
        source_fingerprint TEXT,
        job_id             TEXT,
        created_at         TEXT NOT NULL,
        PRIMARY KEY (document_id, revision)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_document_versions_kind
        ON memory_document_versions(kind, document_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_event_cards_character
        ON memory_event_cards(character_id, state)
    """,
)

# 第 8 版：生成时现读前情，旧引用不再参与恢复。任务和正式记忆均保留。
_V8 = ("DROP TABLE IF EXISTS memory_job_input_refs",)

# 第 9 版：任务执行状态与日记材料是否已发布分开记录。旧版成功任务只确认自身。
_V9 = (
    "ALTER TABLE memory_jobs ADD COLUMN completed_by TEXT",
    "UPDATE memory_jobs SET completed_by = job_id WHERE job_type = 'create_daily' AND state = 'done'",
)

# 第 10 版：一次性重置未发布日记的旧候选，按登记日期重新生成。
# 仅替换阶段和进度。中断任务由启动流程回收，失败任务仍需人工重开。
_V10 = (
    """
    UPDATE memory_jobs
    SET stage = 'generate',
        result_json = json_object(
            'schema_version', 1,
            'progress', json_object('memory_date', dedupe_key),
            'usage', json(COALESCE(json_extract(result_json, '$.usage'), '[]'))
        )
    WHERE job_type = 'create_daily'
      AND state IN ('ready', 'running', 'failed')
      AND completed_by IS NULL
      AND CASE
          WHEN result_json IS NULL THEN 1
          WHEN NOT json_valid(result_json) THEN 0
          ELSE json_type(result_json) = 'object'
           AND (json_type(result_json, '$.schema_version') IS NULL
                OR (json_type(result_json, '$.schema_version') = 'integer'
                    AND json_extract(result_json, '$.schema_version') IN (0, 1)))
           AND (json_type(result_json, '$.usage') IS NULL
                OR json_type(result_json, '$.usage') = 'array')
      END
    """,
)

# 第 11 版：沿用第 10 版的保护条件和重置操作，仅处理仍带旧返工字段的任务。
# 已进入新版 revise 阶段的任务保留候选、意见和修改次数。
_V11 = (
    _V10[0] + """
      AND CASE WHEN json_valid(result_json) THEN
          json_type(result_json, '$.progress.regeneration_reason') IS NOT NULL
          OR json_type(result_json, '$.progress.regenerated') IS NOT NULL
          OR json_type(result_json, '$.regeneration_reason') IS NOT NULL
          OR json_type(result_json, '$.regenerated') IS NOT NULL
      END
    """,
)

# 第 12 版：旧发布阶段都已完成审核，只迁移恢复位置，保留进度、用量和失败状态。
_V12 = (
    """
    UPDATE memory_jobs SET stage = 'publish'
    WHERE job_type = 'create_daily'
      AND stage IN ('write', 'confirm', 'activate')
      AND state IN ('ready', 'running', 'failed')
    """,
)

# 第 13 版：为事件按获知日拆分、同日选卡、增量追踪和退避让行补齐表结构与索引。
_V13 = (
    # 允许所有生产链同目标多条 ready 排队或退避，仅锁定 running 状态互斥。
    "DROP INDEX ux_memory_jobs_live_target",
    """
    CREATE UNIQUE INDEX ux_memory_jobs_live_target
        ON memory_jobs(job_type, target_key) WHERE state = 'running'
    """,
    # 正式事件卡增加可空 acquire_date，便于按角色与获知日索引同日候选。
    "ALTER TABLE memory_event_cards ADD COLUMN acquire_date DATE",
    """
    CREATE INDEX IF NOT EXISTS ix_memory_event_cards_same_day
        ON memory_event_cards(character_id, acquire_date, state)
    """,
    # 每次事件卡发布产生的增量记录；仅补证时 prev_revision == next_revision。
    """
    CREATE TABLE IF NOT EXISTS memory_event_deltas (
        delta_id          TEXT PRIMARY KEY,
        character_id      TEXT NOT NULL,
        card_id           TEXT NOT NULL,
        acquire_date      TEXT NOT NULL,
        source_window_id  TEXT NOT NULL,
        source_job_id     TEXT NOT NULL,
        prev_revision     INTEGER,
        next_revision     INTEGER NOT NULL,
        delta_kind        TEXT NOT NULL CHECK (delta_kind IN ('create', 'update', 'evidence_only')),
        changes_json      TEXT NOT NULL,
        settlement_state  TEXT NOT NULL DEFAULT 'pending' CHECK (
            settlement_state IN ('pending', 'assessed', 'evidence_only', 'integrated')
        ),
        topic_batch_id    TEXT,
        settled_topic_id  TEXT,
        settled_at        TEXT,
        created_at        TEXT NOT NULL,
        UNIQUE (source_job_id, card_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_event_deltas_pending
        ON memory_event_deltas(character_id, settlement_state, card_id, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_event_deltas_card
        ON memory_event_deltas(card_id, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_event_deltas_window
        ON memory_event_deltas(source_window_id, settlement_state)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_event_deltas_batch
        ON memory_event_deltas(topic_batch_id)
    """,
    # 复用 memory_jobs.completed_by 记录窗口获知日完成状态，补齐未覆盖查询索引。
    """
    CREATE INDEX IF NOT EXISTS ix_memory_event_queue
        ON memory_jobs(target_key, window_id)
        WHERE job_type = 'extract_events' AND completed_by IS NULL
    """,
)

# 第 14 版：去掉批次占用，旧任务保留取材清单、审核进度和模型用量。
_V14 = (
    "DROP INDEX ix_memory_event_deltas_batch",
    "ALTER TABLE memory_event_deltas DROP COLUMN topic_batch_id",
    """
    UPDATE memory_jobs
    SET result_json = json_remove(result_json, '$.progress.batch_id', '$.batch_id')
    WHERE job_type = 'consolidate_topic' AND CASE WHEN json_valid(result_json) THEN
        json_type(result_json, '$.progress.batch_id') IS NOT NULL
        OR json_type(result_json, '$.batch_id') IS NOT NULL
    END
    """,
)

# 第 15 版：整窗发布只留历史记录。未完成的草稿回到取材，沿用原有退避和失败状态。
_V15 = (
    """
    UPDATE memory_jobs SET state = 'obsolete', lease_until = NULL, finished_at = updated_at
    WHERE job_type = 'publish_topic_window' AND state IN ('ready', 'running', 'failed')
    """,
    """
    UPDATE memory_jobs SET stage = 'generate',
        state = CASE WHEN state = 'running' THEN 'ready' ELSE state END,
        lease_until = NULL
    WHERE job_type = 'consolidate_topic' AND stage = 'draft' AND state IN ('ready', 'running', 'failed')
    """,
    # 旧链的 done 只代表写好了草稿。释放去重键，让未结算增量能再次触发登记。
    """
    UPDATE memory_jobs SET dedupe_key = 'legacy-draft:' || job_id
    WHERE job_type = 'consolidate_topic' AND stage = 'draft' AND state = 'done'
    """,
)

# 第 16 版：新增正式主题表，正文版本复用 memory_document_versions (kind='topic')。
_V16 = (
    """
    CREATE TABLE memory_topics (
        topic_id         TEXT PRIMARY KEY,
        character_id     TEXT NOT NULL,
        name             TEXT NOT NULL,
        current_revision INTEGER NOT NULL,
        content_hash     TEXT NOT NULL,
        pool             TEXT NOT NULL DEFAULT 'hot' CHECK (pool IN ('hot', 'cold')),
        published_at     TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX ix_memory_topics_character
        ON memory_topics(character_id, pool, updated_at)
    """,
)

# 第 17 版：旧同步检查点已完成正式发布，不能重放结算。旧候选重新经过索引阶段。
_V17 = (
    "ALTER TABLE memory_event_cards ADD COLUMN pool TEXT NOT NULL DEFAULT 'hot' CHECK (pool IN ('hot', 'cold'))",
    """
    UPDATE memory_jobs SET state = 'done', lease_until = NULL, finished_at = updated_at,
        failure_json = NULL, result_json = json_remove(result_json, '$.progress.metadata_sync_pending')
    WHERE job_type = 'consolidate_topic' AND stage = 'activate'
        AND CASE WHEN json_valid(result_json) THEN json_extract(result_json, '$.progress.metadata_sync_pending') = 1 END
    """,
    """
    UPDATE memory_jobs SET stage = 'index', lease_until = NULL,
        state = CASE WHEN state = 'running' THEN 'ready' ELSE state END
    WHERE job_type IN ('consolidate_topic', 'extract_events') AND stage = 'activate'
        AND state IN ('ready', 'running', 'failed')
    """,
)

# 第 18 版：已发出的候选号永不回收。旧版未发布候选需在重新写点前领号。
_V18 = (
    """
    CREATE TABLE memory_reserved_revisions (
        document_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision > 0),
        PRIMARY KEY (document_id, revision)
    )
    """,
    """
    INSERT INTO memory_reserved_revisions(document_id, revision)
    SELECT document_id, revision FROM memory_document_versions
    WHERE kind IN ('event', 'topic')
    """,
    """
    UPDATE memory_jobs SET stage = 'index', lease_until = NULL,
        state = CASE WHEN state = 'running' THEN 'ready' ELSE state END
    WHERE job_type IN ('consolidate_topic', 'extract_events') AND stage = 'activate'
        AND state IN ('ready', 'running', 'failed')
    """,
)

# 第 19 版：新增角色记忆目录快照表与版本水位表，并按角色一次性导入当前正式目录。
_V19 = (
    """
    CREATE TABLE IF NOT EXISTS memory_snapshot_versions (
        character_id             TEXT PRIMARY KEY,
        current_version          INTEGER NOT NULL DEFAULT 0 CHECK (current_version >= 0),
        oldest_available_version INTEGER NOT NULL DEFAULT 0 CHECK (
            oldest_available_version >= 0 AND oldest_available_version <= current_version
        ),
        updated_at               TEXT NOT NULL,
        migration_warnings_json  TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_snapshots (
        character_id    TEXT NOT NULL,
        memory_type     TEXT NOT NULL CHECK (memory_type IN ('daily', 'event', 'topic')),
        document_id     TEXT NOT NULL,
        revision        INTEGER NOT NULL CHECK (revision > 0),
        valid_from      INTEGER NOT NULL CHECK (valid_from > 0),
        valid_until     INTEGER CHECK (valid_until IS NULL OR valid_until > valid_from),
        invalidated_at  TEXT,
        linked_topic_id TEXT,
        memory_date     TEXT,
        updated_at      TEXT NOT NULL,
        PRIMARY KEY (character_id, memory_type, document_id, valid_from),
        CHECK ((valid_until IS NULL) = (invalidated_at IS NULL)),
        CHECK (linked_topic_id IS NULL OR memory_type = 'event'),
        CHECK (
            (memory_type = 'daily' AND memory_date IS NOT NULL)
            OR (memory_type = 'event' AND (linked_topic_id IS NOT NULL OR memory_date IS NOT NULL))
            OR (memory_type = 'topic' AND memory_date IS NULL)
        )
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_memory_snapshots_active
        ON memory_snapshots(character_id, memory_type, document_id)
        WHERE valid_until IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_snapshots_date
        ON memory_snapshots(character_id, memory_type, memory_date DESC, document_id DESC, valid_from, valid_until)
        WHERE linked_topic_id IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_snapshots_updated
        ON memory_snapshots(character_id, memory_type, updated_at DESC, document_id DESC, valid_from, valid_until)
        WHERE linked_topic_id IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_snapshots_cleanup
        ON memory_snapshots(character_id, valid_until, invalidated_at)
        WHERE valid_until IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_snapshots_linked
        ON memory_snapshots(character_id, linked_topic_id, valid_from, valid_until)
        WHERE linked_topic_id IS NOT NULL
    """,
    # 一次性导入已有角色的当前正式目录：已有正式数据的角色从版本 1 开始，重复执行不覆盖已有版本。
    """
    INSERT OR IGNORE INTO memory_snapshot_versions (
        character_id, current_version, oldest_available_version, updated_at
    )
    SELECT character_id, 1, 1, MAX(updated_at)
    FROM (
        SELECT d.character_id, d.updated_at
        FROM memory_dailies d
        INNER JOIN memory_document_versions v
            ON v.document_id = d.document_id
           AND v.revision = d.current_revision
           AND v.kind = 'daily'
        UNION ALL
        SELECT c.character_id, c.updated_at
        FROM memory_event_cards c
        INNER JOIN memory_document_versions v
            ON v.document_id = c.card_id
           AND v.revision = c.current_revision
           AND v.kind = 'event'
        WHERE c.state = 'staged' AND c.current_revision IS NOT NULL
        UNION ALL
        SELECT t.character_id, t.updated_at
        FROM memory_topics t
        INNER JOIN memory_document_versions v
            ON v.document_id = t.topic_id
           AND v.revision = t.current_revision
           AND v.kind = 'topic'
    )
    GROUP BY character_id
    """,
    # 导入当前正式日记（仅当该文档尚未在快照表中出现时写入版本 1，保证幂等）。
    """
    INSERT OR IGNORE INTO memory_snapshots (
        character_id, memory_type, document_id, revision,
        valid_from, valid_until, invalidated_at, linked_topic_id, memory_date, updated_at
    )
    SELECT
        d.character_id, 'daily', d.document_id, d.current_revision,
        1, NULL, NULL, NULL, d.memory_date, d.updated_at
    FROM memory_dailies d
    INNER JOIN memory_document_versions v
        ON v.document_id = d.document_id
       AND v.revision = d.current_revision
       AND v.kind = 'daily'
    WHERE NOT EXISTS (
        SELECT 1 FROM memory_snapshots s
        WHERE s.character_id = d.character_id
          AND s.memory_type = 'daily'
          AND s.document_id = d.document_id
    )
    """,
    # 导入当前正式独立事件卡（只纳入 state='staged' 且有正式版本的卡片）。
    """
    INSERT OR IGNORE INTO memory_snapshots (
        character_id, memory_type, document_id, revision,
        valid_from, valid_until, invalidated_at, linked_topic_id, memory_date, updated_at
    )
    SELECT
        c.character_id, 'event', c.card_id, c.current_revision,
        1, NULL, NULL, NULL,
        COALESCE(
            c.acquire_date,
            CASE WHEN json_valid(v.document_json) THEN json_extract(v.document_json, '$.acquire_time') END,
            substr(c.updated_at, 1, 10)
        ),
        c.updated_at
    FROM memory_event_cards c
    INNER JOIN memory_document_versions v
        ON v.document_id = c.card_id
       AND v.revision = c.current_revision
       AND v.kind = 'event'
    WHERE c.state = 'staged'
      AND c.current_revision IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM memory_snapshots s
          WHERE s.character_id = c.character_id
            AND s.memory_type = 'event'
            AND s.document_id = c.card_id
      )
    """,
    # 导入当前正式主题。
    """
    INSERT OR IGNORE INTO memory_snapshots (
        character_id, memory_type, document_id, revision,
        valid_from, valid_until, invalidated_at, linked_topic_id, memory_date, updated_at
    )
    SELECT
        t.character_id, 'topic', t.topic_id, t.current_revision,
        1, NULL, NULL, NULL, NULL, t.updated_at
    FROM memory_topics t
    INNER JOIN memory_document_versions v
        ON v.document_id = t.topic_id
       AND v.revision = t.current_revision
       AND v.kind = 'topic'
    WHERE NOT EXISTS (
        SELECT 1 FROM memory_snapshots s
        WHERE s.character_id = t.character_id
          AND s.memory_type = 'topic'
          AND s.document_id = t.topic_id
    )
    """,
    # 导入可证明已结算版本的已绑定事件卡映射；目标主题必须在同角色正式主题中存在。
    """
    INSERT OR IGNORE INTO memory_snapshots (
        character_id, memory_type, document_id, revision,
        valid_from, valid_until, invalidated_at, linked_topic_id, memory_date, updated_at
    )
    SELECT
        c.character_id, 'event', c.card_id, settled.next_revision,
        1, NULL, NULL, c.linked_topic_id, c.acquire_date, c.updated_at
    FROM memory_event_cards c
    INNER JOIN memory_topics t
        ON t.topic_id = c.linked_topic_id
       AND t.character_id = c.character_id
    INNER JOIN memory_document_versions tv
        ON tv.document_id = t.topic_id
       AND tv.revision = t.current_revision
       AND tv.kind = 'topic'
    INNER JOIN (
        SELECT
            d1.character_id,
            d1.card_id,
            d1.next_revision
        FROM memory_event_deltas d1
        WHERE d1.settlement_state IN ('integrated', 'evidence_only')
          AND NOT EXISTS (
              SELECT 1 FROM memory_event_deltas d2
              WHERE d2.character_id = d1.character_id
                AND d2.card_id = d1.card_id
                AND d2.settlement_state IN ('integrated', 'evidence_only')
                AND (
                    COALESCE(d2.settled_at, d2.created_at) > COALESCE(d1.settled_at, d1.created_at)
                    OR (
                        COALESCE(d2.settled_at, d2.created_at) = COALESCE(d1.settled_at, d1.created_at)
                        AND d2.delta_id > d1.delta_id
                    )
                )
          )
    ) settled
        ON settled.character_id = c.character_id
       AND settled.card_id = c.card_id
    INNER JOIN memory_document_versions ev
        ON ev.document_id = c.card_id
       AND ev.revision = settled.next_revision
       AND ev.kind = 'event'
    WHERE c.state = 'linked'
      AND c.linked_topic_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM memory_snapshots s
          WHERE s.character_id = c.character_id
            AND s.memory_type = 'event'
            AND s.document_id = c.card_id
      )
    """,
    # 无法证明已结算版本的已绑定卡：跳过间接检索映射，并在版本表记录待核查项。
    """
    UPDATE memory_snapshot_versions
    SET migration_warnings_json = (
        SELECT json_group_array(unverified.card_id)
        FROM (
            SELECT c.card_id
            FROM memory_event_cards c
            WHERE c.character_id = memory_snapshot_versions.character_id
              AND c.state = 'linked'
              AND NOT EXISTS (
                  SELECT 1 FROM memory_snapshots s
                  WHERE s.character_id = c.character_id
                    AND s.memory_type = 'event'
                    AND s.document_id = c.card_id
              )
            ORDER BY c.card_id ASC
        ) unverified
    )
    WHERE migration_warnings_json IS NULL
      AND EXISTS (
          SELECT 1 FROM memory_event_cards c
          WHERE c.character_id = memory_snapshot_versions.character_id
            AND c.state = 'linked'
            AND NOT EXISTS (
                SELECT 1 FROM memory_snapshots s
                WHERE s.character_id = c.character_id
                  AND s.memory_type = 'event'
                  AND s.document_id = c.card_id
            )
      )
    """,
)

# 第 20 版：新增单角色用户画像主表，并放开公共版本表与目录快照表的 profile 类型约束。
_V20 = (
    """
    CREATE TABLE IF NOT EXISTS user_profile_facts (
        fact_id           TEXT PRIMARY KEY,
        character_id      TEXT NOT NULL,
        category          TEXT NOT NULL CHECK (category IN (
            'identity_background', 'interests_tastes', 'communication_style',
            'personality_values', 'habits_routines', 'emotions_boundaries',
            'long_term_aspirations'
        )),
        name              TEXT NOT NULL,
        status            TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'archived')),
        current_revision  INTEGER NOT NULL CHECK (current_revision > 0),
        content_hash      TEXT NOT NULL,
        first_seen_at     TEXT NOT NULL,
        acquired_at       TEXT NOT NULL,
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_user_profile_facts_character_category
        ON user_profile_facts(character_id, status, category, acquired_at)
    """,
    # 重建 memory_document_versions：放开 kind 约束以支持 profile 正文版本。
    """
    CREATE TABLE memory_document_versions_v20 (
        document_id        TEXT NOT NULL,
        revision           INTEGER NOT NULL,
        kind               TEXT NOT NULL CHECK (kind IN ('daily', 'event', 'topic', 'profile')),
        parent_revision    INTEGER,
        content_hash       TEXT NOT NULL,
        document_json      TEXT NOT NULL,
        format_version     INTEGER NOT NULL,
        source_fingerprint TEXT,
        job_id             TEXT,
        created_at         TEXT NOT NULL,
        PRIMARY KEY (document_id, revision)
    )
    """,
    """
    INSERT INTO memory_document_versions_v20 (
        document_id, revision, kind, parent_revision, content_hash,
        document_json, format_version, source_fingerprint, job_id, created_at
    )
    SELECT document_id, revision, kind, parent_revision, content_hash,
           document_json, format_version, source_fingerprint, job_id, created_at
    FROM memory_document_versions
    """,
    "DROP TABLE memory_document_versions",
    "ALTER TABLE memory_document_versions_v20 RENAME TO memory_document_versions",
    """
    CREATE INDEX IF NOT EXISTS ix_memory_document_versions_kind
        ON memory_document_versions(kind, document_id)
    """,
    # 重建 memory_snapshots：放开 memory_type 约束以支持 profile 快照区间。
    """
    CREATE TABLE memory_snapshots_v20 (
        character_id    TEXT NOT NULL,
        memory_type     TEXT NOT NULL CHECK (memory_type IN ('daily', 'event', 'topic', 'profile')),
        document_id     TEXT NOT NULL,
        revision        INTEGER NOT NULL CHECK (revision > 0),
        valid_from      INTEGER NOT NULL CHECK (valid_from > 0),
        valid_until     INTEGER CHECK (valid_until IS NULL OR valid_until > valid_from),
        invalidated_at  TEXT,
        linked_topic_id TEXT,
        memory_date     TEXT,
        updated_at      TEXT NOT NULL,
        PRIMARY KEY (character_id, memory_type, document_id, valid_from),
        CHECK ((valid_until IS NULL) = (invalidated_at IS NULL)),
        CHECK (linked_topic_id IS NULL OR memory_type = 'event'),
        CHECK (
            (memory_type = 'daily' AND memory_date IS NOT NULL)
            OR (memory_type = 'event' AND (linked_topic_id IS NOT NULL OR memory_date IS NOT NULL))
            OR (memory_type IN ('topic', 'profile') AND memory_date IS NULL)
        )
    )
    """,
    """
    INSERT INTO memory_snapshots_v20 (
        character_id, memory_type, document_id, revision, valid_from,
        valid_until, invalidated_at, linked_topic_id, memory_date, updated_at
    )
    SELECT character_id, memory_type, document_id, revision, valid_from,
           valid_until, invalidated_at, linked_topic_id, memory_date, updated_at
    FROM memory_snapshots
    """,
    "DROP TABLE memory_snapshots",
    "ALTER TABLE memory_snapshots_v20 RENAME TO memory_snapshots",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_memory_snapshots_active
        ON memory_snapshots(character_id, memory_type, document_id)
        WHERE valid_until IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_snapshots_date
        ON memory_snapshots(character_id, memory_type, memory_date DESC, document_id DESC, valid_from, valid_until)
        WHERE linked_topic_id IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_snapshots_updated
        ON memory_snapshots(character_id, memory_type, updated_at DESC, document_id DESC, valid_from, valid_until)
        WHERE linked_topic_id IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_snapshots_cleanup
        ON memory_snapshots(character_id, valid_until, invalidated_at)
        WHERE valid_until IS NOT NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_snapshots_linked
        ON memory_snapshots(character_id, linked_topic_id, valid_from, valid_until)
        WHERE linked_topic_id IS NOT NULL
    """,
)

# 第 21 版：放开 memory_registrations.chain 与 memory_jobs.job_type 约束，接入独立用户画像生产链。
_V21 = (
    # 重建 memory_registrations：允许 chain='profile'。
    """
    CREATE TABLE memory_registrations_v21 (
        window_id             TEXT NOT NULL,
        chain                 TEXT NOT NULL CHECK (chain IN ('daily', 'event', 'topic', 'profile')),
        character_id          TEXT NOT NULL,
        predecessor_window_id TEXT,
        source_order          INTEGER NOT NULL DEFAULT 0,
        registered_at         TEXT NOT NULL,
        result_json           TEXT,
        sealed_at             TEXT,
        PRIMARY KEY (window_id, chain)
    )
    """,
    """
    INSERT INTO memory_registrations_v21 (
        window_id, chain, character_id, predecessor_window_id,
        source_order, registered_at, result_json, sealed_at
    )
    SELECT window_id, chain, character_id, predecessor_window_id,
           source_order, registered_at, result_json, sealed_at
    FROM memory_registrations
    """,
    "DROP TABLE memory_registrations",
    "ALTER TABLE memory_registrations_v21 RENAME TO memory_registrations",
    """
    CREATE INDEX IF NOT EXISTS ix_memory_registrations_chain
        ON memory_registrations(chain, registered_at)
    """,
    # 重建 memory_jobs：允许 job_type='extract_profile'。
    """
    CREATE TABLE memory_jobs_v21 (
        job_id          TEXT PRIMARY KEY,
        job_type        TEXT NOT NULL CHECK (
            job_type IN (
                'create_daily', 'extract_events',
                'consolidate_topic', 'publish_topic_window', 'extract_profile'
            )
        ),
        character_id    TEXT NOT NULL,
        window_id       TEXT NOT NULL,
        scope           TEXT NOT NULL DEFAULT 'production' CHECK (scope IN ('production', 'replay')),
        stage           TEXT NOT NULL,
        state           TEXT NOT NULL CHECK (
            state IN ('ready', 'running', 'done', 'failed', 'obsolete', 'cancelled')
        ),
        dedupe_key      TEXT NOT NULL,
        target_key      TEXT NOT NULL,
        serial_key      TEXT NOT NULL,
        priority        INTEGER NOT NULL DEFAULT 0,
        attempt         INTEGER NOT NULL DEFAULT 0,
        failure_count   INTEGER NOT NULL DEFAULT 0,
        available_at    TEXT NOT NULL,
        lease_until     TEXT,
        failure_json    TEXT,
        result_json     TEXT,
        reopened_reason TEXT,
        reopened_at     TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        finished_at     TEXT,
        completed_by    TEXT,
        UNIQUE (window_id, job_type, scope, dedupe_key)
    )
    """,
    """
    INSERT INTO memory_jobs_v21 (
        job_id, job_type, character_id, window_id, scope, stage, state,
        dedupe_key, target_key, serial_key, priority, attempt, failure_count,
        available_at, lease_until, failure_json, result_json,
        reopened_reason, reopened_at, created_at, updated_at, finished_at, completed_by
    )
    SELECT job_id, job_type, character_id, window_id, scope, stage, state,
           dedupe_key, target_key, serial_key, priority, attempt, failure_count,
           available_at, lease_until, failure_json, result_json,
           reopened_reason, reopened_at, created_at, updated_at, finished_at, completed_by
    FROM memory_jobs
    """,
    "DROP TABLE memory_jobs",
    "ALTER TABLE memory_jobs_v21 RENAME TO memory_jobs",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_memory_jobs_live_target
        ON memory_jobs(job_type, target_key) WHERE state = 'running'
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_daily_queue
        ON memory_jobs(target_key, window_id)
        WHERE job_type = 'create_daily' AND state IN ('ready', 'running')
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_event_queue
        ON memory_jobs(target_key, window_id)
        WHERE job_type = 'extract_events' AND completed_by IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_jobs_ready
        ON memory_jobs(state, available_at, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_memory_jobs_character
        ON memory_jobs(character_id, job_type, state)
    """,
)

# 第 22 版：旧画像草稿存的是模型原文，无法直接作为结构化候选继续审核。
# 只清未完成任务的草稿和关联的审核对话，保留用量、失败状态与租约。
_V22 = (
    """
    UPDATE memory_jobs
    SET stage = 'generate',
        result_json = json_set(
            json_remove(result_json, '$.llm_call_progress'), '$.progress', json('{}')
        )
    WHERE job_type = 'extract_profile'
      AND completed_by IS NULL
      AND state IN ('ready', 'running', 'failed')
      AND CASE WHEN json_valid(result_json) THEN
          json_extract(result_json, '$.schema_version') = 1
          AND json_type(result_json, '$.progress.candidates') = 'array'
      END
    """,
)

MEMORY_SCHEMA = ModuleSchema(
    name="memory", versions=(
        _V1, _V2, _V3, _V4, _V5, _V6, _V7, _V8, _V9, _V10, _V11, _V12, _V13, _V14, _V15, _V16,
        _V17, _V18, _V19, _V20, _V21, _V22,
    ),
)
