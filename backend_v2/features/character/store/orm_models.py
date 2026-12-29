"""描述角色登记表在 SQLAlchemy 中的字段映射。

仓储脚本通过 CharacterRow 查询和修改登记信息。实际建表与升级由 script/module_db_schema.py
负责，架构测试检查两份描述是否一致。
"""

from datetime import datetime

from sqlalchemy import Text
from sqlalchemy.orm import Mapped, mapped_column

from infrastructure.sqlite.base import Base
from infrastructure.sqlite.types import UTCDateTime


class CharacterRow(Base):
    """登记过的角色：一个目录一行。"""

    __tablename__ = "characters"

    character_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # 角色名唯一：id 是服务生成的，重名才是用户能感知到的冲突。
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    user_appellation: Mapped[str] = mapped_column(Text, nullable=False)
    resource_path: Mapped[str] = mapped_column(Text, nullable=False)
    registered_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
