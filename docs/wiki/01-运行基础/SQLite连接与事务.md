---
id: foundation.execute
version: "1.1"
updated_at: "2026-12-27"
title: SQLite 连接管理、事务与数据库迁移
module: sqlite
chapter: foundation.flow
tags: [sqlite]
prerequisites: []
additional_sources: []
related: [tutorial.plan]
---

# SQLite 连接管理、事务与数据库迁移

给消息表插入一行，再给回复任务表插入一行。第二次插入时应用报错。你希望第一次写入留下来吗？

如果留下来，用户刷新后能看到自己说过的话，后台却不知道还欠一条回复。为了复现这个问题，我们先把两张业务表缩小到一个能亲手检查的实验。

## 先猜结果，再读断言

[源码 · test_database.py](../../../backend_v2/tests/infrastructure/sqlite/test_database.py)

<!-- code: tests/infrastructure/sqlite/test_database.py :: async def test_write_commits_and_failed_write_rolls_back :: async def test_write_acquires_lock_on_first_access -->
```python
async def test_write_commits_and_failed_write_rolls_back(database):
    async with database.transaction() as session:
        await session.execute(text("CREATE TABLE samples (value INTEGER)"))
        await session.execute(text("INSERT INTO samples VALUES (1)"))

    with pytest.raises(ValueError, match="rollback probe"):
        async with database.transaction() as session:
            await session.execute(text("INSERT INTO samples VALUES (2)"))
            await session.execute(text("CREATE TABLE rolled_back (value INTEGER)"))
            raise ValueError("rollback probe")

    async with database.db_session() as session:
        assert list(await session.scalars(text("SELECT value FROM samples"))) == [1]
        assert await session.scalar(text(
            "SELECT name FROM sqlite_schema WHERE name = 'rolled_back'"
        )) is None
```

两次 INSERT 都真的执行过，第二次甚至建了一张新表。最后只读到 1，连新表都不见了。原因藏在两次退出 `async with` 的方式里。第一段正常结束，第二段带着异常退出。外层的 `pytest.raises` 在事务已经处理完异常之后才接住它。

把捕获异常的代码移进第二个事务里，吞掉这个人为抛出的 ValueError，再正常走出代码块，管理事务的一方就看不到失败了。这也是为什么业务代码不能随意捕获异常后返回一个看似正常的结果。

## 为什么读和写要开两个入口？

[源码 · database.py](../../../backend_v2/infrastructure/sqlite/database.py)

