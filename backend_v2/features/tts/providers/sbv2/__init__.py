"""本地 Style-Bert-VITS2 语音合成引擎适配器子包。

对外导出 `StyleBertVits2Synthesizer`，供 `features/tts/providers/` 与 `runtime.py` 装配使用。
"""

from .adapter import StyleBertVits2Synthesizer

__all__ = ["StyleBertVits2Synthesizer"]
