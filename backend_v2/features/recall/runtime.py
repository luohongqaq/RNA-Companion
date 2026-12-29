"""装配在线记忆召回的完整运行时与顶层编排服务。

由应用容器在回复生成就位时调用：创建召回专用模型客户端与统一网关、装配五种
选材工具处理器与执行器，并依次组合 `MemoryPreflightService`、`MemorySelectionService`、
`RecallSummaryService` 和 `RecallService`。退出异步上下文时关闭模型客户端连接。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date

from pydantic import SecretStr

from contracts.character import CharacterProfile
from contracts.conversation import Conversation, ConversationContext
from contracts.memory import (
    KeywordSearchRequest, SnapshotListRequest, TopicTimelineRequest,
    SemanticMemoryHit, SemanticSearchRequest,
    DailyMemoryDetail,
    DailyMemoryDetailPage,
    EventCardMemoryDetail,
    EventCardMemoryPage,
    EventCardMemorySearchPage,
    MemorySnapshotCoverage,
    MemorySnapshotVersion,
    TopicDayBlockSearchPage,
    TopicMemoryDetail,
    TopicOverviewPage,
    TopicTimelinePage,
    UserProfileDetail,
)
from infrastructure.llm import LlmClientFactory, LlmConnection
from shared.tokens import TokenCounter

from .config import RecallConfig
from .llm_writer import LlmRecallWriter
from .branches.memory.material_reader import RecallMaterialReader
from .branches.memory.memory_recall_service import MemoryRecallService
from .branches.memory.preflight_service import MemoryPreflightService
from .branches.memory.selection_service import MemorySelectionService
from .branches.user_profile.input_processor import CountByCategory, ListSnapshotUserProfiles
from .branches.user_profile.selection_service import UserProfileSelectionService
from .branches.user_profile.user_profile_recall_service import UserProfileRecallService
from .input_processors import RecallContextInputProcessor
from .recall_progress_service import RecallProgressService
from .recall_service import RecallService
from .recall_summary_service import RecallSummaryService
from .branches.memory.tools.executor import MemoryToolExecutor
from .branches.memory.tools.expand_handler import ExpandToolHandler
from .branches.memory.tools.finish_handler import FinishSelectionToolHandler
from .branches.memory.tools.keyword_search_handler import KeywordSearchToolHandler
from .branches.memory.tools.list_handler import ListToolHandler
from .branches.memory.tools.semantic_search_handler import SearchMemories, SemanticSearchToolHandler


@asynccontextmanager
async def build_recall_runtime(
    *,
    progress_service: RecallProgressService,
    get_conversation: Callable[[str], Awaitable[Conversation]],
    get_turn_context: Callable[[str, str], Awaitable[ConversationContext]],
    list_recent_adopted_turn_ids: Callable[..., Awaitable[tuple[str, ...]]],
    read_profile: Callable[[str], Awaitable[CharacterProfile]],
    read_predecessor_summary: Callable[[str], Awaitable[str | None]] | None,
    read_snapshot_version: Callable[[str], Awaitable[MemorySnapshotVersion]],
    read_snapshot_coverage: Callable[[str, int], Awaitable[MemorySnapshotCoverage]],
    read_daily: Callable[[str, int, str], Awaitable[DailyMemoryDetail]],
    read_daily_by_date: Callable[[str, int, date], Awaitable[DailyMemoryDetail]],
    read_event_card: Callable[[str, int, str], Awaitable[EventCardMemoryDetail]],
    read_topic: Callable[[str, int, str], Awaitable[TopicMemoryDetail]],
    read_topic_timeline: Callable[[TopicTimelineRequest], Awaitable[TopicTimelinePage]],
    list_daily_details: Callable[[SnapshotListRequest], Awaitable[DailyMemoryDetailPage]],
    list_event_cards: Callable[[SnapshotListRequest], Awaitable[EventCardMemoryPage]],
    list_topic_overviews: Callable[[SnapshotListRequest], Awaitable[TopicOverviewPage]],
    search_dailies: Callable[[KeywordSearchRequest], Awaitable[DailyMemoryDetailPage]],
    search_event_cards: Callable[[KeywordSearchRequest], Awaitable[EventCardMemorySearchPage]],
    search_topic_day_blocks: Callable[[KeywordSearchRequest], Awaitable[TopicDayBlockSearchPage]],
    search_memories: SearchMemories | None,
    list_user_profiles: ListSnapshotUserProfiles | None = None,
    count_user_profiles_by_category: CountByCategory | None = None,
    read_user_profile: Callable[[str, int, str], Awaitable[UserProfileDetail]] | None = None,
    counter: TokenCounter | None,
    api_key: SecretStr | None,
    base_url: str,
    model: str,
    search_api_key: SecretStr | None = None,
    search_base_url: str | None = None,
    search_model: str | None = None,
    preflight_reasoning_effort: str | None = None,
    selection_reasoning_effort: str | None = "low",
    summary_reasoning_effort: str | None = "low",
    config: RecallConfig | None = None,
    client_factory: LlmClientFactory | None = None,
) -> AsyncIterator[RecallService | None]:
    """装配在线记忆召回服务并在退出时释放底层模型连接。

    当未配置模型密钥或未加载分词器时返回 `None`，由回复任务执行器退回空召回。
    当未启用向量语义检索（`recall_search` 为 `None`）时自动构造空语义检索回退，
    仍允许模型通过 `keyword_search`、`list` 和 `expand` 查阅已发布的正式记忆快照。

    Args:
        progress_service: 单回合召回进度、工具缓存与快照引用服务。
        get_conversation: 按对话标识读取所属角色的回调。
        get_turn_context: 读取已完成历史、当前输入与前驱窗口的回调。
        list_recent_adopted_turn_ids: 查询最近已正式采用回合标识的回调。
        read_profile: 读取角色公开资料的回调。
        read_predecessor_summary: 可选读取前驱窗口摘要的回调。
        read_snapshot_version: 读取角色当前记忆目录快照版本号的回调。
        read_snapshot_coverage: 读取固定快照下三类记忆覆盖统计的回调。
        read_daily: 按日记标识读取固定快照日记详情的回调。
        read_daily_by_date: 按日记日期读取固定快照日记详情的回调。
        read_event_card: 按事件卡标识读取固定快照事件卡详情的回调。
        read_topic: 按主题标识读取固定快照主题详情的回调。
        read_topic_timeline: 分页读取固定快照主题时间线的回调。
        list_daily_details: 按日期倒序分页读取固定快照日记正文的回调。
        list_event_cards: 按获知日倒序分页读取固定快照独立事件目录的回调。
        list_topic_overviews: 按日期范围分页读取固定快照主题概览的回调。
        search_dailies: 日记字面词检索回调。
        search_event_cards: 独立事件卡字面词检索回调。
        search_topic_day_blocks: 主题日块字面词检索回调。
        search_memories: 在线语义检索与重排回调（如 `MemorySemanticSearchService.search`）；未启用时为 None。
        counter: 本地 DeepSeek 分词计数器。
        api_key: 默认与总结模型调用密钥；缺失时不启用在线召回。
        base_url: 默认与总结模型服务地址。
        model: 默认与总结模型标识。
        search_api_key: 可选首轮预查询与选材阶段专用密钥，省略时沿用 `api_key`。
        search_base_url: 可选首轮预查询与选材阶段专用服务地址，省略时沿用 `base_url`。
        search_model: 可选首轮预查询与选材阶段专用模型标识，省略时沿用 `model`。
        preflight_reasoning_effort: 首轮预查询思考强度；省略时独立搜索模型默认 `disabled`，共用模型默认 `low`。
        selection_reasoning_effort: 选材探索阶段思考强度，默认 `low`。
        summary_reasoning_effort: 总结阶段思考强度，默认 `low`。
        config: 在线召回运行时配置，省略时使用默认值。

    Yields:
        装配完成的 `RecallService`；未具备运行条件时为 `None`。
    """
    if api_key is None or counter is None:
        yield None
        return

    active_config = config or RecallConfig()
    material_reader = RecallMaterialReader(read_event_card, read_topic, counter)

    async def _empty_semantic_search(request: SemanticSearchRequest) -> tuple[SemanticMemoryHit, ...]:
        """未启用向量检索时返回空命中，保留目录与关键词工具。"""
        return ()

    active_search_memories: SearchMemories = (
        search_memories if search_memories is not None else _empty_semantic_search
    )

    connections: dict[str, LlmConnection] = {"recall_summary": LlmConnection(base_url, api_key)}
    use_separate_search = False
    if (
        search_api_key is not None
        and bool(search_api_key.get_secret_value().strip())
        and search_base_url
        and search_model
    ):
        use_separate_search = True
        connections["recall_search"] = LlmConnection(search_base_url, search_api_key)

    factory = client_factory or LlmClientFactory({})
    async with factory.bind(connections) as clients:
        summary_client = clients.chat_client("recall_summary")
        search_client = clients.chat_client("recall_search") if use_separate_search else summary_client
        resolved_search_model = search_model if use_separate_search else model
        resolved_preflight_effort = (
            preflight_reasoning_effort
            if preflight_reasoning_effort is not None
            else ("disabled" if use_separate_search else "low")
        )
        writer = LlmRecallWriter(
            summary_client,
            model=model,
            preflight_client=search_client,
            preflight_model=resolved_search_model,
            preflight_reasoning_effort=resolved_preflight_effort,
            selection_client=search_client,
            selection_model=resolved_search_model,
            selection_reasoning_effort=selection_reasoning_effort,
            summary_client=summary_client,
            summary_model=model,
            summary_reasoning_effort=summary_reasoning_effort,
        )

        semantic_handler = SemanticSearchToolHandler(
            search_memories=active_search_memories,
            material_reader=material_reader,
            counter=counter,
            config=active_config,
            read_tool_cache=progress_service.read_tool_cache,
            save_tool_cache=progress_service.save_tool_cache,
        )
        keyword_handler = KeywordSearchToolHandler(
            search_dailies=search_dailies,
            search_event_cards=search_event_cards,
            search_topic_day_blocks=search_topic_day_blocks,
            counter=counter,
            config=active_config,
            semantic_fallback_handler=semantic_handler if search_memories is not None else None,
        )
        list_handler = ListToolHandler(
            list_daily_details=list_daily_details,
            list_event_cards=list_event_cards,
            list_topic_overviews=list_topic_overviews,
            counter=counter,
            config=active_config,
        )
        expand_handler = ExpandToolHandler(
            read_daily=read_daily,
            read_daily_by_date=read_daily_by_date,
            read_event_card=read_event_card,
            read_topic_timeline=read_topic_timeline,
            counter=counter,
            config=active_config,
        )
        finish_handler = FinishSelectionToolHandler(config=active_config)
        tool_executor = MemoryToolExecutor(
            semantic_search_handler=semantic_handler,
            keyword_search_handler=keyword_handler,
            list_handler=list_handler,
            expand_handler=expand_handler,
            finish_handler=finish_handler,
        )
        preflight_service = MemoryPreflightService(
            read_snapshot_coverage=read_snapshot_coverage,
            writer=writer,
            semantic_search_handler=semantic_handler if search_memories is not None else None,
            config=active_config,
        )
        selection_service = MemorySelectionService(
            writer=writer,
            tool_executor=tool_executor,
            progress_service=progress_service,
            config=active_config,
        )
        memory_recall_service = MemoryRecallService(
            progress_service=progress_service,
            preflight_service=preflight_service,
            selection_service=selection_service,
            list_recent_adopted_turn_ids=list_recent_adopted_turn_ids,
        )
        user_profile_recall_service = (
            UserProfileRecallService(
                progress_service=progress_service,
                selection_service=UserProfileSelectionService(
                    writer=writer,
                    list_user_profiles=list_user_profiles,
                    count_by_category=count_user_profiles_by_category,
                    progress_service=progress_service,
                    config=active_config,
                ),
            )
            if list_user_profiles is not None and count_user_profiles_by_category is not None
            else None
        )
        context_input_processor = RecallContextInputProcessor(
            get_turn_context=get_turn_context,
            read_profile=read_profile,
            read_predecessor_summary=read_predecessor_summary,
        )
        summary_service = RecallSummaryService(
            read_daily=read_daily,
            read_daily_by_date=read_daily_by_date,
            read_event_card=read_event_card,
            read_topic=read_topic,
            read_user_profile=read_user_profile,
            writer=writer,
            counter=counter,
            config=active_config,
        )
        yield RecallService(
            total_timeout_seconds=active_config.total_timeout_seconds,
            progress_service=progress_service,
            context_input_processor=context_input_processor,
            memory_recall_service=memory_recall_service,
            user_profile_recall_service=user_profile_recall_service,
            summary_service=summary_service,
            get_conversation=get_conversation,
            read_snapshot_version=read_snapshot_version,
        )
