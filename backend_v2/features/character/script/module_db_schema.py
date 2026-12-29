"""character 的建表脚本。

角色模块的迁移入口按版本应用这些定义。登记表保存角色标识和相对资源路径，
角色卡与图片仍在目录中。对应的 ORM 映射见 store/orm_models.py。
"""

from infrastructure.sqlite import ModuleSchema


# 第 1 版：登记过的角色。id 由服务生成，角色名唯一——用户看到的是名字，
# 重名才是真的冲突。resource_path 是角色目录相对根目录的路径，不存绝对路径。
_V1 = (
    """
    CREATE TABLE characters (
        character_id     TEXT PRIMARY KEY,
        name             TEXT NOT NULL UNIQUE,
        user_appellation TEXT NOT NULL,
        resource_path    TEXT NOT NULL,
        registered_at    TEXT NOT NULL,
        updated_at       TEXT NOT NULL
    )
    """,
)

CHARACTER_SCHEMA = ModuleSchema("character", (_V1,))
