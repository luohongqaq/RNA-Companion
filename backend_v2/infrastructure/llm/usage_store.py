"""把模型调用次数、耗时和 token 用量按日按模型写入日志 SQLite 库。

由应用装配层绑定 `logs.sqlite3` 路径，供 `LlmChatClient` 在每次请求结束后记录，
并由设置页调用统计接口读取。独立于业务库 `companion.db`，不保存消息正文和密钥。
"""

import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock

from shared.llm import LlmUsage
from shared.time import BackendTime


class SQLiteModelUsageStore:
    """按日期和模型名累加模型调用及 token 用量。"""

    def __init__(self, path: Path) -> None:
        """确保运行统计表存在，并初始化进程内写锁。

        Args:
            path: 运行日志 SQLite 文件路径（通常为 `logs.sqlite3`）。
        """
        self._path = path
        self._lock = Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, closing(sqlite3.connect(path, timeout=2)) as connection, connection:
            connection.execute("PRAGMA journal_mode=WAL")
            self._ensure_schema(connection)

    @staticmethod
    def _ensure_schema(connection: sqlite3.Connection) -> None:
        """创建或迁移按日期、模型和角色统计的用量表。"""
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_usage_daily (
                usage_date TEXT NOT NULL,
                model TEXT NOT NULL,
                character_id TEXT NOT NULL DEFAULT '',
                call_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                timeout_count INTEGER NOT NULL DEFAULT 0,
                elapsed_seconds REAL NOT NULL DEFAULT 0.0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (usage_date, model, character_id)
            )
            """
        )
        columns = {row[1] for row in connection.execute("PRAGMA table_info(llm_usage_daily)")}
        if "character_id" in columns:
            return
        # 旧表主键缺少 character_id，迁移时把历史记录归入空串（全局汇总仍包含它们）。
        connection.execute("ALTER TABLE llm_usage_daily RENAME TO llm_usage_daily_legacy")
        connection.execute(
            """
            CREATE TABLE llm_usage_daily (
                usage_date TEXT NOT NULL,
                model TEXT NOT NULL,
                character_id TEXT NOT NULL DEFAULT '',
                call_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                timeout_count INTEGER NOT NULL DEFAULT 0,
                elapsed_seconds REAL NOT NULL DEFAULT 0.0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (usage_date, model, character_id)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO llm_usage_daily (
                usage_date, model, character_id, call_count, failed_count, timeout_count,
                elapsed_seconds, input_tokens, output_tokens, cache_hit_tokens, total_tokens
            )
            SELECT
                usage_date, model, '', call_count, failed_count, timeout_count,
                elapsed_seconds, input_tokens, output_tokens, cache_hit_tokens, total_tokens
            FROM llm_usage_daily_legacy
            """
        )
        connection.execute("DROP TABLE llm_usage_daily_legacy")

    def record(
        self,
        model: str,
        elapsed_seconds: float,
        status: str,
        usage: LlmUsage | None,
        *,
        character_id: str = "",
    ) -> None:
        """记录一次已完成或失败的模型调用。

        Args:
            model: 模型名。
            elapsed_seconds: 本次调用耗时（秒）。
            status: 调用状态，`ok`、`timeout` 或 `failed`。
            usage: 厂商报告的 token 用量；未报告时按 0 累加。
            character_id: 归属角色标识；为空表示全局或连接测试调用。
        """
        usage_date = BackendTime.local(BackendTime.now()).date().isoformat()
        failed_delta = int(status != "ok")
        timeout_delta = int(status == "timeout")
        input_tokens = usage.input_tokens or 0 if usage is not None else 0
        output_tokens = usage.output_tokens or 0 if usage is not None else 0
        cache_hit_tokens = usage.cache_hit_tokens or 0 if usage is not None else 0
        if usage is None:
            total_tokens = 0
        elif usage.total_tokens is not None:
            total_tokens = usage.total_tokens
        else:
            total_tokens = input_tokens + output_tokens

        with self._lock, closing(sqlite3.connect(self._path, timeout=2)) as connection, connection:
            connection.execute(
                """
                INSERT INTO llm_usage_daily (
                    usage_date, model, character_id, call_count, failed_count, timeout_count,
                    elapsed_seconds, input_tokens, output_tokens, cache_hit_tokens, total_tokens
                ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(usage_date, model, character_id) DO UPDATE SET
                    call_count = call_count + 1,
                    failed_count = failed_count + excluded.failed_count,
                    timeout_count = timeout_count + excluded.timeout_count,
                    elapsed_seconds = elapsed_seconds + excluded.elapsed_seconds,
                    input_tokens = input_tokens + excluded.input_tokens,
                    output_tokens = output_tokens + excluded.output_tokens,
                    cache_hit_tokens = cache_hit_tokens + excluded.cache_hit_tokens,
                    total_tokens = total_tokens + excluded.total_tokens
                """,
                (
                    usage_date,
                    model,
                    character_id,
                    failed_delta,
                    timeout_delta,
                    max(0.0, elapsed_seconds),
                    input_tokens,
                    output_tokens,
                    cache_hit_tokens,
                    total_tokens,
                ),
            )

    def summarize(self, *, character_id: str | None = None) -> list[dict]:
        """按模型汇总已记录的调用次数、平均耗时与 token 用量。

        Args:
            character_id: 指定角色标识时仅汇总该角色；为 None 时汇总全部调用。

        Returns:
            按总 token 数和调用次数降序排列的模型统计列表。
        """
        params: tuple[str, ...] = ()
        where = ""
        if character_id is not None:
            where = "WHERE character_id = ?"
            params = (character_id,)
        with self._lock, closing(sqlite3.connect(self._path, timeout=2)) as connection:
            rows = connection.execute(
                f"""
                SELECT
                    model,
                    SUM(call_count),
                    SUM(failed_count),
                    SUM(timeout_count),
                    SUM(elapsed_seconds),
                    SUM(input_tokens),
                    SUM(output_tokens),
                    SUM(cache_hit_tokens),
                    SUM(total_tokens)
                FROM llm_usage_daily
                {where}
                GROUP BY model
                ORDER BY SUM(total_tokens) DESC, SUM(call_count) DESC, model ASC
                """,
                params,
            ).fetchall()

        results: list[dict] = []
        for (
            model,
            call_count,
            failed_count,
            timeout_count,
            elapsed_seconds,
            input_tokens,
            output_tokens,
            cache_hit_tokens,
            total_tokens,
        ) in rows:
            results.append(
                {
                    "model": model,
                    "count": call_count,
                    "average": round(elapsed_seconds / call_count, 2) if call_count else 0.0,
                    "failed": failed_count,
                    "timeouts": timeout_count,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_hit_tokens": cache_hit_tokens,
                    "total_tokens": total_tokens,
                }
            )
        return results