<!-- code: infrastructure/sqlite/database.py ::     @asynccontextmanager ::     async def close( -->
```python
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
        async with self._engine.connect() as connection:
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
```

先看 `db_session()`。应用共用一套连接池，每次查询却新开会话。读会话在连接上打开 `query_only`，误写会被 SQLite 拒绝。归还前必须把开关关掉，否则下位借用者拿到的可能还是只读连接。

再看 `transaction()`。沿普通写入路径把 `without_foreign_keys` 当作 False，真正重要的是 `session.begin()` 包住了 `yield session`。仓储里面执行的多条语句，都发生在这次暂停和恢复之间。事务脚本可以把同一个会话交给别的脚本，但不能随手提交其中一半。

另一个分支给重建旧表的迁移使用。需要暂时关闭外键时，必须在事务外切换。提交之前先跑外键检查，发现断开的引用便抛异常回滚。最后恢复连接开关。这跟普通业务写入走的是两条路径。

## 沿着一次 return 找出真正的提交点

回到最开始的两张表。你已经会打开事务了，接下来会遇到一个具体的组织问题。假设在消息服务里依次调用“保存消息”“登记任务”，两个方法各开一次事务。即使每个方法内部都能正确回滚，第二个失败时，第一个方法早已经返回了。我们最需要的保证恰好落在两个方法之间。

把这两个动作合成一个仓储操作，看看调用者实际写了多少行。

[源码 · conversation_store_sqlite.py](../../../backend_v2/features/conversation/conversation_store_sqlite.py)

<!-- code: features/conversation/conversation_store_sqlite.py ::     async def accept_message( ::     async def get_last_chat_times( -->
```python
    async def accept_message(
        self, conversation_id: str, command: MessageCommand, payload_hash: str,
    ) -> AcceptedMessage:
        """在一个事务里写入一条用户消息，并返回回执。

        Args:
            conversation_id: 对话标识。
            command: 收消息请求。
            payload_hash: 请求内容指纹。

        Returns:
            收消息结果；同一请求重放时与上次一致。
        """
        # 事务提交由 transaction() 在退出时完成，所以 202 一定对应已提交的行。
        async with self._database.transaction() as session:
            return await MessageAcceptance(
                session,
                counter=self._counter,
                turn_input_limit=self._turn_input_limit,
            ).run(conversation_id, command, payload_hash)
```

先按 Python 执行顺序读 `return await`。它先等脚本算出要返回的回执，再退出外面的异步上下文，最后调用方才拿到这个值。这里可以在三个地方停下来观察。

1. 脚本调用 `session.add(...)`，会话知道有对象待写。此时不能据此宣布消息已经保存。
2. 脚本调用 `await session.flush()`，把待写操作送到数据库。接下来同一事务可以用这些行继续工作，约束错误也可能在这里暴露。此时仍然可以回滚。
3. 脚本返回，仓储离开 `transaction()`，上面那段 `session.begin()` 才正常结束。如果提交本身失败，服务等到的是异常，拿不到刚刚组装好的成功回执。

因此，“把同一个 session 传下去”有具体含义。假如负责回执的脚本悄悄另开一次写事务，它可能要等外层交出写入权，外层却还在等它返回。只传入已经打开的会话，子步骤既能读到本次写入，也不必再争一次锁。

想亲手验证，先在本页第一条测试里单步走到 `raise ValueError` 前，使用**同一会话**执行读查询。你会看到 1 和 2。再走到测试最后重新打开的读会话，只剩 1。这两个观察都正确，差别在于哪一次事务已经结束。

## 两个人同时读到 READY，谁先拿到写入权？

[源码 · database.py](../../../backend_v2/infrastructure/sqlite/database.py)

<!-- code: infrastructure/sqlite/database.py ::         def begin_transaction( ::     def _require_open( -->
```python
        def begin_transaction(connection: Connection) -> None:
            """由 SQLAlchemy 显式控制 SQLite 事务的开始。
            """
            if connection.get_execution_options().get("sqlite_write"):
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                connection.exec_driver_sql("BEGIN DEFERRED")
```

上面的 `sqlite_write=True` 在这里派上用场。写事务首次真正访问数据库时就用 `BEGIN IMMEDIATE` 申请写入权，即便第一条业务 SQL 只是 SELECT。这样才能在一次写事务里先查再改。另一个写入者要等，等到超时仍可能失败。是否允许领取，仍要看业务条件。

[源码 · test_database.py](../../../backend_v2/tests/infrastructure/sqlite/test_database.py)

<!-- code: tests/infrastructure/sqlite/test_database.py :: async def test_write_acquires_lock_on_first_access :: async def test_close_rejects_new_session -->
```python
async def test_write_acquires_lock_on_first_access(database):
    async with database.transaction() as session:
        assert await session.scalar(text("SELECT 1")) == 1
        with closing(sqlite3.connect(database.path, timeout=0)) as competing_connection:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                competing_connection.execute("BEGIN IMMEDIATE")
```

这里故意让第二条连接等待零秒，于是能立刻观察到锁。现在可以解释为什么不能在写事务里等模型生成几十秒了。它会把其他毫不相关的写入也拖住。项目把领取、外部调用和提交拆开，中间靠[租约](../04-后台任务/租约与恢复.md)保持执行权。

## 第二次启动，怎么知道哪些建表语句不用再跑？

第一次动手时，我们在一个新文件上调用了 `SchemaMigrator.apply`。如果每次启动都把初始化 SQL 重放一遍，建表语句或许能用 IF NOT EXISTS 对付过去，给旧表加一列、搬运旧数据就不能只靠这几个词。程序需要记住每个模块已经走到了哪一步。

[源码 · schema.py](../../../backend_v2/infrastructure/sqlite/schema.py)

<!-- code: infrastructure/sqlite/schema.py ::     async def apply(self, modules: ::     async def _adopt_former_names( -->
```python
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
```

假设对话模块有三个版本。第一版建消息表，第二版加一列，第三版用旧记录填充新列。这是为了演算编的小例子。今天的程序能处理三个版本，所以 latest 为 3。

| 台账读数 | 下一步 |
| --- | --- |
| 0 | 先查旧模块名，确实是新库才从第一步开始 |
| 1 | 保留原来的表，只做第 2、3 步 |
| 3 | 直接跳过，不必反复改动已升级的数据 |
| 4 | 说明这份库曾被更新的程序处理过，当前程序拒绝继续 |

这里的版本属于模块。对话升级到了 3，并不能推出记忆也升级到了 3。接下来只看读数为 1 的那条路径。

[源码 · schema.py](../../../backend_v2/infrastructure/sqlite/schema.py)

<!-- code: infrastructure/sqlite/schema.py ::     async def _upgrade(self, module: -->
```python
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
```

这两段 range 看起来差了一位。第一处 `range(applied + 1, module.latest + 1)` 得到 2、3，拿版本号去问有没有涉及重建表。第二处 `range(applied, module.latest)` 得到 1、2，拿的是序列下标。下标 1 指向第 2 版的脚本，所以上下两处选中的其实是同一批变动。

最后的 INSERT 负责第一次登记，遇到同一模块已经有记录时就更新它。假如第 3 步填充数据失败，第 2 步加的列也会回滚，台账仍是 1。修好后重新启动，从第 2 步继续。这里一起回滚的是这个模块本次待升的步骤，不能据此推断先前已经提交的别的模块也会退回去。

把这个例子和任务恢复分开看。迁移回答“现在的代码能读这份库吗”，任务恢复回答“昨天已经生成、还没审核的日记从哪一步继续”。数据库版本不变，程序每次意外退出仍然会遇到第二个问题。

```powershell
../backend/.venv/Scripts/python.exe -m pytest -q tests/infrastructure/sqlite/test_schema.py
```

## 验证

```powershell
../backend/.venv/Scripts/python.exe -m pytest -q tests/infrastructure/sqlite/test_database.py
```

回到[启动过程](应用启动与关闭.md)，现在能分清两个生命周期了。数据库入口跟随应用，会话只陪伴一次操作。接下来试试[两个人同时修改设置](../02-角色与设置/创建角色与保存设置.md)，那里写的是文件。

[学习路线](../阅读导航.md) · [首页](../README.md)
