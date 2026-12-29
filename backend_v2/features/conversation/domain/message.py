"""管理消息输入限制、幂等操作名和分页游标。

事务脚本在回合输入超限时抛出业务异常。消息服务解析游标后交给仓储翻页，
查询脚本用本页最旧消息的位置编码下一页游标。公开消息页只携带编码后的字符串。
"""

from dataclasses import dataclass

from shared.errors import InvalidInputError


# 回执表按 operation 区分写入入口；同一次请求用在不同入口上互不影响。
ACCEPT_MESSAGE_OPERATION = "accept_message"


class TurnInputTooLarge(InvalidInputError):
    """同一轮累计的用户输入超过了单轮上限。

    在保存前就拒绝：没有建立回合、没有落消息、没有排任务。前端保留正文，
    让用户拆分或删减后重发。按本轮累计，所以追加几条也一起算。
    """

    code = "turn_input_too_large"


@dataclass(frozen=True)
class MessageCursor:
    """一页消息从哪里接着读。

    排序键是 (窗口序号, 回合序号, 回合内序号)：message_seq 只在回合内唯一，
    turn_seq 只在窗口内唯一，所以三个一起比才有全序。

    Attributes:
        window_seq: 窗口在对话内的序号。
        turn_seq: 回合在窗口内的序号。
        message_seq: 消息在回合内的序号。
    """

    window_seq: int
    turn_seq: int
    message_seq: int

    def encode(self) -> str:
        """编成下发给调用方的字符串。

        Returns:
            `序号:序号:序号` 形式的游标。
        """
        return f"{self.window_seq}:{self.turn_seq}:{self.message_seq}"

    @classmethod
    def parse(cls, value: str) -> "MessageCursor":
        """解析调用方回传的游标。

        Args:
            value: 上一页返回的 next_cursor。

        Returns:
            解析后的游标。

        Raises:
            InvalidInputError: 不是三段十进制数字。
        """
        parts = value.split(":")
        # 只认 ASCII 数字：isdigit() 对全角数字和阿拉伯-印度数字也返回真，int() 会照单全收。
        if len(parts) != 3 or not all(part.isascii() and part.isdigit() for part in parts):
            raise InvalidInputError("游标格式不对，应该原样回传 next_cursor。")
        window_seq, turn_seq, message_seq = (int(part) for part in parts)
        return cls(window_seq, turn_seq, message_seq)
