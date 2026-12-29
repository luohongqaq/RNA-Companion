"""保存和读取消息，处理回复重试与取消。

消息路由通过这里提交输入或按游标翻页。对话仓储提交成功后才通知派发器，
保存回执无需等待生成完成。取消与重试由回复任务仓储执行。
"""

from collections.abc import Callable

from shared.jobs import JobCandidate
from shared.signals import KeyedNotifier
from shared.time import BackendTime

from contracts.conversation import AcceptedMessage, CancelReplyResult, MessageCommand, MessagePage, ReplyStatusView
from .conversation_store import ConversationStore
from .domain.message import MessageCursor
from .domain.pagination import PAGE_LIMIT_DEFAULT, PAGE_LIMIT_MAX, clamp_page_limit
from .reply_job_store import ReplyJobStore


class MessageService:
    """处理消息读写和用户对回复任务的操作。

    后台的回复生成不经过这里：它由派发循环驱动，见同目录的 reply_processing.py。

    Args:
        conversation_store: 对话、窗口和消息的仓储。
        reply_job_store: 重试与取消回复所用的任务仓储。
        notify: 任务登记后通知派发器；不接派发器的场景（脚本、测试）可以不给。
        invalidate: 提交后告诉派发器"这个对话的输入变了"，让在跑的生成立刻自查。
        events: 取消这类状态变化要推给等待中的 SSE 连接；不给时只靠轮询。
    """

    DEFAULT_PAGE_SIZE = PAGE_LIMIT_DEFAULT
    MAX_PAGE_SIZE = PAGE_LIMIT_MAX

    def __init__(
        self,
        conversation_store: ConversationStore,
        notify: Callable[[JobCandidate], None] | None = None,
        invalidate: Callable[[str], None] | None = None,
        events: KeyedNotifier | None = None,
        *,
        reply_job_store: ReplyJobStore,
    ) -> None:
        """接入消息请求所需的仓储和提交后通知。"""
        self._conversation_store = conversation_store
        self._reply_job_store = reply_job_store
        self._notify = notify
        self._invalidate = invalidate
        self._events = events

    async def accept_message(
        self, conversation_id: str, command: MessageCommand,
    ) -> AcceptedMessage:
        """保存消息并返回已提交的回执。

        Args:
            conversation_id: 接收消息的对话标识。
            command: 收消息命令，包含幂等请求标识和用户输入。

        Returns:
            保存回执。同一请求重放时返回首次提交的结果，无需等待回复生成。
        """
        payload_hash = command.fingerprint(conversation_id)
        accepted = await self._conversation_store.accept_message(conversation_id, command, payload_hash)
        # 仓储返回时事务已经提交，所以这里叫醒派发器不会喊起一条回滚掉的任务。
        # 先让在跑的旧生成立刻自查，再通知新任务——顺序反了也只是慢一拍。
        if self._invalidate is not None:
            self._invalidate(conversation_id)
        if self._notify is not None:
            self._notify(JobCandidate(job_id=accepted.job_id, serial_key=conversation_id))
        return accepted

    async def get_reply_status(self, conversation_id: str) -> ReplyStatusView:
        """读取当前任务及可执行操作，不重放历史保存回执。"""
        return await self._reply_job_store.read_reply_status(conversation_id, BackendTime.now())

    async def retry_reply(self, conversation_id: str, job_id: str | None = None) -> str | None:
        """重试失败的回复，或重新生成用户取消的回复。

        Args:
            conversation_id: 对话标识。
            job_id: 页面显示的目标任务，省略时操作当前任务。

        Returns:
            被放回的任务标识；没有可重试的任务时返回 None。

        Raises:
            NotFoundError: 对话不存在。
        """
        job_id = await self._reply_job_store.retry_reply(conversation_id, BackendTime.now(), job_id)
        if job_id is not None and self._notify is not None:
            # 提交之后才通知派发器；丢了也只是等下一轮扫描。
            self._notify(JobCandidate(job_id=job_id, serial_key=conversation_id))
        return job_id

    async def cancel_reply(self, conversation_id: str, job_id: str | None = None) -> CancelReplyResult:
        """取消当前回合还没落地的回复。

        没有可取消的任务不算错误：回复可能刚好在点击前后完成，重复点击也很常见。
        这种情况返回 cancelled=False，前端按"已经结束"处理即可。

        Args:
            conversation_id: 对话标识。
            job_id: 页面显示的目标任务，省略时操作当前任务。

        Returns:
            是否取消，以及取消事件的标识。

        Raises:
            NotFoundError: 对话不存在。
        """
        event = await self._reply_job_store.cancel_reply(conversation_id, BackendTime.now(), job_id)
        if event is None:
            return CancelReplyResult(event_id=None)
        # 提交之后才通知：让前端立刻看到"已停止"，让在跑的生成立刻自查。
        if self._events is not None:
            self._events.publish(conversation_id)
        if self._invalidate is not None:
            self._invalidate(conversation_id)
        return CancelReplyResult(event_id=event.event_id)

    async def list_messages(
        self,
        conversation_id: str,
        window_id: str | None,
        cursor: str | None,
        limit: int,
    ) -> MessagePage:
        """读一页消息。

        Args:
            conversation_id: 对话标识。
            window_id: 只读这一段窗口；None 表示整条对话，窗口边界看不出来。
            cursor: 上一页最旧一条的游标；从头开始时不传。
            limit: 本页最多几条。

        Returns:
            本页消息，以及相邻窗口的标识。
        """
        position = None if cursor is None else MessageCursor.parse(cursor)
        return await self._conversation_store.list_messages(
            conversation_id, window_id, position, clamp_page_limit(limit),
        )
