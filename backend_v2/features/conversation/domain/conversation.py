"""定义已归档对话的写入限制。

收消息和封存脚本检查归档状态，发现对话已归档时抛出业务异常。
归档对话仍可读取，查询结果在 contracts.conversation 中定义。
"""

from shared.errors import InvalidStateError


class ConversationSealed(InvalidStateError):
    """这条对话已经归档，只能看、不能再说话。"""

    code = "conversation_sealed"
