"""汇总语音合成模块的各引擎适配器实现与共用 HTTP 基类。

按引擎各自独立成子包（`gptsovits`、`sbv2`、`qwen_cloud`、`stub`），每个引擎
只维护自己的外部协议与参数转换；根目录 `SpeechService` 只依赖 `synthesizer.py`
端口，由 `runtime.py` 从本包装配具体引擎实例。
"""

from .base import HttpTtsSynthesizer
from .gptsovits import GptSovitsSynthesizer
from .qwen_cloud import QwenCloudSynthesizer
from .sbv2 import StyleBertVits2Synthesizer
from .stub import StubTtsSynthesizer

__all__ = [
    "GptSovitsSynthesizer",
    "HttpTtsSynthesizer",
    "QwenCloudSynthesizer",
    "StubTtsSynthesizer",
    "StyleBertVits2Synthesizer",
]
