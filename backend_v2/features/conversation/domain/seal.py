"""定义封存和收消息时的业务限制。

登记封存时，事务脚本检查窗口是否有完整回合、是否仍在生成及是否已有待处理请求。
收消息时也检查待封存状态。请求进度与封存目标由公开契约定义。
"""

from shared.errors import InvalidStateError


class SealInProgress(InvalidStateError):
    """这个窗口已经有一次封存在等摘要。

    要么等它完成，要么先取消；封存期间不收新消息。
    """

    code = "seal_in_progress"


class NothingToSeal(InvalidStateError):
    """窗口里还没有完整的一轮，没有可封的内容。"""

    code = "nothing_to_seal"


class TurnInProgress(InvalidStateError):
    """进行中的一轮还没收尾，不能在中间封存。"""

    code = "turn_in_progress"
