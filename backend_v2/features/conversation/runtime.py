"""装配对话服务、回复任务派发器和手动封存轮询。

应用容器通过这里构建共用仓储的对话服务，并接入回复生成、召回与压缩能力。
启动派发器前先收回上次进程遗留的任务。应用退出时先停止轮询，再关闭数据库。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from infrastructure.jobs import JobPool, JobRunner
from infrastructure.polling import PollingWorker
from infrastructure.signals import AsyncioKeyedNotifier
from infrastructure.sqlite import SQLiteDatabase
from shared.jobs import REPLY_LEASE, JobCandidate
from shared.signals import KeyedNotifier
from shared.time import BackendTime
from shared.tokens import TokenCounter

from .context_service import ContextService
from .conversation_service import ConversationService
from .conversation_store import ConversationStore
from .conversation_store_sqlite import SQLiteConversationStore
from .event_service import EventService
from .window_event_service import WindowEventService
from .handoff_service import HandoffService
from .message_service import MessageService
from .recall import RunRecall
from .reply_job_store import ReplyJobStore
from .reply_job_store_sqlite import SQLiteReplyJobStore
from .reply_processing import ReplyJobExecutor, ReplyJobSource

if TYPE_CHECKING:
    from features.context_compaction import ContextCompactionService
    from features.reply import ReplyService


logger = logging.getLogger("rna_companion.handoff")


class ConversationJobRuntime:
    """装配回复派发器和交接服务，管理封存轮询。

    Args:
        conversation_store: 读取对话窗口用量的仓储。
        reply_job_store: 派发和执行回复任务的仓储。
        counter: 统计一轮对话 token 数的计数器；不传时回合不记账。
        events: 采用提交后通知等待中的 SSE 连接。
        invalidation: 输入变化时的作废信号。
        pool: 回复任务用哪个并发池；不传时派发器自建一个。
    """

    def __init__(
        self,
        conversation_store: ConversationStore,
        *,
        reply_job_store: ReplyJobStore,
        counter: TokenCounter | None,
        events: KeyedNotifier,
        invalidation: KeyedNotifier,
        pool: JobPool | None,
    ) -> None:
        """保存对话派发器共用的仓储、计数器和进程内通知。

        Args:
            conversation_store: 提供对话和窗口查询的仓储。
            reply_job_store: 管理回复任务与租约的仓储。
            counter: 计算回复输入用量的分词计数器。
            events: 唤醒对话事件读取方的通知器。
            invalidation: 通知在途回复输入失效的信号源。
            pool: 限制回复任务并发数的执行池。
        """
        self._conversation_store = conversation_store
        self._reply_job_store = reply_job_store
        self._counter = counter
        self._events = events
        self._invalidation = invalidation
        self._pool = pool
        self._runner: JobRunner | None = None

    def notify(self, candidate: JobCandidate) -> None:
        """在派发器运行期间投递已保存的任务。

        Args:
            candidate: 刚登记的任务。
        """
        if self._runner is not None:
            self._runner.notify(candidate)

    def build_seal_polling_worker(
        self, handoff: HandoffService, *, polling_interval: float = 30.0,
    ) -> PollingWorker:
        """装配手动封存轮询器，启动恢复已检查过一次。

        Args:
            handoff: 按摘要结果推进封存的交接服务。
            polling_interval: 两轮之间的秒数。正常走主动通知，每 30 秒补查一次遗漏。

        Returns:
            由应用容器管理启停的轮询器。
        """
        return PollingWorker(
            lambda: self._check_pending_seals(handoff),
            polling_interval=polling_interval, name="conversation.seal_polling", run_immediately=False,
        )

    async def _check_pending_seals(self, handoff: HandoffService) -> None:
        """执行一轮补查，单条异常留到下轮，继续处理其他请求。"""
        for request in await self._conversation_store.list_pending_seals():
            try:
                await handoff.check_pending_seal(request)
            except Exception:
                logger.exception("handoff.check_failed request_id=%s", request.request_id)

    def build_executor(
        self, reply: "ReplyService", timeout_seconds: float, *,
        run_recall: RunRecall | None = None,
        on_turn_adopted: Callable[[str], Awaitable[None]] | None = None,
        on_reply_adopted: Callable[[str], None] | None = None,
    ) -> ReplyJobExecutor:
        """为一次配置快照绑定召回和回复，不重复收回运行中的任务。"""
        return ReplyJobExecutor(
            self._reply_job_store, reply, counter=self._counter, run_recall=run_recall,
            events=self._events, invalidation=self._invalidation,
            timeout_seconds=timeout_seconds + REPLY_LEASE.heartbeat,
            on_turn_adopted=on_turn_adopted, on_reply_adopted=on_reply_adopted,
        )

    @asynccontextmanager
    async def build_dispatcher(
        self, reply: "ReplyService", timeout_seconds: float, polling_interval: float,
        *,
        run_recall: RunRecall | None = None,
        on_turn_adopted: Callable[[str], Awaitable[None]] | None = None,
        on_reply_adopted: Callable[[str], None] | None = None,
    ) -> AsyncIterator[JobRunner]:
        """收回遗留任务并启动派发器，退出时停止执行。

        Args:
            reply: 回复服务。
            timeout_seconds: 一次生成的预算。
            polling_interval: 兜底轮询间隔，秒。
            run_recall: 回复组装前触发在线记忆召回的回调；不给时跳过召回。
            on_turn_adopted: 完整轮采用后推进交接的方法；不接时不做自动交接。

        Yields:
            正在运行的派发器。
        """
        # 启动时持有数据目录独占锁，上个进程的运行中任务可以全部收回。
        await self._reply_job_store.reclaim_running_reply_jobs(BackendTime.now())
        active = JobRunner(
            ReplyJobSource(self._reply_job_store),
            self.build_executor(
                reply, timeout_seconds,
                run_recall=run_recall,
                on_turn_adopted=on_turn_adopted,
                on_reply_adopted=on_reply_adopted,
            ),
            pool=self._pool,
            polling_interval=polling_interval,
        )
        try:
            await active.start()
            self._runner = active
            yield active
        finally:
            self._runner = None
            await active.stop()

    def build_handoff_service(
        self, compaction: "ContextCompactionService", *, notify_sealed: Callable[[], None] | None = None,
    ) -> HandoffService:
        """用压缩服务建出交接服务。

        压缩服务要在对话服务之后装配（它要读对话和角色），所以这个服务也只能
        在这里建；没建之前不做自动交接。

        Args:
            compaction: 负责登记摘要、回答摘要状态的压缩服务。
            notify_sealed: 封存提交后唤醒事件消费者的回调。

        Returns:
            用同一个对话仓储的交接服务。
        """
        return HandoffService(self._conversation_store, compaction, notify_sealed=notify_sealed)


class ConversationServices:
    """装配共用同一对话仓储的服务。"""

    def __init__(
        self,
        conversation_store: ConversationStore,
        *,
        reply_job_store: ReplyJobStore,
        notify: Callable[[JobCandidate], None] | None,
        invalidate: Callable[[str], None] | None,
        events: KeyedNotifier | None,
    ) -> None:
        """让对话写入和事件读取共用仓储与同一个事件通知器。

        Args:
            conversation_store: 提供对话和窗口查询的仓储。
            reply_job_store: 管理回复任务与租约的仓储。
            notify: 将候选任务放入派发队列的回调。
            invalidate: 通知执行器旧回复输入已失效的回调。
            events: 唤醒对话事件读取方的通知器。

        """
        self.conversations = ConversationService(conversation_store)
        self.messages = MessageService(
            conversation_store, notify=notify, invalidate=invalidate,
            events=events, reply_job_store=reply_job_store,
        )
        self.events = EventService(conversation_store, events)
        self.context = ContextService(conversation_store)
        self.window_events = WindowEventService(conversation_store)


def build_conversation_services(
    database: SQLiteDatabase,
    notify: Callable[[JobCandidate], None] | None = None,
    *,
    invalidate: Callable[[str], None] | None = None,
    events: KeyedNotifier | None = None,
    counter: TokenCounter | None = None,
    turn_input_limit: int | None = None,
) -> ConversationServices:
    """用已打开的业务库创建对话服务。

    不启动后台任务，调用方可以自行提供通知方法。

    Args:
        database: 应用启动时打开的 SQLite。
        notify: 任务登记后通知派发器。
        invalidate: 输入变化时发作废信号，让在跑的旧生成立刻自查。
        events: 采用提交后通知等待中的 SSE 连接；不给时只靠轮询。
        counter: 统计本轮用户输入的计数器；不传时不检查单轮上限。
        turn_input_limit: 一轮累计的用户输入上限。

    Returns:
        共享仓储的对话、消息、事件和上下文服务。
    """

    return ConversationServices(
        SQLiteConversationStore(
            database,
            counter=counter,
            turn_input_limit=turn_input_limit,
        ),
        notify=notify,
        invalidate=invalidate,
        events=events,
        reply_job_store=SQLiteReplyJobStore(database),
    )


def build_conversation_runtime(
    database: SQLiteDatabase,
    *,
    counter: TokenCounter | None = None,
    pool: JobPool | None = None,
    turn_input_limit: int | None = None,
    previous: ConversationJobRuntime | None = None,
) -> tuple[ConversationServices, ConversationJobRuntime]:
    """返回对话服务和任务运行时，共用存储与进程内通知。

    Args:
        database: 已打开的业务库。
        counter: 统计一轮对话 token 数的计数器；不传时回合不记账。
        pool: 回复任务用哪个并发池；不传时派发器自建一个。
        previous: 热更新前的运行时，复用仍有 SSE 订阅者的通知器。
        turn_input_limit: 一轮累计的用户输入上限；None 表示不检查。

    Returns:
        对话服务，以及等生成服务就位后再启动的任务运行时。
    """
    # 对话和回复任务仓储共用业务库，各自开启本组操作的事务。
    conversation_store = SQLiteConversationStore(
        database,
        counter=counter,
        turn_input_limit=turn_input_limit,
    )
    reply_job_store = SQLiteReplyJobStore(database)
    if previous is not None:
        events = previous._events
        invalidation = previous._invalidation
    else:
        events = AsyncioKeyedNotifier()
        # 作废信号仅加速本进程的唤醒，执行者仍需回库确认租约和输入版本。
        invalidation = AsyncioKeyedNotifier()
    runtime = ConversationJobRuntime(
        conversation_store,
        reply_job_store=reply_job_store,
        counter=counter,
        events=events,
        invalidation=invalidation,
        pool=pool,
    )
    services = ConversationServices(
        conversation_store,
        notify=runtime.notify,
        invalidate=invalidation.publish,
        events=events,
        reply_job_store=reply_job_store,
    )
    return services, runtime
