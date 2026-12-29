"""装配记忆运行时的模型客户端、登记协程与任务派发器。

一个登记协程消费所有到期的封存事件，提交后信号负责及时唤醒，超时轮询补偿漏信号。
所有启用的任务共用一个派发器，应用容器统一管理资源的启停。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from qdrant_client import AsyncQdrantClient
    from .vector.qwen_encoder import QwenDenseEncoder
    from .retrieval.qwen_reranker import QwenReranker

from pydantic import SecretStr

from contracts.memory import IndexRebuildResult
from infrastructure.jobs import JobPool, JobRunner
from infrastructure.llm import LlmClientFactory, LlmConnection
from infrastructure.polling import PollingWorker
from infrastructure.sqlite import SQLiteDatabase

from .config import MemoryConfig
from .domain.job import MemoryTaskKind, memory_task_state_machine
from .llm_writer import LlmMemoryWriter
from .memory_index_rebuild_service import MemoryIndexRebuildService
from .memory_semantic_search_service import MemorySemanticSearchService
from .production.base import MemoryGenerator
from .production.input_processor import ReadPredecessorContext, ReadProfile, ReadSealedSource
from .production.daily.generator import DailyGenerator
from .production.daily.input_processor import DailyInputProcessor
from .production.daily.output_parser import DailyOutputParser
from .production.event.generator import EventGenerator
from .production.event.input_processor import EventInputProcessor
from .production.event.output_parser import EventOutputParser
from .production.topic.generator import TopicGenerator
from .production.topic.input_processor import TopicInputProcessor
from .production.topic.output_parser import TopicOutputParser
from .production.user_profile.generator import UserProfileGenerator
from .production.user_profile.input_processor import UserProfileInputProcessor
from .production.user_profile.output_parser import UserProfileOutputParser
from .retrieval.related_retrieval import RelatedMemoryRetrieval
from .vector.index_store import MemoryIndexStore
from .writer import MemoryWriter
from .memory_processing import MemoryJobExecutor, MemoryJobSource
from .memory_store import MemoryStore
from .memory_store_sqlite import SQLiteMemoryStore
from .memory_production_service import (
    DeferEvent, EnsureEvent, ListPendingEvents, ListSealedWindows, MemoryProductionService,
)
from .window_task_builder import DailyTaskBuilder, EventTaskBuilder, UserProfileTaskBuilder, WindowTaskBuilder


class MemoryRuntime:
    """记忆的运行时：所有链共用一个登记协程和一个派发器。

    Args:
        store: 记忆任务与登记记录的仓储。
        service: 登记入口。
        config: 并发额度、批量上限与登记节奏。
        input_processor: 各生成器共用的输入处理器。
    """

    @staticmethod
    def _get_encoder(config: MemoryConfig) -> QwenDenseEncoder:
        """按正式索引的模型和维度创建千问编码器。"""
        from .vector.qwen_encoder import QwenDenseEncoder

        return QwenDenseEncoder(
            base_url=config.embedding_url, api_key=config.embedding_api_key.get_secret_value(),
            model=config.embedding_model, dimension=config.embedding_dimension,
            batch_size=config.embedding_batch_size, timeout_seconds=config.embedding_timeout_seconds,
        )

    @staticmethod
    def _get_reranker(config: MemoryConfig) -> QwenReranker:
        """用同一网关与密钥装配重排客户端。"""
        from .retrieval.qwen_reranker import QwenReranker

        return QwenReranker(
            base_url=config.embedding_url, api_key=config.embedding_api_key.get_secret_value(),
            model=config.rerank_model, timeout_seconds=config.embedding_timeout_seconds,
        )

    @staticmethod
    async def check_vector_connection(config: MemoryConfig, *, rerank: bool) -> None:
        """仅发送固定样例，不访问数据库，不创建索引或登记任务。"""
        from .domain.retrieval import RerankCandidate

        if rerank:
            # 单条候选会被本地短路，必须用两条才能验证真实接口。
            candidates = [
                RerankCandidate("a", "今天下雨，出门带伞。", 0.0),
                RerankCandidate("b", "桌上有一本书。", 0.0),
            ]
            client = MemoryRuntime._get_reranker(config)
            try:
                if not await client.rerank("下雨带什么？", candidates, top_n=1):
                    raise ValueError("重排结果为空")
            finally:
                await client.aclose()
        else:
            encoder = MemoryRuntime._get_encoder(config)
            try:
                await encoder.encode_documents(["今天下雨，出门带伞。"])
            finally:
                await encoder.aclose()

    def __init__(
        self, store: MemoryStore, service: MemoryProductionService, config: MemoryConfig,
        input_processor: DailyInputProcessor, generation_writer: MemoryWriter,
        review_writer: MemoryWriter | None = None,
        event_input_processor: EventInputProcessor | None = None,
        index_store: MemoryIndexStore | None = None,
        topic_input_processor: TopicInputProcessor | None = None,
        semantic_search: MemorySemanticSearchService | None = None,
        user_profile_input_processor: UserProfileInputProcessor | None = None,
        daily_writer: MemoryWriter | None = None,
    ) -> None:
        """保存仓储与服务，并按配置建出记忆自己的并发池。

        Args:
            store: 记忆任务与登记记录的仓储。
            service: 负责登记任务和确认封存事件的记忆服务。
            config: 记忆并发额度和封存登记轮询配置。
            input_processor: 各生成器共用的输入处理器。
            generation_writer: 通用记忆生成阶段使用的模型调用端口（事件、主题与画像共用）。
            review_writer: 独立的审核模型，缺少密钥时仅允许登记。
            event_input_processor: 事件提取与合稿请求的组装器。
            index_store: 事件和主题共用的向量仓储，未配置时仅运行日记与用户画像。
            topic_input_processor: 使用同一向量仓储召回历史材料的主题处理器。
            semantic_search: 供在线选材使用的快照检索服务，未启用向量库时为空。
            user_profile_input_processor: 用户画像提取与审核请求的组装器，不依赖向量库。
            daily_writer: 日记生成专用模型端口，省略时沿用通用生成端口。
        """
        self._store = store
        self.input_processor = input_processor
        self.event_input_processor = event_input_processor
        self.user_profile_input_processor = user_profile_input_processor
        self._index_store = index_store
        self.topic_input_processor = topic_input_processor
        self.semantic_search = semantic_search
        self.append_usage = store.append_memory_usage
        self.generator_factory = MemoryGeneratorFactory(
            self, config.event_generation_count, generation_writer, daily_writer or generation_writer, review_writer,
        )
        self._production_service = service
        # 记忆的池子不占回复的前台槽，也不占摘要的后台槽。
        self._pool = JobPool("memory", config.pool_size)

        self._builders = self._select_builders(user_profile_input_processor, index_store)
        self._registration_polling_worker = PollingWorker(
            self._register_pending_windows,
            polling_interval=config.registration_polling_interval,
            name="memory.registration_polling",
        )
        self._topic_registration_polling_worker = PollingWorker(
            self._production_service.register_pending_topics,
            polling_interval=config.topic_polling_interval,
            name="memory.topic_registration_polling",
        )

    @staticmethod
    def _select_builders(
        user_profile_input_processor: UserProfileInputProcessor | None,
        index_store: MemoryIndexStore | None,
    ) -> tuple[WindowTaskBuilder, ...]:
        """按已装配的取材与索引能力组合封存窗口需要登记的记忆链。"""
        builders: list[WindowTaskBuilder] = [DailyTaskBuilder()]
        if user_profile_input_processor is not None:
            builders.append(UserProfileTaskBuilder())
        if index_store is not None:
            builders.append(EventTaskBuilder())
        return tuple(builders)

    async def drain_jobs(self) -> None:
        """切换配置前停止领取并等待记忆任务完成。"""
        self._pool.pause()
        await self._pool.wait_idle()

    @property
    def topic_enabled(self) -> bool:
        """返回事件和主题生产所需的向量仓储是否已装配。"""
        return self._index_store is not None

    async def rebuild_indexes(self, *, character_id: str | None = None) -> IndexRebuildResult:
        """以 SQLite 正式记忆为真源重建全量或单角色向量索引。

        Args:
            character_id: 指定角色标识时仅重建该角色，省略时全量重建两个集合。

        Returns:
            重建后的事件卡数、主题数及写入分区点数。

        Raises:
            ValueError: 当前运行时未启用向量索引仓储。
        """
        if self._index_store is None:
            raise ValueError("向量索引未启用，无法执行重建")
        return await MemoryIndexRebuildService(self._store, self._index_store).rebuild(
            character_id=character_id,
        )

    async def _register_pending_windows(self) -> None:
        """读满一批或确认后放行了后续窗口时，立即续扫。"""
        result = await self._production_service.register_pending_windows(self._builders)
        if result.has_more:
            self._registration_polling_worker.wake()

    def notify_window_sealed(self) -> None:
        """封存事务提交后通知登记协程。"""
        self._registration_polling_worker.wake()

    def topic_registration_polling_worker(self) -> PollingWorker:
        """取得 Topic 批次的任务登记轮询器。

        Returns:
            启动时补扫、提交后即时唤醒并按配置间隔兜底的轮询器。
        """
        return self._topic_registration_polling_worker

    def registration_polling_worker(self) -> PollingWorker:
        """取得封存窗口的任务登记轮询器。

        Returns:
            所有窗口共用的轮询器，由应用容器管理启停。
        """
        return self._registration_polling_worker

    def build_generator_factory(
        self, config: MemoryConfig, base_url: str, api_key: SecretStr,
        client_factory: LlmClientFactory, resources: AsyncExitStack,
    ) -> MemoryGeneratorFactory:
        """准备新一版生成器工厂，发布之前保持当前任务使用的工厂不变。"""
        generation_writer, daily_writer, review_writer = _build_writers(
            config, base_url, api_key, client_factory, resources,
        )
        return MemoryGeneratorFactory(
            self, config.event_generation_count, generation_writer, daily_writer, review_writer,
        )

    def build_executor(self, generator_factory: MemoryGeneratorFactory) -> MemoryJobExecutor:
        """为后续领取的任务固定整套生产和审核生成器。"""
        generators = generator_factory.build_all()
        return MemoryJobExecutor(
            self._store, generators, wake_topic_polling=self._topic_registration_polling_worker.wake,
        )

    @asynccontextmanager
    async def build_dispatcher(
        self, generators: Mapping[MemoryTaskKind, MemoryGenerator] | None = None, *, polling_interval: float,
    ) -> AsyncIterator[JobRunner]:
        """统一派发已配置生成器的任务，退出时停止领取并取消在途任务。

        Args:
            generators: 显式指定的任务与生成器。省略时按向量仓储配置启用生产链。
            polling_interval: 兜底轮询间隔，秒。

        Yields:
            正在运行的派发器。

        Raises:
            ValueError: 缺少审核客户端、未启用任务或生成器缺少必需的阶段处理方法。
        """

        # 运行时负责选择可执行的生产链，应用容器无须引用内部任务类型。
        if generators is None:
            generators = self.generator_factory.build_all()
        if not generators:
            raise ValueError("至少需要启用一种记忆任务")
        for kind, generator in generators.items():
            # 在领取之前检查完整链路，避免任务执行到一半才发现缺少处理方法。
            handlers = generator.stages_for(kind)
            missing = [
                stage for stage in memory_task_state_machine.stages_for(kind)
                if not callable(handlers.get(stage))
            ]
            if missing:
                raise ValueError(f"任务 {kind.value} 缺少阶段处理方法 {', '.join(missing)}")
        # 扫描、主动通知和领取共用这一组已启用的任务类型。
        kinds = frozenset(generators)
        runner = JobRunner(
            MemoryJobSource(self._store, kinds),
            MemoryJobExecutor(self._store, generators, wake_topic_polling=self._topic_registration_polling_worker.wake),
            pool=self._pool,
            polling_interval=polling_interval,
        )
        try:
            # 先接上登记后的通知，再启动派发器。退出时先解绑，随后等待在途任务。
            with self._production_service.bind_dispatcher(kinds, runner.notify):
                await runner.start()
                yield runner
        finally:
            await runner.stop()


class MemoryGeneratorFactory:
    """将一版模型绑定与长期复用的取材、索引能力组合为记忆生成器。"""

    def __init__(
        self, runtime: MemoryRuntime, event_generation_count: int, generation_writer: MemoryWriter,
        daily_writer: MemoryWriter, review_writer: MemoryWriter | None,
    ) -> None:
        """只保留生成需要的组件，派发和轮询的生命周期由运行时管理。"""
        self.input_processor = runtime.input_processor
        self.user_profile_input_processor = runtime.user_profile_input_processor
        self.event_input_processor = runtime.event_input_processor
        self.topic_input_processor = runtime.topic_input_processor
        self._index_store = runtime._index_store
        self.append_usage = runtime.append_usage
        self.event_generation_count = event_generation_count
        self.generation_writer = generation_writer
        self.daily_writer = daily_writer
        self.review_writer = review_writer

    def build_all(self) -> dict[MemoryTaskKind, MemoryGenerator]:
        """按已启用的处理器选择生产链，画像不依赖向量库。"""
        generators = {MemoryTaskKind.CREATE_DAILY: self.build_daily_generator()}
        if self.user_profile_input_processor is not None:
            generators[MemoryTaskKind.EXTRACT_PROFILE] = self.build_user_profile_generator()
        if self._index_store is not None:
            generators[MemoryTaskKind.EXTRACT_EVENTS] = self.build_event_generator(index_store=self._index_store)
            generators[MemoryTaskKind.CONSOLIDATE_TOPIC] = self.build_topic_generator()
        return generators

    def build_daily_generator(self) -> DailyGenerator:
        """把独立的生成与审核客户端接入日记任务。"""
        if self.review_writer is None:
            raise ValueError("日记审核需要配置 RNA_REVIEW_API_KEY")
        return DailyGenerator(
            self.input_processor, DailyOutputParser(), self.review_writer,
            writer=self.daily_writer, append_usage=self.append_usage,
        )

    def build_user_profile_generator(self) -> UserProfileGenerator:
        """装配用户画像的多路提取、分页审核与发布阶段。"""
        if self.review_writer is None or self.user_profile_input_processor is None:
            raise ValueError("用户画像生成需要取材组件和独立审核客户端")
        return UserProfileGenerator(
            self.user_profile_input_processor, UserProfileOutputParser(),
            writer=self.generation_writer, review_writer=self.review_writer, append_usage=self.append_usage,
            generation_count=self.event_generation_count,
        )

    def build_event_generator(self, *, index_store: MemoryIndexStore) -> EventGenerator:
        """在索引仓储就绪后装配事件生成器。"""
        if self.review_writer is None or self.event_input_processor is None:
            raise ValueError("事件生成需要取材组件和独立审核客户端")
        return EventGenerator(
            self.event_input_processor, EventOutputParser(), index_store,
            writer=self.generation_writer, review_writer=self.review_writer, append_usage=self.append_usage,
            generation_count=self.event_generation_count,
        )

    def build_topic_generator(self) -> TopicGenerator:
        """装配主题整合、审核、分段与版本发布阶段。"""
        if not self.topic_input_processor or not self.review_writer or not self._index_store:
            raise ValueError("主题生成需要取材组件、审核客户端和索引仓储")
        return TopicGenerator(
            self.topic_input_processor, TopicOutputParser(), self._index_store,
            writer=self.generation_writer, review_writer=self.review_writer, append_usage=self.append_usage,
        )


@asynccontextmanager
async def build_memory_runtime(
    *, database: SQLiteDatabase, config: MemoryConfig,
    base_url: str, api_key: SecretStr,
    list_pending_events: ListPendingEvents, ensure_event: EnsureEvent, defer_event: DeferEvent,
    read_window: ReadSealedSource, read_profile: ReadProfile, read_predecessor: ReadPredecessorContext,
    qdrant: AsyncQdrantClient | None = None, list_windows: ListSealedWindows | None = None,
    client_factory: LlmClientFactory | None = None, model_resources: AsyncExitStack | None = None,
) -> AsyncIterator[tuple[MemoryProductionService, MemoryRuntime]]:
    """装配记忆服务与运行时，启动时先收回上个进程遗留的任务。

    收回在数据目录独占锁下进行：上一进程的执行者已经不在，留在运行态的任务
    只会挡住后续领取。

    Args:
        database: 已打开的业务库。
        base_url: 与回复共用的模型网关地址。
        api_key: 模型网关密钥。
        list_pending_events: 读取到期封存事件。
        ensure_event: 完成登记后确认。
        defer_event: 推迟未完成的交付。
        read_window: 读取指定角色的完整封存原文。
        read_profile: 读取角色资料。
        read_predecessor: 按快照读取前驱摘要。
        qdrant: 容器管理的本地向量库，配置嵌入密钥后启用事件和主题。
        list_windows: 仅启动时使用的历史封存窗口查询。
        config: 并发额度、批量上限与登记节奏。

    Yields:
        登记入口，以及统一管理登记和派发的运行时。
    """

    store = SQLiteMemoryStore(database)
    production_service = MemoryProductionService(
        store, list_pending_events, ensure_event, defer_event,
        batch_size=config.registration_batch_size,
    )
    # 启动派发前收回上个进程中断的任务，保留已提交的阶段进度。
    await store.reset_interrupted_memory_jobs()
    input_processor = DailyInputProcessor(store, read_predecessor, read_window, read_profile)
    local_resources = AsyncExitStack()
    encoder = reranker = None
    try:
        index_store = topic_processor = semantic_search = None
        if qdrant is not None and config.embedding_api_key and config.embedding_api_key.get_secret_value().strip():
            # 延迟导入向量客户端，未启用事件生产时不加载相关技术依赖。
            from .vector.qdrant_index_store import QdrantMemoryIndexStore
            from .vector.qdrant_snapshot_search import QdrantSnapshotSearch

            encoder = MemoryRuntime._get_encoder(config)
            if config.rerank_model.strip():
                reranker = MemoryRuntime._get_reranker(config)
            index_store = QdrantMemoryIndexStore(qdrant, encoder)
            # 在线查询按角色快照过滤并统一计费上限，生产查询沿用自己的候选配置。
            semantic_search = MemorySemanticSearchService(
                store, QdrantSnapshotSearch(qdrant, encoder), reranker,
                rerank_limit=config.online_rerank_limit,
            )
            topic_processor = TopicInputProcessor(
                store, read_profile, retrieval=RelatedMemoryRetrieval(store, index_store, reranker=reranker),
            )
            if list_windows is not None:
                await production_service.backfill_window_chain(list_windows, EventTaskBuilder())
        # 用户画像不依赖向量库，在派发器启动前按封存顺序幂等补登历史窗口。
        if list_windows is not None:
            await production_service.backfill_window_chain(list_windows, UserProfileTaskBuilder())
        generation_writer, daily_writer, review_writer = _build_writers(
            config, base_url, api_key, client_factory or LlmClientFactory({}), model_resources or local_resources,
        )
        yield production_service, MemoryRuntime(
            store, production_service, config, input_processor, generation_writer, review_writer,
            EventInputProcessor(store, read_predecessor, read_window, read_profile),
            index_store, topic_processor, semantic_search=semantic_search,
            user_profile_input_processor=UserProfileInputProcessor(store, read_predecessor, read_window, read_profile),
            daily_writer=daily_writer,
        )
    finally:
        if reranker is not None:
            await reranker.aclose()
        if encoder is not None:
            await encoder.aclose()
        await local_resources.aclose()


def _build_writers(
    config: MemoryConfig, base_url: str, api_key: SecretStr,
    client_factory: LlmClientFactory, resources: AsyncExitStack,
) -> tuple[MemoryWriter, MemoryWriter, MemoryWriter | None]:
    """绑定一版生产与审核连接，独立日记的缺省地址和密钥沿用回复网关。"""
    clients = client_factory.bind({})
    resources.push_async_callback(clients.close)
    generation_connection = LlmConnection(config.generation_base_url or base_url, config.generation_api_key or api_key)
    generation_writer = LlmMemoryWriter(clients.get_client(generation_connection), config.llm_config())
    daily_writer = generation_writer
    if any(value is not None for value in (
        config.daily_model, config.daily_base_url, config.daily_api_key, config.daily_reasoning_effort,
    )):
        daily_connection = LlmConnection(config.daily_base_url or base_url, config.daily_api_key or api_key)
        daily_writer = LlmMemoryWriter(clients.get_client(daily_connection), config.daily_llm_config())
    review_writer = None
    if config.review_api_key and config.review_api_key.get_secret_value().strip():
        review_connection = LlmConnection(config.review_url, config.review_api_key)
        review_writer = LlmMemoryWriter(clients.get_client(review_connection), config.review_config())
    return generation_writer, daily_writer, review_writer
