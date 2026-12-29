"""装配应用的服务，并管理资源与后台任务的启停。

构造和启动分开：`build_container()` 只记下配置，`start()` 才打开资源、建服务、起后台任务，
`stop()` 反向收尾。起一半失败时也走 `stop()`，不留下半个应用。
"""

from __future__ import annotations

import asyncio
import logging
from pydantic import SecretStr
from contextlib import AsyncExitStack
from dataclasses import replace

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from qdrant_client import AsyncQdrantClient

from contracts.settings import UserSettingsSnapshot
from features.character import CharacterService, build_character_service
from features.wizard import CharacterWizardService
from features.context_compaction import CompactionConfig, build_context_compaction_runtime
from features.conversation import (
    ContextService, ConversationConfig, ConversationService, EventService, HandoffService,
    MessageService, WindowEventService, build_conversation_runtime,
)
from features.memory import (
    MemoryConfig, MemoryProductionService, MemoryQueryService, MemoryRetentionService,
    MemoryRuntime, MemorySnapshotService,
    build_memory_query_service, build_memory_retention_service, build_memory_runtime,
    build_memory_snapshot_service,
)
from features.recall import (
    RecallConfig, RecallProgressService, RecallService,
    build_recall_progress_service, build_recall_runtime,
)
from features.reply import ReplyConfig, ReplyService, build_reply_runtime
from features.settings import SettingsService, build_settings_service
from features.tts import (
    SpeechService,
    TtsConfig,
    TtsRuntime,
    VoiceProfileService,
    build_tts_runtime,
)
from infrastructure.jobs import JobPool, JobResources, JobRunner
from infrastructure.llm import LlmClientFactory
from infrastructure.polling import PollingWorker
from infrastructure.sqlite import SQLiteDatabase
from infrastructure.tokenizer import DeepSeekTokenizer

from .assembly import open_resources
from .config import ENV_FILE, RuntimeSettings
from .runtime_options import RuntimeOptions


logger = logging.getLogger("rna_companion.lifecycle")


