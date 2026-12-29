"""导出语音合成（TTS）模块的数据库迁移入口。

由 `features/tts/__init__.py` 与应用装配层调用，用于在启动阶段建立音色档案与音频缓存表。
"""

from .module_db_schema import TTS_SCHEMA, migrate

__all__ = ["TTS_SCHEMA", "migrate"]
