"""conversation 的建表脚本。

按版本递增：第 i 项把版本 i 升到 i+1。
"""

from infrastructure.sqlite import ModuleSchema


# 第 1 版：角色的对话，以及它下面的上下文窗口。
_V1 = (
    # character_id 唯一：一个角色只有一条对话，唯一约束兜底，不靠代码查重。
    # 不建到 characters 的外键：角色表归 character 模块，跨模块外键会把两个模块的删除顺序绑在一起。
    """
    CREATE TABLE conversations (
        conversation_id TEXT PRIMARY KEY,
        character_id    TEXT NOT NULL UNIQUE,
        created_at      TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE sessions (
        session_id      TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
        session_seq     INTEGER NOT NULL,
        status          TEXT NOT NULL CHECK (status IN ('current', 'sealed')),
        created_at      TEXT NOT NULL,
        sealed_at       TEXT,
        UNIQUE (conversation_id, session_seq)
    )
    """,
    # 部分唯一索引把"同一条对话最多一个可推进的窗口"写进库：
    # 忘记封旧窗口就插新窗口会直接失败，而不是留下两条 current。
    """
    CREATE UNIQUE INDEX ux_sessions_current
        ON sessions(conversation_id) WHERE status = 'current'
    """,
)

# 第 2 版：一个窗口里的回合与消息，以及"要产一条回复"的任务和它的幂等回执。
_V2 = (
    """
    CREATE TABLE turns (
        turn_id             TEXT PRIMARY KEY,
        session_id          TEXT NOT NULL REFERENCES sessions(session_id),
        turn_seq            INTEGER NOT NULL,
        turn_state          TEXT NOT NULL CHECK (turn_state IN ('current', 'complete')),
        input_version       INTEGER NOT NULL DEFAULT 0,
        row_version         INTEGER NOT NULL DEFAULT 0,
        active_token        INTEGER NOT NULL DEFAULT 0,
        accepted_message_id TEXT REFERENCES messages(message_id),
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL,
        completed_at        TEXT,
        UNIQUE (session_id, turn_seq)
    )
    """,
    # 一个窗口里最多一个进行中的回合；追加消息落在同一个回合上。
    """
    CREATE UNIQUE INDEX ux_turns_current
        ON turns(session_id) WHERE turn_state = 'current'
    """,
    """
    CREATE TABLE messages (
        message_id        TEXT PRIMARY KEY,
        turn_id           TEXT NOT NULL REFERENCES turns(turn_id),
        message_seq       INTEGER NOT NULL,
        role              TEXT NOT NULL CHECK (role IN ('user', 'character')),
        content           TEXT NOT NULL,
        request_id        TEXT UNIQUE,
        client_created_at TEXT,
        created_at        TEXT NOT NULL,
        UNIQUE (turn_id, message_seq)
    )
    """,
    """
    CREATE TABLE reply_jobs (
        job_id                 TEXT PRIMARY KEY,
        turn_id                TEXT NOT NULL REFERENCES turns(turn_id),
        expected_input_version INTEGER NOT NULL,
        state                  TEXT NOT NULL CHECK (
            state IN ('ready', 'running', 'done', 'failed', 'obsolete', 'cancelled')
        ),
        priority               INTEGER NOT NULL DEFAULT 0,
        available_at           TEXT NOT NULL,
        lease_until            TEXT,
        retry_count            INTEGER NOT NULL DEFAULT 0,
        failure_json           TEXT,
        created_at             TEXT NOT NULL,
        updated_at             TEXT NOT NULL,
        finished_at            TEXT,
        UNIQUE (turn_id, expected_input_version)
    )
    """,
    # 扫描候选用的索引：状态 → 到期时间 → 优先级 → 创建顺序。
    """
    CREATE INDEX ix_reply_jobs_ready
        ON reply_jobs(state, available_at, priority, created_at)
    """,
    """
    CREATE TABLE request_receipts (
        request_id     TEXT NOT NULL,
        operation      TEXT NOT NULL,
        payload_hash   TEXT NOT NULL,
        message_id     TEXT REFERENCES messages(message_id),
        turn_id        TEXT REFERENCES turns(turn_id),
        job_id         TEXT REFERENCES reply_jobs(job_id),
        input_version  INTEGER,
        receipt_state  TEXT NOT NULL,
        result_json    TEXT NOT NULL,
        created_at     TEXT NOT NULL,
        PRIMARY KEY (request_id, operation)
    )
    """,
)