class ApplicationContainer:
    """应用的全部服务，以及它们共用的资源。

    Args:
        settings: 进程启动时读到的配置。
    """

    database: SQLiteDatabase
    qdrant: AsyncQdrantClient
    settings_service: SettingsService
    context_service: ContextService
    window_events: WindowEventService
    conversation_service: ConversationService
    message_service: MessageService
    event_service: EventService
    character_service: CharacterService
    character_wizard: CharacterWizardService
    memory_query_service: MemoryQueryService
    memory_retention_service: MemoryRetentionService
    memory_snapshot_service: MemorySnapshotService
    recall_progress_service: RecallProgressService
    tts_voice_profile_service: VoiceProfileService
    tts_speech_service: SpeechService

    def __init__(self, settings: RuntimeSettings) -> None:
        """保存启动配置，后台组件在启用对应功能时装配。"""
        self.settings = settings
        self._base_settings = settings
        self._lifetime = AsyncExitStack()
        self._voice_resources = AsyncExitStack()
        self.preferences_lock = asyncio.Lock()
        self.applying = None
        self.apply_error = ""
        # 记忆的登记入口与任务运行时；关闭时都是 None。
        self.memory_production_service: MemoryProductionService | None = None
        self.memory_runtime: MemoryRuntime | None = None
        self.tts_runtime: TtsRuntime | None = None
        self.recall_service: RecallService | None = None
        self.reply_job_runner: JobRunner | None = None
        # 交接与封存的入口：路由受理手动封存时用它，没启用摘要时为 None。
        self.handoff: HandoffService | None = None
        self._resources: AsyncExitStack | None = None

    async def start(self) -> None:
        """打开资源、装配服务、启动后台任务。

        Raises:
            Exception: 任何一步失败；失败时先收回已启动的部分再抛出。
        """

        self._resources = AsyncExitStack()
        try:
            await self._open_resources()
            self.options = self.prepare_options(self.settings_service.preferences())
            self.memory_pool_size = self.options.configs["memory"].pool_size
            self._configure(self.options)
            await self.character_service.register_bundled_character()
            await self._start_tts()
            await self._start_workers()
        except BaseException:
            await self.stop()
            raise

    async def _open_resources(self) -> None:
        """打开业务库与向量库，读这次进程的配置，建好共用组件。"""

        self.database, self.qdrant = await self._lifetime.enter_async_context(
            open_resources(self.settings)
        )
        # 启动时读一次 .env 并记下生效设置，之后的请求都以它为"重启前"的基准。
        self.settings_service = build_settings_service(self.settings.env_path)
        # 回复的参数跟着回复包走；连接地址和密钥留在根配置，三个包共用一条连接。
        self._reply_config = ReplyConfig.from_env(ENV_FILE)
        # 对话的单轮上限跟着对话包走。
        self._conversation_config = ConversationConfig.from_env(ENV_FILE)
        # 记忆的开关与并发额度跟着记忆包走；关闭时连池子都不建。
        self._memory_config = MemoryConfig.from_env(ENV_FILE)
        # 在线召回的搜索思考时间与快照清理节奏跟着召回包走。
        self._recall_config = RecallConfig.from_env(ENV_FILE)
        # 语音合成的开关与本地引擎连接参数跟着 TTS 包走。
        self._tts_config = TtsConfig.from_env(ENV_FILE)
        self._base_configs = {
            "tts": self._tts_config,
            "reply": self._reply_config, "memory": self._memory_config,
            "recall": self._recall_config, "conversation": self._conversation_config,
            "compaction": CompactionConfig(_env_file=ENV_FILE),
        }
        self._counter = None

    def prepare_options(self, preferences: UserSettingsSnapshot) -> RuntimeOptions:
        """保存前用启动基线校验设置，移除覆盖值时能恢复原配置。"""
        plan = self.settings_service.prepare(preferences)
        return RuntimeOptions(self._base_settings, self._base_configs, plan)

    async def check_vector_connection(self, config: MemoryConfig, *, rerank: bool) -> None:
        """允许用户在首次启用记忆生产前测试草稿连接。"""
        await MemoryRuntime.check_vector_connection(config, rerank=rerank)

    def _set_options(self, options: RuntimeOptions) -> None:
        """同步切换本次装配使用的配置引用。"""
        self.settings = options.settings
        self._reply_config = options.configs["reply"]
        self._memory_config = options.configs["memory"]
        self._conversation_config = options.configs["conversation"]
        self._recall_config = options.configs["recall"]
        self._compaction_config = options.configs["compaction"]
        self._active_options = options
        self._tts_config = options.configs["tts"]

    def _configure(self, options: RuntimeOptions) -> None:
        """装配新一代业务服务，复用数据库和已加载的分词器。"""
        self._set_options(options)
        enabled = self._reply_config.stub or self.settings.reply_api_key is not None or options.chat_only is not None
        # 分词器只建一份：回复侧量整份输入，对话侧量每一轮，两个模块共用一个实例。
        # 回复没开时不加载——分词器要读文件算版本，这笔开销只在真会生成时付。
        if enabled and self._counter is None:
            self._counter = DeepSeekTokenizer(self.settings.tokenizer_path)
        # 池子按任务族分：回复占前台，压缩单独一个后台槽。
        # 日记的并发池由 MemoryRuntime 在启用时创建。
        if not hasattr(self, "_foreground"):
            self._foreground = JobPool("foreground", 4)
        else:
            self._foreground.resume()
        self._compaction = JobPool("compaction", 1)
        self._build_services()

    async def _start_workers(self) -> None:
        """按依赖顺序打开需要随模型配置更新的组件。"""
        self._client_factory = LlmClientFactory({})
        self._job_resources = JobResources()
        self._resources.push_async_callback(self._retire_job_resources)
        self._memory_runner = self._compaction_runner = None
        await self._start_snapshot_cleanup()
        await self._start_compaction()
        await self._start_memory()
        await self._start_reply()

    async def _retire_job_resources(self) -> None:
        """派发器停止后释放当前版本，旧版本由各自最后退出的任务释放。"""
        await self._job_resources.retire()

    async def _replace_workers(self, options: RuntimeOptions) -> None:
        """先排空后台任务，最后短暂暂停前台领取，避免关闭在途模型连接。"""
        if self.memory_runtime is not None:
            await self.memory_runtime.drain_jobs()
        self._compaction.pause()
        await self._compaction.wait_idle()
        self._foreground.pause()
        await self._foreground.wait_idle()
        await self._resources.aclose()
        self._resources = AsyncExitStack()
        self.memory_runtime = self.memory_production_service = None
        self.reply_job_runner = self.recall_service = self.handoff = None
        self._configure(options)
        if self.tts_runtime is None or self.tts_runtime.config != self._tts_config:
            await self._voice_resources.aclose()
            self.tts_runtime = None
            await self._start_tts()
        await self._start_workers()

    def _can_switch_models(self, options: RuntimeOptions) -> bool:
        """任务源和资源结构不变时，保留原派发器、索引、语音服务与轮询器。"""
        if self.reply_job_runner is None:
            return False
        if not (options.chat_only or options.settings.reply_api_key or options.chat_config.stub):
            return False
        if bool(options.settings.reply_api_key) != bool(self.settings.reply_api_key):
            return False
        if options.configs["tts"] != self._tts_config or options.configs["conversation"] != self._conversation_config:
            return False
        memory_config = options.configs["memory"]
        # 向量编码和重排由记忆运行时持有，仅更换文本生成器不会更新这两个客户端。
        if (memory_config.embedding_url != self._memory_config.embedding_url
                or memory_config.embedding_api_key != self._memory_config.embedding_api_key):
            return False
        if memory_config.online_rerank_limit != self._memory_config.online_rerank_limit:
            return False
        if bool(memory_config.review_api_key) != bool(self._memory_config.review_api_key):
            return False
        compaction = options.configs["compaction"]
        if bool(compaction.api_key or options.settings.reply_api_key) != (self._compaction_runner is not None):
            return False
        # 交接服务也持有窗口策略，只有模型变化时可以单独换执行器。
        for field in ("window_tokens", "prepare_ratio", "hard_ratio", "retain_turns", "summary_ratio"):
            if getattr(compaction, field) != getattr(self._compaction_config, field):
                return False
        return True

    async def _switch_models(self, options: RuntimeOptions) -> None:
        """先构造完整的新执行器，再同步发布，旧任务完成后释放旧连接。"""
        new_resources = JobResources()
        settings = options.settings
        memory_runtime = self.memory_runtime
        compaction_service = self._compaction_service
        try:
            recall_progress_service = build_recall_progress_service(self.database, config=options.configs["recall"])
            reply_service, recall_service = await self._build_reply_and_recall_services(
                options, new_resources, recall_progress_service,
            )
            reply_executor = self._conversation_runtime.build_executor(
                reply_service, options.chat_config.timeout_seconds,
                run_recall=recall_service.recall if recall_service is not None else None,
                on_turn_adopted=self.handoff.handle_turn_adopted if self.handoff else None,
                on_reply_adopted=self.tts_speech_service.schedule_message_synthesis,
            )
            if memory_runtime is not None:
                generator_factory = memory_runtime.build_generator_factory(
                    config=options.configs["memory"],
                    base_url=settings.reply_base_url,
                    api_key=settings.reply_api_key,
                    client_factory=self._client_factory,
                    resources=new_resources.stack,
                )
                memory_executor = memory_runtime.build_executor(generator_factory)
            if self._compaction_runner is not None:
                compaction_service, compaction_runtime = await self._build_compaction(options, new_resources)
                compaction_executor = compaction_runtime.build_executor(
                    self.context_service.read_window_source,
                    on_manual_failure=self.handoff.handle_manual_failure,
                    on_compaction_published=self.handoff.handle_compaction_published,
                )
        except BaseException:
            await new_resources.retire()
            raise

        # 发布期间没有 await，同一事件循环里的新任务只能看到完整的一版。
        previous_resources = self._job_resources
        self._job_resources = new_resources
        self._set_options(options)
        self.recall_service = recall_service
        self.recall_progress_service = recall_progress_service
        self._compaction_service = compaction_service
        self.reply_job_runner.use_executor(new_resources, reply_executor)
        if memory_runtime is not None:
            memory_runtime.generator_factory = generator_factory
            self._memory_runner.use_executor(new_resources, memory_executor)
        if self._compaction_runner is not None:
            self._compaction_runner.use_executor(new_resources, compaction_executor)
        try:
            await previous_resources.retire()
        except Exception:
            logger.exception("settings.previous_clients_close_failed")

    async def apply_options(
        self, options: RuntimeOptions, previous: UserSettingsSnapshot, saved_version: str,
    ) -> None:
        """统一应用已保存的设置，失败时仅回滚本次写入，保留外部更新。"""
        self.apply_error = ""
        # 并发池容量只在进程启动时确定，即使本次还切换其他服务也保留原容量。
        memory_config = options.configs["memory"]
        if memory_config.pool_size != self.memory_pool_size:
            options.configs["memory"] = memory_config.model_copy(update={"pool_size": self.memory_pool_size})
        rebuild = False
        try:
            rebuild = not self._can_switch_models(options)
            if rebuild:
                await self._replace_workers(options)
            else:
                await self._switch_models(options)
            self.options = options
        except asyncio.CancelledError:
            # 关停时不再拉起后台任务，下次启动应读取上次成功应用的设置。
            await self._restore_preferences(previous, saved_version)
            raise
        except Exception:
            logger.exception("settings.apply_failed")
            await self._restore_preferences(previous, saved_version)
            # 普通切换在准备完成前不会发布，只有重建服务才需要恢复运行时。
            if rebuild:
                try:
                    await self._replace_workers(self.options)
                except Exception:
                    logger.exception("settings.restore_failed")
                    self.apply_error = "后台服务恢复失败，请检查配置文件和后端日志。"

    async def _restore_preferences(self, previous: UserSettingsSnapshot, saved_version: str) -> None:
        """用本次写入返回的版本执行条件回滚，避免覆盖其后写入的内容。"""
        try:
            await self.settings_service.save_preferences(replace(previous, version=saved_version))
            self.apply_error = "应用失败，已恢复上次设置，请修改后重新保存。"
        except Exception:
            logger.exception("settings.file_restore_failed")
            self.apply_error = "应用失败，配置文件已变更或无法写入，请重新读取并检查设置。"

    def _build_services(self) -> None:
        """装配对话、角色与向导；后建的服务从这里拿前面服务的公开查询。"""

        # 窗口硬线由摘要服务按同一份政策给出，收消息和交接认的是同一个数。
        services, self._conversation_runtime = build_conversation_runtime(
            self.database,
            counter=self._counter,
            pool=self._foreground,
            previous=getattr(self, "_conversation_runtime", None),
            turn_input_limit=self._conversation_config.turn_input_limit,
        )
        self.context_service = services.context
        self.window_events = services.window_events
        self.conversation_service = services.conversations
        self.message_service = services.messages
        self.event_service = services.events
        if hasattr(self, "character_wizard"):
            # 保留向导的写锁和正在使用的角色服务，重新建立持有召回时间参数的进度服务。
            self.recall_progress_service = build_recall_progress_service(self.database, config=self._recall_config)
            return
        # 角色列表按最近聊天排序：查询由对话服务提供，两个模块不互相 import。
        self.character_service = build_character_service(
            self.database,
            self.settings.characters_path,
            last_chats=self.conversation_service.get_last_chat_times,
        )
        # 向导的草稿放在数据目录里：草稿不是角色，坏了也不影响正式数据。
        self.character_wizard = CharacterWizardService(
            self.settings.data_dir / "drafts",
            find_character=self.character_service.find_character_by_name,
            create_character=self.character_service.create_character,
            check_package=self.character_service.check_package,
            preview_package=self.character_service.preview_package,
        )
        # 正式记忆只读查询只依赖 SQLite，关闭记忆生产时仍可浏览已发布内容。
        self.memory_query_service = build_memory_query_service(self.database)
        # 在线召回进度服务与记忆目录快照服务共享同一数据库，通过回调保护活跃快照不被误删。
        self.recall_progress_service = build_recall_progress_service(
            self.database, config=self._recall_config,
        )
        self.memory_snapshot_service = build_memory_snapshot_service(
            self.database,
            read_earliest_pinned_version=self.recall_progress_service.read_earliest_pinned_snapshot_version,
        )
        # 独立事件卡留存服务通过对话与召回模块的只读回调判断冷却临界日与近期命中，不跨模块查表。
        self.memory_retention_service = build_memory_retention_service(
            self.database,
            list_user_active_days=self.context_service.list_user_active_days,
            list_recently_used_event_card_ids=self.recall_progress_service.list_recently_used_event_card_ids,
        )

    async def _start_snapshot_cleanup(self) -> None:
        """启动低频后台轮询，先释放超期孤儿召回再清理过期目录历史区间与旧工具缓存。"""
        await self._resources.enter_async_context(
            PollingWorker(
                self._cleanup_expired_snapshots,
                polling_interval=self._recall_config.snapshot_cleanup_interval_seconds,
                name="memory.snapshot_cleanup",
            )
        )

    async def _cleanup_expired_snapshots(self) -> None:
        """先冷却到期独立事件卡，再回收超期孤儿召回并清理过期目录快照与旧版本工具缓存。"""
        await self.memory_retention_service.cool_all_characters()
        await self.recall_progress_service.reclaim_expired_running_recalls()
        cleanup_results = await self.memory_snapshot_service.cleanup_all_snapshot_histories()
        for cleanup_result in cleanup_results:
            if cleanup_result.oldest_available_version > 0:
                await self.recall_progress_service.cleanup_tool_cache_before_version(
                    cleanup_result.character_id,
                    min_snapshot_version=cleanup_result.oldest_available_version,
                )

    async def _build_compaction(self, options: RuntimeOptions, job_resources: JobResources):
        """绑定当前版本的摘要模型，派发和恢复只在启动阶段进行。"""
        compaction_config = options.configs["compaction"]
        return await job_resources.stack.enter_async_context(
            build_context_compaction_runtime(
                client_factory=self._client_factory,
                database=self.database,
                get_conversation=self.context_service.get_conversation,
                read_profile=self.character_service.read_profile,
                counter=self._counter,
                api_key=compaction_config.api_key or options.settings.reply_api_key,
                base_url=compaction_config.base_url or options.settings.reply_base_url,
                config=compaction_config,
            )
        )
    async def _start_compaction(self) -> None:
        """启动摘要派发、窗口交接与封存轮询。"""
        self._compaction_service = None
        if self._counter is None or not (self._compaction_config.api_key or self.settings.reply_api_key):
            return
        self._compaction_service, compaction_runtime = await self._build_compaction(
            self._active_options, self._job_resources,
        )
        self.handoff = self._conversation_runtime.build_handoff_service(
            self._compaction_service, notify_sealed=self._notify_window_sealed,
        )
        await self.handoff.resume_pending_seals()
        self._compaction_runner = await self._resources.enter_async_context(compaction_runtime.build_dispatcher(
            pool=self._compaction,
            polling_interval=self.settings.dispatch_polling_interval,
            load_source=self.context_service.read_window_source,
            load_conversation_ids=self.context_service.read_window_conversation_ids,
            on_compaction_published=self.handoff.handle_compaction_published,
            on_manual_failure=self.handoff.handle_manual_failure,
        ))
        self._compaction_runner.use_executor(self._job_resources)
        await self._resources.enter_async_context(
            self._conversation_runtime.build_seal_polling_worker(self.handoff)
        )

    def _notify_window_sealed(self) -> None:
        """记忆启用时唤醒登记协程，关闭期间由事件表保留积压。"""
        if self.memory_runtime is not None:
            self.memory_runtime.notify_window_sealed()

    async def _start_memory(self) -> None:
        """先启动记忆派发器和主题补扫，再消费封存事件。

        缺少摘要服务或审核密钥时暂停生产，设置页仍可用。
        """

        if not self._memory_config.enabled:
            return
        if self._compaction_service is None or self.settings.reply_api_key is None:
            # 没有摘要服务时不能把"接不上"当成"这一窗暂时没有摘要"。
            logger.info("memory.paused missing=reply_or_compaction")
            return
        review_key = self._memory_config.review_api_key
        if review_key is None or not review_key.get_secret_value().strip():
            logger.info("memory.paused missing=review")
            return
        self.memory_production_service, self.memory_runtime = (
            await self._resources.enter_async_context(
                build_memory_runtime(
                    client_factory=self._client_factory, model_resources=self._job_resources.stack,
                    database=self.database,
                    qdrant=self.qdrant,
                    list_windows=self.context_service.list_sealed_windows,
                    base_url=self.settings.reply_base_url,
                    api_key=self.settings.reply_api_key,
                    list_pending_events=self.window_events.list_pending_events,
                    ensure_event=self.window_events.ensure_event,
                    defer_event=self.window_events.defer_event,
                    read_window=self.context_service.read_sealed_window_source,
                    read_profile=self.character_service.read_profile,
                    read_predecessor=lambda window_id, snapshot_id: (
                        self._compaction_service.read_predecessor_context(
                            window_id, snapshot_id=snapshot_id,
                        )
                    ),
                    config=self._memory_config,
                )
            )
        )

        # 先绑定登记通知并扫描积压任务。退出时按逆序停登记、停派发、关闭模型连接。
        self._memory_runner = await self._resources.enter_async_context(self.memory_runtime.build_dispatcher(
            polling_interval=self.settings.dispatch_polling_interval,
        ))
        self._memory_runner.use_executor(self._job_resources)
        if self.memory_runtime.topic_enabled:
            await self._resources.enter_async_context(self.memory_runtime.topic_registration_polling_worker())
        await self._resources.enter_async_context(self.memory_runtime.registration_polling_worker())

    async def _start_tts(self) -> None:
        """装配语音合成运行时与服务；关闭开关时仍允许管理音色档案。"""
        async def _ensure_character_exists(character_id: str) -> None:
            await self.character_service.read_profile(character_id)

        self.tts_runtime = await self._voice_resources.enter_async_context(
            build_tts_runtime(
                self.database,
                self.settings.data_dir,
                self._tts_config,
                read_message=self.context_service.read_message,
                ensure_character_exists=_ensure_character_exists,
            )
        )
        self.tts_voice_profile_service = self.tts_runtime.voice_profile_service
        self.tts_speech_service = self.tts_runtime.speech_service

    async def _build_reply_and_recall_services(
        self, options: RuntimeOptions, job_resources: JobResources,
        recall_progress_service: RecallProgressService,
    ) -> tuple[ReplyService | None, RecallService | None]:
        """为同一版任务装配回复和召回服务，构建期间不修改在用服务。

        Returns:
            依次返回回复服务和召回服务。未配置回复连接且未启用占位模式时，
            回复服务为空。召回关闭、使用占位模式或无默认密钥时，召回服务为空。
        """
        settings = options.settings
        memory_config = options.configs["memory"]
        reply_config = options.configs["reply"]
        recall_config = options.configs["recall"]
        recall_service = None

        # 摘要服务比回复先建：回复组装和在线召回都要读前驱窗口的摘要。
        read_predecessor_summary = (
            None if self._compaction_service is None
            else self._compaction_service.read_predecessor_summary
        )
        # 占位模式跳过真实模型召回；真实密钥就位时装配完整的在线记忆召回服务。
        search_memories = (
            self.memory_runtime.semantic_search.search
            if self.memory_runtime is not None and self.memory_runtime.semantic_search is not None
            else None
        )
        search = options.search
        summary = options.summary
        search_key = memory_config.review_api_key
        search_url = memory_config.review_url
        search_model = memory_config.review_model
        preflight_effort = None
        if search:
            search_key = SecretStr(search.api_key)
            search_url = search.base_url
            search_model = search.model
        elif summary and not (search_key and search_key.get_secret_value().strip()):
            # 单独指定总结连接时，搜索仍沿用回复模型及原查询思考强度。
            search_key = settings.reply_api_key
            search_url = settings.reply_base_url
            search_model = reply_config.model
            preflight_effort = "low"
        if options.recall_enabled and not reply_config.stub and settings.reply_api_key is not None:
            recall_service = await job_resources.stack.enter_async_context(
                build_recall_runtime(
                    client_factory=self._client_factory,
                    progress_service=recall_progress_service,
                    get_conversation=self.context_service.get_conversation,
                    get_turn_context=self.context_service.get_turn_context,
                    list_recent_adopted_turn_ids=self.context_service.list_recent_adopted_turn_ids,
                    read_profile=self.character_service.read_profile,
                    read_predecessor_summary=read_predecessor_summary,
                    read_snapshot_version=self.memory_snapshot_service.get_snapshot_version,
                    read_snapshot_coverage=self.memory_snapshot_service.read_snapshot_coverage,
                    read_daily=self.memory_snapshot_service.get_snapshot_daily,
                    read_daily_by_date=self.memory_snapshot_service.get_snapshot_daily_by_date,
                    read_event_card=self.memory_snapshot_service.get_snapshot_event_card,
                    read_topic=self.memory_snapshot_service.get_snapshot_topic,
                    read_topic_timeline=self.memory_snapshot_service.read_snapshot_topic_timeline,
                    list_daily_details=self.memory_snapshot_service.list_snapshot_daily_details,
                    list_event_cards=self.memory_snapshot_service.list_snapshot_event_cards,
                    list_topic_overviews=self.memory_snapshot_service.list_snapshot_topic_overviews,
                    search_dailies=self.memory_snapshot_service.search_snapshot_dailies,
                    search_event_cards=self.memory_snapshot_service.search_snapshot_event_cards,
                    search_topic_day_blocks=self.memory_snapshot_service.search_snapshot_topic_day_blocks,
                    search_memories=search_memories,
                    list_user_profiles=self.memory_snapshot_service.list_snapshot_user_profiles,
                    count_user_profiles_by_category=self.memory_snapshot_service.count_user_profiles_by_category,
                    read_user_profile=self.memory_snapshot_service.get_snapshot_user_profile,
                    counter=self._counter,
                    api_key=SecretStr(summary.api_key) if summary else settings.reply_api_key,
                    base_url=summary.base_url if summary else settings.reply_base_url,
                    model=summary.model if summary else reply_config.model,
                    search_api_key=search_key,
                    search_base_url=search_url,
                    search_model=search_model,
                    preflight_reasoning_effort=preflight_effort,
                    summary_reasoning_effort=recall_config.summary_reasoning_effort,
                    config=recall_config,
                )
            )
        chat = options.chat_only
        reply_service = await job_resources.stack.enter_async_context(
            build_reply_runtime(
                client_factory=self._client_factory,
                get_conversation=self.context_service.get_conversation,
                read_profile=self.character_service.read_profile,
                get_visuals=self.character_service.get_visuals,
                get_turn_context=self.context_service.get_turn_context,
                read_predecessor_summary=read_predecessor_summary,
                read_recall_result=(
                    recall_progress_service.read_recall_result
                    if recall_service is not None else None
                ),
                read_speech_language=(
                    self.tts_voice_profile_service.get_speech_language
                    if self._tts_config.enabled else None
                ),
                counter=self._counter,
                api_key=SecretStr(chat.api_key) if chat else settings.reply_api_key,
                base_url=chat.base_url if chat else settings.reply_base_url,
                config=options.chat_config,
            )
        )
        return reply_service, recall_service

    async def _start_reply(self) -> None:
        """首次启动派发器时才收回遗留回复任务。"""
        reply_service, self.recall_service = await self._build_reply_and_recall_services(
            self._active_options, self._job_resources, self.recall_progress_service,
        )
        if reply_service is None:
            return
        self.reply_job_runner = await self._resources.enter_async_context(
            self._conversation_runtime.build_dispatcher(
                reply_service,
                self._active_options.chat_config.timeout_seconds,
                self.settings.dispatch_polling_interval,
                run_recall=self.recall_service.recall if self.recall_service is not None else None,
                on_turn_adopted=self.handoff.handle_turn_adopted if self.handoff is not None else None,
                on_reply_adopted=self.tts_speech_service.schedule_message_synthesis,
            ),
        )

        self.reply_job_runner.use_executor(self._job_resources)

    async def stop(self) -> None:
        """先停后台任务，再按启动的逆序关资源。

        每一步各自兜底：某一步失败只记日志，后面的资源照样关。
        """

        if self.applying and not self.applying.done():
            self.applying.cancel()
            await asyncio.gather(self.applying, return_exceptions=True)
        self.reply_job_runner = None
        self.recall_service = None
        self.handoff = None
        self.memory_production_service = None
        self.memory_runtime = None
        self.tts_runtime = None
        resources, self._resources = self._resources, None
        if resources is not None:
            try:
                await resources.aclose()
            except Exception:
                logger.exception("application_stop_failed step=resources")
        try:
            await self._voice_resources.aclose()
        finally:
            await self._lifetime.aclose()


def build_container(settings: RuntimeSettings) -> ApplicationContainer:
    """按配置建出容器；不碰 IO，资源与后台任务交给 `start()`。

    Args:
        settings: 进程启动时读到的配置。

    Returns:
        尚未启动的容器。
    """

    return ApplicationContainer(settings)
