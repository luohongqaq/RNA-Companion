"""把角色登记表的行转换为角色业务对象。

查询脚本在会话内提取角色标识、名称、称呼和资源路径，避免 ORM 行传到服务层。
公开字段由角色对象输出，文件内容由资源组件读取。
"""

from contracts.character import Character
from .orm_models import CharacterRow


class CharacterMapper:
    """角色的行与领域对象互转。"""

    @staticmethod
    def from_row(row: CharacterRow) -> Character:
        """把数据库行转成角色。

        Args:
            row: 已加载的 ORM 行对象。

        Returns:
            角色。
        """

        return Character(
            character_id=row.character_id,
            name=row.name,
            user_appellation=row.user_appellation,
            resource_path=row.resource_path,
        )
