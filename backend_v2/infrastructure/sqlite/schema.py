"""按模块应用建表脚本并记录版本。"""

from collections.abc import Sequence

from sqlalchemy import text

from shared.time import BackendTime

from .database import SQLiteDatabase
from .domain.schema import ModuleSchema


# 版本台账由迁移器自己建，不经过任何模块脚本：它必须先于一切存在。
_VERSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS schema_versions (
    module     TEXT PRIMARY KEY,
    version    INTEGER NOT NULL,
    applied_at TEXT NOT NULL
)
"""


class SchemaMigrator:
    """把业务库升级到各模块的最新版本。

    Args:
        database: 已经打开的业务库。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        """绑定待升级的业务库，迁移步骤在调用 apply 时执行。"""
        self._database = database

    async def apply(self, modules: Sequence[ModuleSchema]) -> None:
        """依次升级每个模块，库版本高于代码支持时拒绝启动。

        Args:
            modules: 要应用到最新版本的模块脚本。

        Raises:
            RuntimeError: 库里的版本高于代码支持的版本，说明代码比库旧。
        """
        await self._ensure_versions_table()
        for module in modules:
            applied = await self._applied_version(module.name)
            if applied == 0:
                applied = await self._adopt_former_names(module)
            if applied > module.latest:
                # 回退过代码却连上了被新代码升过的库：继续跑会往结构对不上的表里写。
                raise RuntimeError(
                    f"模块 {module.name} 的库版本是 {applied}，高于代码支持的 {module.latest}。"
                )
            if applied < module.latest:
                await self._upgrade(module, applied)

    async def _adopt_former_names(self, module: ModuleSchema) -> int:
        """把台账里的旧模块名改成新名字，返回它在旧名字下的版本号。

        Args:
            module: 当前模块脚本。

        Returns:
            旧名字下的版本号；没有旧记录时返回 0，按新模块处理。
        """
        for former in module.former_names:
            version = await self._applied_version(former)
            if version == 0:
                continue
            async with self._database.transaction() as session:
                await session.execute(
                    text("UPDATE schema_versions SET module = :new WHERE module = :old"),
                    {"new": module.name, "old": former},
                )
            return version
        return 0

    async def _ensure_versions_table(self) -> None:
        """在台账缺失时建表。
        """
        async with self._database.transaction() as session:
            await session.execute(text(_VERSIONS_TABLE))

    async def _applied_version(self, module: str) -> int:
        """读取模块当前版本，没有记录时按 0 处理。

        Args:
            module: 模块名。

        Returns:
            台账里记录的版本号。
        """
        async with self._database.db_session() as session:
            result = await session.execute(
                text("SELECT version FROM schema_versions WHERE module = :module"),
                {"module": module},
            )
            row = result.first()
        return 0 if row is None else int(row[0])

    async def _upgrade(self, module: ModuleSchema, applied: int) -> None:
        """在一个事务里执行模块所有待升版本并写台账。

        Args:
            module: 要升级的模块脚本。
            applied: 库里当前版本。
        """
        # 该模块的全部待升语句和版本记录共用一个事务：中途失败时表结构和版本一起回滚，
        # 重启后从原版本重来，不会留下"表建了一半、版本已经前进"的库。
        pending = range(applied + 1, module.latest + 1)
        async with self._database.transaction(
            without_foreign_keys=any(number in module.rebuilds for number in pending),
        ) as session:
            for version in range(applied, module.latest):
                for statement in module.versions[version]:
                    await session.execute(text(statement))
            await session.execute(
                text(
                    """
                    INSERT INTO schema_versions (module, version, applied_at)
                    VALUES (:module, :version, :applied_at)
                    ON CONFLICT(module) DO UPDATE
                        SET version = excluded.version, applied_at = excluded.applied_at
                    """
                ),
                {
                    "module": module.name,
                    "version": module.latest,
                    "applied_at": BackendTime.now().isoformat(),
                },
            )