# 第 3 版：窗口可以由用户起名字；没起名字的窗口按时间区间显示。
_V3 = (
    """
    ALTER TABLE sessions ADD COLUMN title TEXT
    """,
)

# 第 4 版：事件表。回复和事件在同一笔事务里写，所以提交之后即使进程立刻退出，
# 前端重连也能从表里补上通知。
_V4 = (
    """
    CREATE TABLE chat_events (
        event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
        turn_id         TEXT REFERENCES turns(turn_id),
        message_id      TEXT REFERENCES messages(message_id),
        kind            TEXT NOT NULL CHECK (kind IN ('reply_completed', 'reply_failed')),
        payload_json    TEXT NOT NULL,
        created_at      TEXT NOT NULL
    )
    """,
    # 读一条对话的事件按 event_id 递增：自增主键本身就是 SSE 的游标。
    """
    CREATE INDEX ix_chat_events_conversation
        ON chat_events(conversation_id, event_id)
    """,
)

# 第 5 版：事件表改名（旧名留在第 4 版里，已经升上来的库靠这一版追）。
# 第 4 版保持原样：已经升到第 4 版的库靠这一版追上来，而不是重建。
_V5 = (
    # SQLite 的 RENAME 会自动改外键引用，索引名不会跟着变，所以索引单独重建。
    "ALTER TABLE chat_events RENAME TO conversation_events",
    "DROP INDEX ix_chat_events_conversation",
    """
    CREATE INDEX ix_conversation_events_conversation
        ON conversation_events(conversation_id, event_id)
    """,
)

# 第 6 版：事件类型加上"被取消"。SQLite 改不了 CHECK，只能重建表再搬数据。
_V6 = (
    """
    CREATE TABLE conversation_events_v6 (
        event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
        turn_id         TEXT REFERENCES turns(turn_id),
        message_id      TEXT REFERENCES messages(message_id),
        kind            TEXT NOT NULL CHECK (
            kind IN ('reply_completed', 'reply_failed', 'reply_cancelled')
        ),
        payload_json    TEXT NOT NULL,
        created_at      TEXT NOT NULL
    )
    """,
    """
    INSERT INTO conversation_events_v6
        (event_id, conversation_id, turn_id, message_id, kind, payload_json, created_at)
    SELECT event_id, conversation_id, turn_id, message_id, kind, payload_json, created_at
    FROM conversation_events
    """,
    "DROP TABLE conversation_events",
    "ALTER TABLE conversation_events_v6 RENAME TO conversation_events",
    # 旧表的索引随表一起删掉了，重建一个同名的。
    """
    CREATE INDEX ix_conversation_events_conversation
        ON conversation_events(conversation_id, event_id)
    """,
)

# 第 7 版：回复带上模型选的姿势和表情。旧消息没有这两个值，留 NULL。
_V7 = (
    "ALTER TABLE messages ADD COLUMN pose_name TEXT",
    "ALTER TABLE messages ADD COLUMN expression_name TEXT",
)

# 第 8 版：把一次生成要用的输入冻结在任务上。重试和重启复用同一份，
# 不再重读角色文件和历史。存的只有文本，调用方不需要认识里面写了什么。
_V8 = ("ALTER TABLE reply_jobs ADD COLUMN frozen_input TEXT",)

# 第 9 版：把模型返回的原文留在任务行上。解析失败时这段最有用——能看清它到底写了什么。
_V9 = ("ALTER TABLE reply_jobs ADD COLUMN raw_output TEXT",)

# 第 10 版：失败次数单独一列。原先借领取代次当失败次数，租约过期和启动收回也会
# 把它推高，两次崩溃之后第一次真失败就直接到上限。
_V10 = ("ALTER TABLE reply_jobs ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0",)

