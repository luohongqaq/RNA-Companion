"""验证旧日志表能补齐链路字段并写入新记录。"""

import logging
import sqlite3
from contextlib import closing
from datetime import date

from infrastructure.logging.loghandler import SQLiteLogHandler


OLD_TABLE = """
CREATE TABLE logs (
    id INTEGER PRIMARY KEY,
    timestamp TEXT NOT NULL,
    level TEXT NOT NULL,
    logger_name TEXT NOT NULL,
    message TEXT NOT NULL,
    http_request_id TEXT,
    method TEXT,
    route TEXT,
    status_code INTEGER,
    duration_ms REAL
)
"""


def make_record() -> logging.LogRecord:
    """构造一条带链路字段的阶段记录。

    Returns:
        可直接交给写入器的日志记录。
    """
    record = logging.LogRecord("rna_companion.stage", logging.INFO, __file__, 1, "settings.get", None, None)
    record.http_request_id = "req"
    record.span_id = "2"
    record.parent_id = "1"
    record.operation = "settings.get"
    record.status = "ok"
    record.error_type = None
    record.duration_ms = 1.5
    return record


def test_old_table_gains_trace_columns_and_keeps_rows(tmp_path):
    path = tmp_path / "logs.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(OLD_TABLE)
        connection.execute(
            "INSERT INTO logs (timestamp, level, logger_name, message) VALUES ('t', 'INFO', 'old', 'kept')"
        )

    handler = SQLiteLogHandler(path, level="INFO", retention_days=30)
    try:
        handler.emit(make_record())
    finally:
        handler.close()

    with closing(sqlite3.connect(path)) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(logs)")}
        rows = connection.execute(
            "SELECT message, span_id, parent_id, operation, status FROM logs ORDER BY id"
        ).fetchall()

    assert {"span_id", "parent_id", "operation", "status", "error_type"} <= columns
    assert rows == [
        ("kept", None, None, None, None),
        ("settings.get", "2", "1", "settings.get", "ok"),
    ]


def test_expired_rows_are_dropped_once_a_day(tmp_path):
    path = tmp_path / "logs.sqlite3"
    handler = SQLiteLogHandler(path, level="INFO", retention_days=1)
    try:
        # 模拟"上次清理是很久以前"：下一次写日志时一并删掉过期行。
        handler._last_cleanup = date(2000, 1, 1)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "INSERT INTO logs (timestamp, level, logger_name, message) "
                "VALUES ('2000-01-01T00:00:00+00:00', 'INFO', 'old', 'expired')"
            )
        handler.emit(make_record())
    finally:
        handler.close()

    with closing(sqlite3.connect(path)) as connection:
        messages = [row[0] for row in connection.execute("SELECT message FROM logs ORDER BY id")]

    assert messages == ["settings.get"]
