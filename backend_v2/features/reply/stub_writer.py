"""占位生成器：把链路跑通，不调用模型。

运行时在占位模式下把它交给 ReplyService。固定正文通过 ReplyDraft 生成可重放的原文，
后续采用和事件写入仍走正常的对话任务流程。
"""

from contracts.reply import ReplyDraft
from .domain.reply_input import ReplyInput
from .writer import ReplyWriter


class StubReplyWriter(ReplyWriter):
    """固定回复。

    只在开发与演练时接上，用来验证"收消息 → 派发 → 领取 → 采用 → 事件 → SSE"
    整条链路。真实模型接上之后用它替换掉。原文按输出契约写一份 JSON，
    采用那一段读回来的方式和真实模型一样。

    Args:
        content: 每次返回的固定正文。
    """

    def __init__(self, content: str = "（占位回复）") -> None:
        """设置占位生成器返回的固定正文。"""
        self._content = content

    async def write(self, input: ReplyInput) -> ReplyDraft:
        """返回固定草稿。

        Args:
            input: 组装好的输入，占位实现不使用。

        Returns:
            固定正文的草稿，原文是同一份正文的 JSON。
        """
        return ReplyDraft.from_content(self._content)
