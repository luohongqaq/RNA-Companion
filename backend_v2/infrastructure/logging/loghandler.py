"""把应用日志排队并批量写入独立的 SQLite 文件。"""

import asyncio
import logging
import sqlite3
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Thread

from shared.time import BackendTime


class SQLiteLogHandler(logging.Handler):
    """将日志交给唯一写入线程处理。"""

    def __init__(self, path: Path, *, level: str, retention_days: int) -> None:
        """准备日志表、清理过期记录并启动后台线程。
        """
        super().__init__(level)
        self._path = path
        self._queue: Queue[logging.LogRecord | None] = Queue(maxsize=2048)
        self._stopped = False
        self._dropped = 0
        self._thread: Thread | None = None
        self._retention_days = retention_days
        path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = BackendTime.now() - timedelta(days=retention_days)
        with closing(sqlite3.connect(path, timeout=2)) as connection, connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS logs (
                    id INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    level TEXT NOT NULL,
                    logger_name TEXT NOT NULL,
                    message TEXT NOT NULL,
                    http_request_id TEXT,
                    method TEXT,
                    route TEXT,
                    status_code INTEGER,
                    duration_ms REAL,
                    span_id TEXT,
                    parent_id TEXT,
                    operation TEXT,
                    status TEXT,
                    error_type TEXT
                )
            """)
            self._add_missing_columns(connection)
            connection.execute("CREATE INDEX IF NOT EXISTS ix_logs_timestamp ON logs(timestamp)")
            connection.execute("CREATE INDEX IF NOT EXISTS ix_logs_request ON logs(http_request_id)")
            connection.execute("DELETE FROM logs WHERE timestamp < ?", (cutoff.isoformat(),))
        # 启动时已经清过一次；常驻进程靠写入线程按天补做。
        self._last_cleanup = BackendTime.now().date()
        self._thread = Thread(target=self._write, name="v2-sqlite-logs", daemon=True)
        self._thread.start()

    # 链路字段可能不在已有的表里：写入前按列补齐，否则 INSERT 会失败。
    _TRACE_COLUMNS = ("span_id", "parent_id", "operation", "status", "error_type")

    _INSERT = """INSERT INTO logs (
        timestamp, level, logger_name, message, http_request_id,
        method, route, status_code, duration_ms,
        span_id, parent_id, operation, status, error_type
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

    @classmethod
    def _add_missing_columns(cls, connection: sqlite3.Connection) -> None:
        """为已存在的日志表补齐链路字段。

        Args:
            connection: 已打开的日志库连接。
        """
        # CREATE TABLE IF NOT EXISTS 不会修改已存在的表：不逐列补齐的话，
        # 早于这些列的日志库会因为缺少 span_id 直接写入失败。
        existing = {row[1] for row in connection.execute("PRAGMA table_info(logs)")}
        for name in cls._TRACE_COLUMNS:
            if name not in existing:
                # 列名来自本类常量，不是外部输入。
                connection.execute(f"ALTER TABLE logs ADD COLUMN {name} TEXT")

    def emit(self, record: logging.LogRecord) -> None:
        """非阻塞地接收记录，队列满时保留控制台输出。
        """
        if self._stopped:
            return
        try:
            self._queue.put_nowait(record)
        except Full:
            self._dropped += 1
            if self._dropped == 1:
                print("V2 SQLite 日志队列已满。", file=sys.stderr)

    def _write(self) -> None:
        """批量提交日志，处理完停止标记前的记录后退出。
        """
        connection = None
        try:
            stopping = False
            while not stopping:
                first = self._queue.get()
                if first is None:
                    break
                batch = [first]
                while len(batch) < 100:
                    try:
                        record = self._queue.get_nowait()
                    except Empty:
                        break
                    if record is None:
                        stopping = True
                        break
                    batch.append(record)
                try:
                    if connection is None:
                        connection = sqlite3.connect(self._path, timeout=2)
                    with connection:
                        self._drop_expired(connection)
                        connection.executemany(
                            self._INSERT, [self._build_row(record) for record in batch],
                        )
                except Exception as exc:
                    self._write_one_by_one(connection, batch, exc)
        finally:
            if connection is not None:
                connection.close()

    def _write_one_by_one(
        self, connection: sqlite3.Connection, batch: list[logging.LogRecord], exc: Exception,
    ) -> None:
        """整批写失败时逐条重写：一条坏记录不该带走同批的其它日志。

        Args:
            connection: 已打开的日志库连接。
            batch: 这一批没能写进去的记录。
            exc: 整批失败时的异常，只用来报告。
        """
        if connection is None:
            print(
                f"V2 SQLite 日志写入失败（{type(exc).__name__}，{len(batch)} 条）。", file=sys.stderr,
            )
            return
        print(
            f"V2 SQLite 日志批量写入失败（{type(exc).__name__}，{len(batch)} 条），改为逐条写入。",
            file=sys.stderr,
        )
        for record in batch:
            try:
                with connection:
                    connection.executemany(self._INSERT, [self._build_row(record)])
            except Exception:
                continue

    def _drop_expired(self, connection: sqlite3.Connection) -> None:
        """每天删一次过期记录。

        构造时删一次；进程常驻时不按天清理，过期行会一直留着。

        Args:
            connection: 已打开的日志库连接。
        """
        today = BackendTime.now().date()
        if today == self._last_cleanup:
            return
        cutoff = BackendTime.now() - timedelta(days=self._retention_days)
        connection.execute("DELETE FROM logs WHERE timestamp < ?", (cutoff.isoformat(),))
        self._last_cleanup = today

    @staticmethod
    def _build_row(record: logging.LogRecord) -> tuple:
        """把日志时间转成 UTC，提取可查询的 HTTP 字段。
        """
        return (
            datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            record.levelname,
            record.name,
            record.getMessage(),
            getattr(record, "http_request_id", None),
            getattr(record, "method", None),
            getattr(record, "route", None),
            getattr(record, "status_code", None),
            getattr(record, "duration_ms", None),
            getattr(record, "span_id", None),
            getattr(record, "parent_id", None),
            getattr(record, "operation", None),
            getattr(record, "status", None),
            getattr(record, "error_type", None),
        )

    def close(self) -> None:
        """停止接收日志，排空队列并关闭写线程。
        """
        self.acquire()
        try:
            if self._stopped:
                return
            self._stopped = True
        finally:
            self.release()
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join()
        if self._dropped:
            print(f"V2 SQLite 日志因队列满跳过了 {self._dropped} 条。", file=sys.stderr)
        super().close()


@asynccontextmanager
async def persist_logs(path: Path, *, level: str, retention_days: int) -> AsyncIterator[None]:
    """在应用运行期间安装 SQLite 日志处理器。
    """
    handler = await asyncio.to_thread(SQLiteLogHandler, path, level=level, retention_days=retention_days)
    logger = logging.getLogger("rna_companion")
    previous_level = logger.level
    logger.setLevel(min(logger.getEffectiveLevel(), handler.level))
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        await asyncio.to_thread(handler.close)
