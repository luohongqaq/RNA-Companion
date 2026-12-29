"""公开对话模块的服务、分页常量与构建入口。

应用通过包根取得服务和迁移入口，运行时由 runtime.py 装配。
领域规则与事务脚本由模块内部使用，调用方通过服务完成读写。
"""

from infrastructure.sqlite import SQLiteDatabase, SchemaMigrator

from .config import ConversationConfig
from .context_service import ContextService
from .conversation_service import ConversationService
from .conversation_store_sqlite import SQLiteConversationStore
from .domain.conversation import ConversationSealed
from .domain.message import TurnInputTooLarge
from .domain.pagination import PAGE_LIMIT_DEFAULT, PAGE_LIMIT_MAX
from .domain.seal import NothingToSeal, SealInProgress, TurnInProgress
from .event_service import EventService
from .handoff_service import HandoffService
from .message_service import MessageService
from .recall import RunRecall
from .reply_processing import ReplyJobExecutor, ReplyJobSource
from .window_event_service import WindowEventService
from .runtime import ConversationServices, build_conversation_runtime, build_conversation_services
from .script.module_db_schema import CONVERSATION_SCHEMA

__all__ = [
    "CONVERSATION_SCHEMA",
    "ConversationConfig",
    "ConversationSealed",
    "ContextService",
    "ConversationService",
    "ConversationServices",
    "EventService",
    "HandoffService",
    "WindowEventService",
    "MessageService",
    "NothingToSeal",
    "PAGE_LIMIT_DEFAULT",
    "PAGE_LIMIT_MAX",
    "RunRecall",
    "ReplyJobExecutor",
    "ReplyJobSource",
    "SealInProgress",
    "SQLiteConversationStore",
    "TurnInProgress",
    "TurnInputTooLarge",
    "build_conversation_services",
    "build_conversation_runtime",
    "migrate",
]


async def migrate(database: SQLiteDatabase) -> None:
    """升级对话模块拥有的表。

    Args:
        database: 已打开的业务数据库。
    """
    await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
