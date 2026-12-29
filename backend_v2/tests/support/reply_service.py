"""测试用的回复服务装配：把生成器包成默认实现，再建执行器。

生产代码里执行器只收 `ReplyService` 接口；测试里换生成器就是换一件内部零件。
"""

from features.conversation import ReplyJobExecutor
from features.reply import ReplyService

from .reply_inputs import build_input_processor


def build_executor(store, producer, input_processor=None, **kwargs):
    """把生成器包进回复服务的默认实现，再建一个执行器。

    Args:
        store: 对话的持久化入口。
        producer: 生成器。
        input_processor: 组装器；不给时用默认的一份。
        **kwargs: 其余执行器参数。

    Returns:
        执行器。
    """

    return ReplyJobExecutor(
        store, ReplyService(input_processor or build_input_processor(), producer), **kwargs,
    )


async def adopt_draft(store, claimed, draft, now, turn_tokens: int = 0):
    """按存储端口的签名采用一条草稿。

    端口只收通用值，不收 reply 的类型；测试里用这个把草稿拆开。

    Args:
        store: 对话的持久化入口。
        claimed: 领取时拿到的任务。
        draft: 回复草稿。
        now: 采用时间。
        turn_tokens: 这一轮写进对话的 token 数。

    Returns:
        采用结果。
    """

    return await store.adopt_reply(
        claimed, draft.content, draft.pose_name, draft.expression_name, now, turn_tokens,
    )
