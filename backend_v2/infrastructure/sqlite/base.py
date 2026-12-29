"""ORM 模型的公共基类。"""

from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase


class Base(AsyncAttrs, DeclarativeBase):
    """所有 ORM 模型的基类。

    AsyncAttrs 提供 awaitable_attrs：异步会话里访问关系必须显式 await。
    表结构以各模块 module_db_schema.py 的建表脚本为准，模型只描述怎么读写，
    两者的一致性由 tests/architecture/test_schema_drift.py 校验。
    """
