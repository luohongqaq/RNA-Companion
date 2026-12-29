"""测试用的生成输入：固定的材料与上下文，按字符数计数。"""

from collections.abc import Awaitable, Callable

from features.reply import ReplyInputProcessor
from features.reply.domain.reply_input import CharacterMaterial, ReplyContext


MaterialSource = Callable[[str], Awaitable[CharacterMaterial]]
ContextSource = Callable[[str, str], Awaitable[ReplyContext]]


class CountingCounter:
    """每个字符算一个 token，版本固定。"""

    @property
    def version(self) -> str:
        """返回固定的版本串。

        Returns:
            测试用版本。
        """

        return "test-v1"

    def count(self, text: str) -> int:
        """按字符数计 token。

        Args:
            text: 待计数的文本。

        Returns:
            字符数。
        """

        return len(text)

    def count_messages(self, messages) -> int:
        """按消息计 token：角色、正文和每条消息的协议开销各算一点。

        Args:
            messages: (角色, 正文) 序列。

        Returns:
            token 数。
        """

        return sum(len(role) + len(content) + 3 for role, content in messages)


def character_material() -> CharacterMaterial:
    """固定的角色材料：卡和提示词各 10 个字。

    Returns:
        测试用材料。
    """

    return CharacterMaterial(
        character_name="测试角色",
        user_appellation="你",
        card="x" * 10,
        system_prompt="y" * 10,
        poses=("正面自然站姿",),
        expressions=("平静",),
        default_pose="正面自然站姿",
        default_expression="平静",
    )


def build_input_processor(
    material: MaterialSource | None = None,
    context: ContextSource | None = None,
    limit_tokens: int | None = None,
) -> ReplyInputProcessor:
    """造一个用替身的组装器。

    默认给固定材料与空上下文；测试要验历史或超限时自己传。

    Args:
        material: 角色材料来源；None 用固定材料。
        context: 上下文来源；None 用空上下文。
        limit_tokens: 输入上限；None 表示不检查。

    Returns:
        已装配好的组装器。
    """

    async def fixed_material(_conversation_id: str) -> CharacterMaterial:
        return character_material()

    async def empty_context(_conversation_id: str, _turn_id: str) -> ReplyContext:
        return ReplyContext(history=(), current_input=())

    return ReplyInputProcessor(
        material or fixed_material,
        context or empty_context,
        CountingCounter(),
        limit_tokens,
    )
