"""应用日志输出和持久化入口。"""

from .setup import configure_logging
from .loghandler import persist_logs
from .trace import LogStage, Trace

__all__ = ["LogStage", "Trace", "configure_logging", "persist_logs"]
