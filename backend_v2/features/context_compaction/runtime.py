"""装配后台摘要：模型客户端、生成服务、任务表运行时。

容器提供公开的对话和角色查询。运行时用对话所属角色加载材料，
将冻结原文查询与生成服务接入派发器，资源生命周期由应用管理。
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from pydantic import SecretStr

from infrastructure.jobs import JobPool, JobRunner
from infrastructure.llm import LlmClientFactory, LlmConnection
from infrastructure.sqlite import SQLiteDatabase
from shared.errors import InvalidStateError
from shared.tokens import TokenCounter

from contracts.conversation import Conversation
from contracts.character import CharacterProfile

from .config import CompactionConfig
from .domain.summary import CompactionLlmConfig
from .domain.policy import HandoffPolicy
from .compaction_store import CompactionStore
from .compaction_store_sqlite import SQLiteCompactionStore
from .llm_writer import LlmCompactionWriter
from .compaction_processing import (
    CompactionJobExecutor,
    CompactionJobSource,
    LoadConversationIds,
    LoadSource,
)
from .service import ContextCompactionService


@asynccontextmanager
async def build_context_compaction_runtime(
    *,
    database: SQLiteDatabase,
    get_conversation: Callable[[str], Awaitable[Conversation]],
    read_profile: Callable[[str], Awaitable[CharacterProfile]],
    counter: TokenCounter | None,
    api_key: SecretStr | None,
    base_url: str,
    config: CompactionConfig,
    client_factory: LlmClientFactory | None = None,
) -> AsyncIterator[tuple[ContextCompactionService, "CompactionJobRuntime"]]:
    """装配后台摘要，退出时关闭模型客户端。

    Yields:
        摘要服务和任务运行时；任务运行时用自己的任务表跑派发器。

    Args:
        database: 已打开的业务库，用于压缩任务和快照。
        get_conversation: 按对话标识取公开字段。
        read_profile: 按角色标识读取名字、称呼、渲染后的角色卡与系统提示词。
        counter: 分词器；不传说明回复没启用，也就没有摘要。
        api_key: 启用摘要所需的模型密钥。
        base_url: 模型服务地址。
        config: 窗口额度、交接水位和摘要模型参数。

    Raises:
        InvalidStateError: 缺少模型密钥或分词器。
    """

    if api_key is None:
        raise InvalidStateError("启用摘要时必须提供模型密钥。")
    if counter is None:
        raise InvalidStateError("启用摘要时必须提供分词器。")

    async def load_material(conversation_id: str) -> CharacterProfile:
        """按对话找到角色，再取一次生成材料。"""
        conversation = await get_conversation(conversation_id)
        return await read_profile(conversation.character_id)

    factory = client_factory or LlmClientFactory({})
    connection = LlmConnection(base_url, api_key)
    async with factory.bind({"compaction": connection}) as clients:
        writer = LlmCompactionWriter(
            clients.chat_client("compaction"),
            CompactionLlmConfig(
                model=config.model,
                timeout_seconds=config.timeout_seconds,
                max_output_tokens=config.max_output_tokens,
                reasoning_effort=config.reasoning_effort,
            ),
        )
        policy = HandoffPolicy(
            window_tokens=config.window_tokens,
            prepare_ratio=config.prepare_ratio,
            hard_ratio=config.hard_ratio,
            retain_turns=config.retain_turns,
            summary_ratio=config.summary_ratio,
        )
        store = SQLiteCompactionStore(database)
        service = ContextCompactionService(
            writer, load_material, counter, policy, store=store,
        )
        yield service, CompactionJobRuntime(store, service)


class CompactionJobRuntime:
    """摘要任务的运行时：任务表、生成服务和派发器。

    Args:
        store: 压缩任务与摘要快照的仓储。
        service: 生成摘要并写回快照的服务。
    """

    def __init__(self, store: CompactionStore, service: ContextCompactionService) -> None:
        """保存仓储和生成服务。"""
        self._store = store
        self._service = service

    def build_executor(
        self, load_source: LoadSource, *,
        on_manual_failure: Callable[[str], Awaitable[None]] | None = None,
        on_compaction_published: Callable[[str], Awaitable[None]] | None = None,
    ) -> CompactionJobExecutor:
        """绑定当前摘要模型，沿用同一数据库的任务和租约。"""
        return CompactionJobExecutor(
            load_source, self._service.compact,
            self._store.publish_summary, self._store.fail_compaction_job,
            self._store.renew_compaction_lease,
            on_manual_failure=on_manual_failure, on_compaction_published=on_compaction_published,
        )

    @asynccontextmanager
    async def build_dispatcher(
        self, *, pool: JobPool, polling_interval: float,
        load_source: LoadSource, load_conversation_ids: LoadConversationIds,
        on_manual_failure: Callable[[str], Awaitable[None]] | None = None,
        on_compaction_published: Callable[[str], Awaitable[None]] | None = None,
    ) -> AsyncIterator[JobRunner]:
        """用后台池执行摘要任务，退出时停止派发。

        Args:
            pool: 摘要任务使用的并发池。
            polling_interval: 轮询待办任务的间隔，单位为秒。
            load_source: 按窗口和冻结点读取原文与继承材料的方法。
            load_conversation_ids: 按窗口批量取对话标识的方法。
            on_manual_failure: 手动摘要终止时按请求标识解除封存等待。
            on_compaction_published: 快照写好后检查一次交接。

        Yields:
            正在运行的摘要派发器。
        """
        # 上次进程停下时还在执行的任务已经没有执行者，启动时先收回。
        await self._store.reset_interrupted_compaction_jobs()
        runner = JobRunner(
            CompactionJobSource(
                load_conversation_ids, self._store.scan_compaction_jobs,
                self._store.claim_compaction_job, self._store.reset_expired_compaction_jobs,
            ),
            self.build_executor(
                load_source,
                on_manual_failure=on_manual_failure,
                on_compaction_published=on_compaction_published,
            ),
            pool=pool,
            polling_interval=polling_interval,
        )
        try:
            await runner.start()
            yield runner
        finally:
            await runner.stop()
