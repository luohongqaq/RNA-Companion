"""提供窗口交接服务及压缩任务的装配和迁移入口。

容器通过包根装配压缩服务和任务运行时。对话模块提供窗口原文和用量，
通过 contracts.context_compaction 读取进度。任务、策略和摘要快照留在模块内部。
"""

from .config import CompactionConfig
from .runtime import build_context_compaction_runtime
from .script.module_db_schema import migrate
from .service import ContextCompactionService


__all__ = ["CompactionConfig", "ContextCompactionService", "build_context_compaction_runtime", "migrate"]
