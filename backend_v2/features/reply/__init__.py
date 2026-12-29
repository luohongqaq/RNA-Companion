"""提供回复服务、生成器端口和运行时构建入口。

对话执行器使用 ReplyService，应用通过 build_reply_runtime 装配生成器。
请求与候选结果从 contracts.reply 导入，冻结输入、模型响应和分段预算留在模块内部。
"""

from .config import ReplyConfig
from .input_processor import ReplyInputProcessor
from .writer import ReplyWriter
from .runtime import build_reply_runtime
from .service import ReplyService


__all__ = [
    "ReplyConfig",
    "ReplyInputProcessor",
    "ReplyWriter",
    "ReplyService",
    "build_reply_runtime",
]
