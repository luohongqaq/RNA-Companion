"""装配回复查询、生成器与模型客户端。

应用传入查询方法和连接配置。启用占位模式时无需模型客户端，未启用且没有密钥时不启动生成。
真实客户端随异步上下文关闭，后台任务的启停由应用容器和对话运行时负责。
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from pydantic import SecretStr

from infrastructure.llm import LlmClientFactory, LlmConnection
from shared.errors import InvalidStateError
from shared.tokens import TokenCounter

from contracts.conversation import Conversation, ConversationContext
from contracts.character import CharacterProfile, CharacterVisuals
from contracts.recall import RecallResult

from .input_processor import ReplyInputProcessor
from .config import ReplyConfig
from .domain.llm import ReplyLlmConfig
from .llm_writer import LlmReplyWriter
from .service import ReplyService
from .stub_writer import StubReplyWriter


@asynccontextmanager
async def build_reply_runtime(
    *,
    get_conversation: Callable[[str], Awaitable[Conversation]],
    read_profile: Callable[[str], Awaitable[CharacterProfile]],
    get_visuals: Callable[[str], Awaitable[CharacterVisuals]],
    get_turn_context: Callable[[str, str], Awaitable[ConversationContext]],
    read_predecessor_summary: Callable[[str], Awaitable[str | None]] | None,
    read_recall_result: Callable[[str, str, int], Awaitable[RecallResult | None]] | None = None,
    read_speech_language: Callable[[str], Awaitable[str | None]] | None = None,
    counter: TokenCounter | None,
    api_key: SecretStr | None,
    base_url: str,
    config: ReplyConfig,
    client_factory: LlmClientFactory | None = None,
) -> AsyncIterator[ReplyService | None]:
    """接入公开查询方法，装配回复服务并在退出时关闭模型客户端。

    Args:
        get_conversation: 按标识读对话，取角色标识。
        read_profile: 按角色读公开资料。
        get_visuals: 按角色读立绘选项。
        get_turn_context: 读已完成历史、当前输入与前驱窗口。
        read_predecessor_summary: 读前驱窗口摘要；没接摘要服务时不给。
        read_recall_result: 按对话、回合与输入版本回取在线召回结果；未启用召回时不给。
        read_speech_language: 可选按角色查询当前语音配音目标语种的回调；缺省时按中文单语处理。
        counter: 分词器；启用回复时必须给。
        api_key: 模型密钥；没配且没开占位生成器时不装回复。
        base_url: 模型地址，三个包共用一条连接。
        config: 回复模块自己的参数。

    Yields:
        回复服务；没有密钥且没开占位生成器时为 None。
    """
    if not config.stub and api_key is None:
        yield None
        return
    if counter is None:
        raise InvalidStateError("启用回复时必须提供分词器。")

    input_processor = ReplyInputProcessor(
        ReplyInputProcessor.build_material_loader(
            get_conversation,
            read_profile,
            get_visuals,
            read_speech_language=read_speech_language,
        ),
        ReplyInputProcessor.build_context_loader(get_turn_context, read_predecessor_summary),
        counter,
        config.input_token_limit,
        read_recall_result=read_recall_result,
    )
    if config.stub:
        yield ReplyService(input_processor, StubReplyWriter())
        return

    factory = client_factory or LlmClientFactory({})
    connection = LlmConnection(base_url, api_key)
    async with factory.bind({"reply": connection}) as clients:
        writer = LlmReplyWriter(
            clients.chat_client("reply"),
            ReplyLlmConfig(
                model=config.model,
                temperature=config.temperature,
                max_output_tokens=config.max_output_tokens,
                timeout_seconds=config.timeout_seconds,
                reasoning_effort=config.reasoning_effort,
            ),
        )
        yield ReplyService(input_processor, writer)