# 第 11 版：清掉还没跑完和已失败任务的冻结输入，让它们按新格式重新组装。
# 已失败的也要清：手动重试读的是同一份冻结输入，不清的话重试一上来就撞旧格式。
# 冻结格式再升版时，这里要跟着再加一条清空语句——否则旧任务会拿着读不懂的文本
# 重试三次，手动重试也救不回来。
_V11 = (
    "UPDATE reply_jobs SET frozen_input = NULL"
    " WHERE state IN ('ready', 'running', 'failed')",
)

# 第 12 版：input_version 和 active_token 一直同进同出，删掉后者，留一个版本号。
_V12 = ("ALTER TABLE turns DROP COLUMN active_token",)

# 第 13 版：每一轮写进对话的 token 数。窗口额度按它累加，不再靠事后估算整份输入。
# 已有回合是 0：窗口用量从这批新回合开始算。
_V13 = ("ALTER TABLE turns ADD COLUMN turn_token_count INTEGER NOT NULL DEFAULT 0",)

# 保留 14、15 的旧库版本号。压缩表由 context_compaction 接管。
_V14: tuple[str, ...] = ()
_V15 = ("ALTER TABLE sessions ADD COLUMN predecessor_session_id TEXT",)

# 第 16 版：后继窗口从上一窗口的哪一轮开始继承原文。空值表示没有继承原文。
_V16 = ("ALTER TABLE sessions ADD COLUMN inherited_from_turn_seq INTEGER",)

# 第 17 版：冻结输入格式升到第 2 版（多了继承摘要），清掉还能被重新读到的旧冻结内容。
# 和 _V11 同理：已失败的也要清，手动重试读的是同一份冻结输入。
_V17 = (
    "UPDATE reply_jobs SET frozen_input = NULL"
    " WHERE state IN ('ready', 'running', 'failed')",
)

# 第 18 版：事件类型加上窗口交接。和 _V6 一样，SQLite 改不了 CHECK，只能重建表。
_V18 = (
    """
    CREATE TABLE conversation_events_v18 (
        event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
        turn_id         TEXT REFERENCES turns(turn_id),
        message_id      TEXT REFERENCES messages(message_id),
        kind            TEXT NOT NULL CHECK (
            kind IN (
                'reply_completed', 'reply_failed', 'reply_cancelled',
                'handoff_ready', 'handoff_failed'
            )
        ),
        payload_json    TEXT NOT NULL,
        created_at      TEXT NOT NULL
    )
    """,
    """
    INSERT INTO conversation_events_v18
        (event_id, conversation_id, turn_id, message_id, kind, payload_json, created_at)
    SELECT event_id, conversation_id, turn_id, message_id, kind, payload_json, created_at
    FROM conversation_events
    """,
    "DROP TABLE conversation_events",
    "ALTER TABLE conversation_events_v18 RENAME TO conversation_events",
    """
    CREATE INDEX ix_conversation_events_conversation
        ON conversation_events(conversation_id, event_id)
    """,
)

# 第 19 版：一个角色可以有多条对话。唯一约束从"角色只有一条对话"改成"角色只有一条未归档
# 的对话"：归档旧对话之后才能开新的。SQLite 改不了列约束，只能重建这张表；它被 sessions
# 引用，所以升级事务要关掉外键检查（ModuleSchema.rebuilds）。
_V19 = (
    """
    CREATE TABLE conversations_v19 (
        conversation_id TEXT PRIMARY KEY,
        character_id    TEXT NOT NULL,
        created_at      TEXT NOT NULL,
        sealed_at       TEXT,
        predecessor_conversation_id TEXT REFERENCES conversations(conversation_id)
    )
    """,
    """
    INSERT INTO conversations_v19 (conversation_id, character_id, created_at)
    SELECT conversation_id, character_id, created_at FROM conversations
    """,
    "DROP TABLE conversations",
    "ALTER TABLE conversations_v19 RENAME TO conversations",
    # 在用的对话每个角色最多一条；已归档的不受限制。
    """
    CREATE UNIQUE INDEX ux_conversations_open
        ON conversations(character_id) WHERE sealed_at IS NULL
    """,
)

