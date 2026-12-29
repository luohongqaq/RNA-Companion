"""消费封存事件，按窗口登记、查询和重试记忆生产任务。

对话模块提供交付能力。每窗每链独立提交，确认失败时重读登记记录，
只补缺少的链。生成任务失败由任务执行器处理，不重新消费封存事件。
"""

import logging
from datetime import datetime
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager

from contracts.conversation import SealedWindowFacts, WindowSealedEvent
from contracts.memory import WindowMemoryState
from shared.errors import InvalidStateError
from shared.jobs import JobCandidate

from .domain.job import MemoryTaskKind
from .domain.registration import MemoryChain, RegistrationResult, RegistrationStatus
from .memory_store import MemoryStore
from .window_task_builder import WindowTaskBuilder


logger = logging.getLogger("rna_companion.memory")

ListPendingEvents = Callable[[int], Awaitable[tuple[WindowSealedEvent, ...]]]
ListSealedWindows = Callable[[tuple[datetime, str] | None, int], Awaitable[tuple[SealedWindowFacts, ...]]]
EnsureEvent = Callable[[str], Awaitable[None]]
DeferEvent = Callable[[str, str], Awaitable[None]]


class MemoryProductionService:
    """登记生产任务、汇总窗口进度并重试失败任务。

    生产服务只负责把任务交给派发器。模型调用和阶段提交由执行器管理，
    已发布的日记与主题由 MemoryQueryService 提供查询。
    """

    def __init__(
        self, store: MemoryStore, list_pending_events: ListPendingEvents,
        ensure_event: EnsureEvent, defer_event: DeferEvent, *, batch_size: int = 32,
    ) -> None:
        """接入记忆仓储与对话模块提供的事件读取、确认和退避能力。

        Args:
            store: 记忆任务与登记记录的仓储。
            list_pending_events: 按批读取到期封存事件的查询方法。
            ensure_event: 所有启用链登记完成后确认交付的方法。
            defer_event: 按错误类型推迟失败事件的方法。
            batch_size: 每批最多读取的封存事件数。
        """
        self._store = store
        self._list_pending_events = list_pending_events
        self._ensure_event = ensure_event
        self._defer_event = defer_event
        self._batch_size = batch_size
        self._notify: Callable[[JobCandidate], bool] | None = None
        self._enabled_kinds: frozenset[MemoryTaskKind] = frozenset()

    @contextmanager
    def bind_dispatcher(
        self, kinds: frozenset[MemoryTaskKind], notify: Callable[[JobCandidate], bool],
    ) -> Iterator[None]:
        """只在派发器运行期间转交通知，防止停机后继续向旧队列投递。

        Args:
            kinds: 已启用的记忆任务类型集合。
            notify: 非阻塞投递候选的回调，队列已满或停止接收时返回 False。

        Yields:
            None。进入上下文时绑定通知回调，退出时解除绑定。

        Raises:
            InvalidStateError: 已有派发器正在接收通知。
        """
        if self._notify is not None:
            raise InvalidStateError("记忆派发器已绑定")
        self._notify = notify
        self._enabled_kinds = kinds
        try:
            yield
        finally:
            self._notify = None
            self._enabled_kinds = frozenset()

    async def backfill_window_chain(
        self, list_windows: ListSealedWindows, builder: WindowTaskBuilder,
    ) -> None:
        """启动时按封存顺序补登历史窗口的目标生产链，不消费或确认封存通知。

        仅对已登记日记但尚未登记目标链的完整窗口补登，重复启动时已登记窗口自动跳过。

        Args:
            list_windows: 对话模块按封存顺序提供的窗口分页查询。
            builder: 需要补登的目标链任务构造器（如用户画像链或事件链）。
        """
        cursor = None
        while windows := await list_windows(cursor, self._batch_size):
            window_ids = tuple(window.window_id for window in windows)
            registered = await self._store.read_registered_windows(builder.chain, window_ids)
            daily = await self._store.read_registered_windows(MemoryChain.DAILY, window_ids)
            missing = daily - registered
            for window in windows:
                if window.window_id in missing and window.is_intact():
                    await self.register_window(window, builder)
            cursor = windows[-1].sealed_at, windows[-1].window_id
            if len(windows) < self._batch_size:
                break

    async def register_pending_windows(
        self, builders: tuple[WindowTaskBuilder, ...],
    ) -> RegistrationResult:
        """登记一批到期事件，失败只推迟该事件，确认前核实所有链的登记。

        Args:
            builders: 本批封存事件需要完成登记的任务构造器。

        Returns:
            本批登记统计及是否需要立即续扫。

        Raises:
            ValueError: 未提供任何登记链。
        """
        if not builders:
            raise ValueError("至少需要一条封存登记链")
        events = await self._list_pending_events(self._batch_size)
        # 读满一批时，其他角色可能还有待交付事件。
        has_more = 0 < len(events) == self._batch_size
        registered = acknowledged = failed = 0
        for event in events:
            try:
                # 同一窗口新建多条链也只计一次，确认失败后重投不会重复登记。
                if await self._register_window_chains(event.facts, builders):
                    registered += 1
                await self._ensure_event(event.event_id)
                acknowledged += 1
                # 只有确认成功才会放行同角色的后续窗口。
                has_more = has_more or event.has_due_successor
            except Exception as exc:
                failed += 1
                code = type(exc).__name__
                logger.warning("memory.delivery_failed event_id=%s error=%s", event.event_id, code)
                # 只推迟当前事件，让这一批里的其他窗口继续登记。
                await self._defer_event(event.event_id, code)
        return RegistrationResult(registered, acknowledged, failed, has_more=has_more)

    async def _register_window_chains(
        self, facts: SealedWindowFacts, builders: tuple[WindowTaskBuilder, ...],
    ) -> bool:
        """逐链登记一个封存窗口，全部登记成功后才允许调用方确认事件。

        Args:
            facts: 本次封存的窗口事实。
            builders: 该窗口需要登记的全部任务链。

        Returns:
            本次是否至少新建了一条链，重投时已登记的链直接跳过。

        Raises:
            InvalidStateError: 窗口不完整、登记目标繁忙或登记结果未知。
        """
        if not facts.is_intact():
            raise InvalidStateError("封存窗口缺少完整轮")
        created = False
        for builder in builders:
            status = await self.register_window(facts, builder)
            match status:
                case RegistrationStatus.CREATED:
                    created = True
                case RegistrationStatus.EXISTS:
                    continue
                case RegistrationStatus.BUSY:
                    raise InvalidStateError("登记目标仍被占用")
                case _:
                    raise InvalidStateError("未知的窗口登记结果")
        return created

    async def register_window(
        self, facts: SealedWindowFacts, builder: WindowTaskBuilder,
    ) -> RegistrationStatus:
        """由同一个构造器生成登记记录和任务，供事件消费与单窗补登共用。

        Args:
            facts: 已封存窗口的归属、完整轮统计和日期信息。
            builder: 决定登记链和任务构造规则的构造器。

        Returns:
            新建、已登记或目标繁忙三种登记结果之一。
        """
        registration = builder.registration_for(facts)
        tasks = builder.build_tasks(facts)
        status = await self._store.register_window_tasks(registration, tasks)
        if status is RegistrationStatus.CREATED and self._notify is not None:
            # 仓储返回时事务已提交。没有派发器或队列已满时由扫描补领。
            for task in tasks:
                if task.kind in self._enabled_kinds:
                    self._notify(JobCandidate(job_id=task.job_id, serial_key=task.serial_key))
        return status

    async def read_window_status(self, window_id: str) -> WindowMemoryState:
        """汇总已封存窗口在当前派发器启用的各条链上的生产状态。"""
        return await self._store.read_window_status(window_id, self._enabled_kinds)

    async def retry_failed_window(self, window_id: str) -> int:
        """重开窗口仍未完成的失败任务，提交后通知派发器。

        Args:
            window_id: 已校验归属的封存窗口。

        Returns:
            实际重开的任务数。重复请求或已被补写时返回零。
        """
        reopened = await self._store.retry_failed_window(window_id, self._enabled_kinds)
        # 通知只加快领取。队列满或停机时，已提交的 READY 任务仍能由轮询发现。
        if self._notify:
            for candidate in reopened:
                self._notify(candidate)
        return len(reopened)

    async def is_window_topic_complete(self, window_id: str) -> bool:
        """查询窗口的各日事件与主题增量是否均已处理。

        Args:
            window_id: 封存窗口标识。

        Returns:
            完成时返回 True，尚未登记也视为未完成。
        """
        return await self._store.is_window_topic_complete(window_id)

    async def register_pending_topics(self) -> int:
        """扫描存在待结算事件增量的角色并按角色登记 Topic 任务。

        空闲时只做带索引的角色存在性查询，不创建空任务。登记成功后若派发器已启用
        Topic 任务，立即投递候选加速领取；单角色异常隔离，不阻塞其他角色。

        Returns:
            本轮新登记的 Topic 任务数量。
        """
        characters = await self._store.list_characters_with_pending_event_deltas()
        registered = 0
        for character_id in characters:
            try:
                job_id = await self._store.register_topic_job(character_id)
            except Exception as exc:
                logger.warning(
                    "memory.topic_registration_failed character_id=%s error=%s",
                    character_id, type(exc).__name__,
                )
                continue
            if job_id is None:
                continue
            registered += 1
            if self._notify is not None and MemoryTaskKind.CONSOLIDATE_TOPIC in self._enabled_kinds:
                self._notify(JobCandidate(job_id=job_id, serial_key=character_id))
        return registered
