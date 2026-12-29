"""管理业务 SQLite 的连接和事务。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import URL, event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool


class SQLiteDatabase:
    """为同一个数据库复用引擎，为每次操作创建独立会话。"""

    def __init__(self, path: Path) -> None:
        """为指定文件准备异步连接池和会话工厂。
        """
        self.path = path.resolve()
        self._closed = False
        # 同一库只能有一个写者。让等待写锁的协程在借连接前排队，保留读连接。
        self._writer_lock = asyncio.Lock()
        self._engine = create_async_engine(
            URL.create("sqlite+aiosqlite", database=str(self.path)),
            poolclass=AsyncAdaptedQueuePool,
            pool_size=4,
            max_overflow=0,
            pool_timeout=5.0,
            connect_args={"timeout": 5.0},
        )
        self._sessions = async_sessionmaker(
            self._engine, expire_on_commit=False, autoflush=False,
        )

        # 注册器，每次创建连接时启用外键、WAL 和完整同步
        @event.listens_for(self._engine.sync_engine, "connect")
        def configure_connection(dbapi_connection, _connection_record) -> None:
            """为新连接启用外键、WAL 和完整同步。
            """
            dbapi_connection.isolation_level = None
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA journal_mode=WAL")
                if cursor.fetchone()[0] != "wal":
                    raise RuntimeError(f"无法启用 SQLite WAL：{self.path}")
                cursor.execute("PRAGMA synchronous=FULL")
            finally:
                cursor.close()

        # 注册器，每次开始事务时使用显式事务
        @event.listens_for(self._engine.sync_engine, "begin")
        def begin_transaction(connection: Connection) -> None:
            """由 SQLAlchemy 显式控制 SQLite 事务的开始。
            """
            if connection.get_execution_options().get("sqlite_write"):
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                connection.exec_driver_sql("BEGIN DEFERRED")

    def _require_open(self) -> None:
        """在获取新会话前检查数据库是否已关闭。
        """
        if self._closed:
            raise RuntimeError("SQLite 数据库已关闭。")

    async def open(self) -> None:
        """创建数据目录，打开数据库并验证连接可用。
        """
        self._require_open()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with self.db_session() as session:
            await session.execute(text("SELECT 1"))

    @asynccontextmanager
    async def db_session(self) -> AsyncIterator[AsyncSession]:
        """为一次读取提供独立会话，退出时回滚未提交的修改。

        Yields:
            只读会话；在里面写库会直接报错。
        """
        self._require_open()
        async with self._sessions() as session:
            # 只读会话在连接上硬性禁止写入：读不占写锁不靠调用方自觉选对入口。
            await session.execute(text("PRAGMA query_only=ON"))
            try:
                yield session
            finally:
                await session.execute(text("PRAGMA query_only=OFF"))

    @asynccontextmanager
    async def transaction(self, *, without_foreign_keys: bool = False) -> AsyncIterator[AsyncSession]:
        """提供写事务，正常退出时提交，异常退出时回滚。

        写事务在首次访问数据库时取得 SQLite 写锁。

        Args:
            without_foreign_keys: 事务期间关闭外键检查，供重建被别人引用的表。
                提交前仍会核对一次，对不上就回滚。

        Yields:
            写事务会话。
        """
        self._require_open()
        async with self._writer_lock, self._engine.connect() as connection:
            await connection.execution_options(sqlite_write=True)
            # 外键开关只能在事务外改：拿到驱动连接先关掉，事务结束后再打开，
            # 否则这条连接回到池子里还带着"外键不检查"的状态。
            raw = None
            if without_foreign_keys:
                raw = (await connection.get_raw_connection()).driver_connection
                await raw.execute("PRAGMA foreign_keys=OFF")
            try:
                async with self._sessions(bind=connection) as session:
                    async with session.begin():
                        yield session
                        if without_foreign_keys:
                            broken = (await session.execute(text("PRAGMA foreign_key_check"))).all()
                            if broken:
                                raise RuntimeError(f"重建后外键不成立：{broken[:5]}")
            finally:
                if raw is not None:
                    await raw.execute("PRAGMA foreign_keys=ON")

    async def close(self) -> None:
        """在调用方退出全部会话后释放连接池。
        """
        if not self._closed:
            await self._engine.dispose()
            self._closed = True


@asynccontextmanager
async def open_sqlite(path: Path) -> AsyncIterator[SQLiteDatabase]:
    """打开业务库，退出时释放连接池，覆盖打开途中失败的情况。
    """
    database = SQLiteDatabase(path)
    try:
        await database.open()
        yield database
    finally:
        await database.close()
