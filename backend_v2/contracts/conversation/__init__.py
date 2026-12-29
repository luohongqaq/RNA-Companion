"""按业务用途组织对话模块对外提供的数据契约。

新增类型时，先看调用方拿到数据后要做什么。相同的消息在历史列表、回复生成
和摘要压缩中承担不同职责，分别归入 message.py、context.py 和 window_source.py。

各文件的职责与公开类型

- overview.py 描述对话本身。Conversation 表示对话身份，OpenConversationResult
  记录本次打开是否新建，ConversationSummary 用于对话列表和详情。
- window.py 描述用户可浏览和命名的窗口。Window 是单个窗口及改名结果，
  WindowPage 是按窗口序号排列的一页窗口。WindowUsage 记录完整回合的用量，供压缩策略判断交接时机。
  WindowSealedEvent 携带已封存窗口的登记事实 SealedWindowFacts，供记忆模块消费并确认。
- message.py 处理消息提交、历史查询和取消回复。MessageCommand 与 AcceptedMessage
  是提交命令和保存回执，ConversationMessage、MessageRecord 与 MessagePage 是单条和分页消息视图，
  ReplyStatus 与 ReplyStatusView 描述当前回复，CancelReplyResult 表示取消结果。
- event.py 描述已发生的变化。ConversationEventKind 标识事件种类，
  ConversationEvent 是补读与实时订阅共用的事件。SSE 帧由应用层组装。
- seal.py 描述手动封存。SealTarget 指定封存窗口或整条对话，SealState 表示进度，
  SealRequest 用于受理、重放和查询，CancelSealResult 表示本次取消封存的结果。
- context.py 提供生成一次回复所需的材料。ContextMessage 是单条上下文消息，
  ConversationContext 区分已完成的历史和当前输入，并提供前驱窗口标识。
- window_source.py 提供截至冻结点的完整原文。SourceMessage 和 TurnSource
  描述消息与完整回合，InheritedSource 描述继承材料，WindowSource 汇总整个窗口。

如何决定是否新建文件

优先复用现有类型。新类型与已有主题共享业务规则、通常一起变更时，放入对应文件。
例如新增消息编辑回执放入 message.py，编辑后供订阅者补读的事件归 event.py。
若出现能独立命名和维护的新概念，例如有独立创建、撤销和查询规则的对话分享链接，
可新建 sharing.py，集中放置相关契约。单个新接口或新类不要求单独建文件。

仅在模块内部使用的游标编解码、窗口标题校验和任务状态留在 features/conversation/domain。
新增公开类型时同步更新上面的清单、下方导入和 __all__。调用方统一从
contracts.conversation 导入，不依赖具体文件名。
"""

from .context import ContextMessage, ConversationContext
from .event import ConversationEvent, ConversationEventKind
from .message import (
    AcceptedMessage,
    CancelReplyResult,
    ConversationMessage,
    MessageCommand,
    MessagePage,
    MessageRecord,
    ReplyStatus,
    ReplyStatusView,
)
from .overview import Conversation, ConversationSummary, OpenConversationResult
from .seal import CancelSealResult, SealRequest, SealState, SealTarget
from .window import SealedWindowFacts, WindowSealedEvent, WindowPage, WindowUsage, Window
from .window_source import InheritedSource, SourceMessage, TurnSource, WindowSource

__all__ = [
    "WindowSource",
    "InheritedSource",
    "SourceMessage",
    "TurnSource",
    "AcceptedMessage",
    "CancelReplyResult",
    "ReplyStatus",
    "ReplyStatusView",
    "CancelSealResult",
    "ContextMessage",
    "Conversation",
    "ConversationContext",
    "ConversationEvent",
    "ConversationEventKind",
    "ConversationMessage",
    "ConversationSummary",
    "MessageCommand",
    "MessagePage",
    "MessageRecord",
    "OpenConversationResult",
    "SealRequest",
    "SealState",
    "SealTarget",
    "SealedWindowFacts",
    "WindowSealedEvent",
    "WindowPage",
    "WindowUsage",
    "Window",
]
