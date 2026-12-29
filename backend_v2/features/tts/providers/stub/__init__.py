"""静音占位语音合成引擎适配器子包。

对外导出 `StubTtsSynthesizer`，用于自动化测试与无 GPU 开发联调。
"""

from .adapter import StubTtsSynthesizer

__all__ = ["StubTtsSynthesizer"]