# 第 20 版：手动封存请求。用户点"封存这一段"之后、摘要写好之前，请求停在 pending，
# 这期间收消息会被拒绝；取消只改状态，窗口和消息不动。
_V20 = (
    """
    CREATE TABLE seal_requests (
        request_id      TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
        session_id      TEXT NOT NULL REFERENCES sessions(session_id),
        target          TEXT NOT NULL CHECK (target IN ('window', 'conversation')),
        state           TEXT NOT NULL CHECK (state IN ('pending', 'done', 'cancelled')),
        through_turn_seq INTEGER NOT NULL,
        result_session_id TEXT REFERENCES sessions(session_id),
        created_at      TEXT NOT NULL,
        finished_at     TEXT
    )
    """,
    # 一个窗口同时只有一次封存在等。
    """
    CREATE UNIQUE INDEX ux_seal_requests_pending
        ON seal_requests(session_id) WHERE state = 'pending'
    """,
)

# 第 21 版：对话级封存的结果——它开出来的是哪条对话。窗口级封存留空。
_V21 = (
    "ALTER TABLE seal_requests ADD COLUMN result_conversation_id TEXT"
    " REFERENCES conversations(conversation_id)",
)

# 第 22 版：回复任务分阶段。召回 → 组装 → 生成 → 采用四段各占一行上的一个值，
# 失败重试从当前阶段继续。升级时按已有数据回填：已经冻过输入的进 generate，
# 其余进 prepare；recall 这一段这一轮立即跳过。
_V22 = (
    "ALTER TABLE reply_jobs ADD COLUMN stage TEXT NOT NULL DEFAULT 'recall'",
    "UPDATE reply_jobs SET stage = 'generate' WHERE frozen_input IS NOT NULL",
    "UPDATE reply_jobs SET stage = 'prepare' WHERE stage = 'recall'",
)

# 第 23 版：保留窗口标识值，SQLite 同步更新已有外键，索引名称单独调整。
_V23 = (
    "ALTER TABLE sessions RENAME TO windows",
    "ALTER TABLE windows RENAME COLUMN session_id TO window_id",
    "ALTER TABLE windows RENAME COLUMN session_seq TO window_seq",
    "ALTER TABLE windows RENAME COLUMN predecessor_session_id TO predecessor_window_id",
    "ALTER TABLE turns RENAME COLUMN session_id TO window_id",
    "ALTER TABLE seal_requests RENAME COLUMN session_id TO window_id",
    "ALTER TABLE seal_requests RENAME COLUMN result_session_id TO result_window_id",
    "DROP INDEX ux_sessions_current",
    "CREATE UNIQUE INDEX ux_windows_current ON windows(conversation_id) WHERE status = 'current'",
)

# 第 24 版：每个封存窗口只交付一次标识，旧窗口由消费者按已有登记幂等确认。
_V24 = (
    """
    CREATE TABLE window_sealed_events (
        window_id TEXT PRIMARY KEY REFERENCES windows(window_id),
        character_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        available_at TEXT NOT NULL,
        acknowledged_at TEXT,
        failure_count INTEGER NOT NULL DEFAULT 0,
        last_error TEXT
    )
    """,
    """CREATE INDEX ix_window_sealed_events_pending
       ON window_sealed_events(available_at, created_at, window_id)
       WHERE acknowledged_at IS NULL""",
    """CREATE INDEX ix_window_sealed_events_order
       ON window_sealed_events(character_id, created_at, window_id)
       WHERE acknowledged_at IS NULL""",
    """INSERT INTO window_sealed_events(window_id, character_id, created_at, available_at)
       SELECT w.window_id, c.character_id, w.sealed_at, w.sealed_at
       FROM windows w JOIN conversations c ON c.conversation_id = w.conversation_id
       WHERE w.status = 'sealed' AND w.sealed_at IS NOT NULL""",
)


# 第 25 版：角色回复支持保存可选的日语配音台词，供日语声优引擎朗读；默认留空。
_V25 = (
    "ALTER TABLE messages ADD COLUMN response_ja TEXT",
)


CONVERSATION_SCHEMA = ModuleSchema(
    name="conversation",
    versions=(
        _V1, _V2, _V3, _V4, _V5, _V6, _V7, _V8, _V9, _V10, _V11, _V12, _V13, _V14, _V15, _V16, _V17, _V18,
        _V19, _V20, _V21, _V22, _V23, _V24, _V25,
    ),
    rebuilds=(19,),
    former_names=("chat",),
)
