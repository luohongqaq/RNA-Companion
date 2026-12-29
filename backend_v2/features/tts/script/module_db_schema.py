"""定义语音合成（TTS）模块的 SQLite 表结构与迁移入口。

应用启动时由 `app/assembly.py` 调用 `migrate()`，建立角色音色档案表
`tts_voice_profiles` 与音频落盘缓存索引表 `tts_audio_cache`。
两张表归 `tts` 模块所有，遵守 D-22 不与其他模块表建立跨模块外键。
"""

from infrastructure.sqlite import ModuleSchema, SQLiteDatabase, SchemaMigrator

_V1 = (
    """
    CREATE TABLE IF NOT EXISTS tts_voice_profiles (
        character_id         TEXT PRIMARY KEY,
        provider             TEXT NOT NULL,
        enabled              INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        speed                REAL NOT NULL DEFAULT 1.0,
        provider_config_json TEXT NOT NULL,
        config_fingerprint   TEXT NOT NULL,
        created_at           TEXT NOT NULL,
        updated_at           TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tts_audio_cache (
        cache_key        TEXT PRIMARY KEY,
        message_id       TEXT NOT NULL,
        character_id     TEXT NOT NULL,
        provider         TEXT NOT NULL,
        speech_text      TEXT NOT NULL,
        emotion          TEXT,
        media_type       TEXT NOT NULL,
        relative_path    TEXT NOT NULL,
        byte_size        INTEGER NOT NULL,
        created_at       TEXT NOT NULL,
        last_accessed_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_tts_audio_cache_message
        ON tts_audio_cache(message_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_tts_audio_cache_character
        ON tts_audio_cache(character_id, last_accessed_at)
    """,
)

TTS_SCHEMA = ModuleSchema(name="tts", versions=(_V1,))


async def migrate(database: SQLiteDatabase) -> None:
    """将语音合成模块的表结构迁移到最新版本。"""
    await SchemaMigrator(database).apply((TTS_SCHEMA,))
