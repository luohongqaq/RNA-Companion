"""带前缀的标识生成。"""

from uuid import uuid4


class IdGenerator:
    """生成带前缀的随机标识。

    前缀只用于日志和人工排查，不参与排序；同一前缀的标识只保证唯一。
    """

    @staticmethod
    def new(prefix: str) -> str:
        """生成一个带前缀的新标识。

        Args:
            prefix: 对象类型前缀，例如 conversation。

        Returns:
            形如 conversation_3f2a… 的字符串。
        """
        return f"{prefix}_{uuid4().hex}"
