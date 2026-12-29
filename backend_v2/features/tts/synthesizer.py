"""声明可替换的语音合成引擎端口。

`SpeechService` 通过本抽象基类按引擎标识路由调用，不感知本地 GPT-SoVITS 的
权重切换协议或未来云端引擎的鉴权细节。新增语音引擎时，只需实现本接口并在
`features/tts/runtime.py` 中注册。
"""

from abc import ABC, abstractmethod
from collections.abc import Callable

from contracts.tts import TtsProvider

from .domain.synthesis import SynthesisRequest, SynthesizedAudio

# 采样率和单声道、有符号小端 PCM16 数据。
PcmListener = Callable[[int, bytes], None]


class TtsSynthesizer(ABC):
    """统一语音合成引擎端口。"""

    @property
    @abstractmethod
    def provider(self) -> TtsProvider:
        """返回当前适配器对应的语音引擎枚举。"""

    @property
    @abstractmethod
    def display_name(self) -> str:
        """返回面向界面展示的引擎名称。"""

    @property
    @abstractmethod
    def is_local(self) -> bool:
        """标识该引擎是否为本机部署（False 表示云端服务）。"""

    @abstractmethod
    async def synthesize(self, request: SynthesisRequest) -> SynthesizedAudio:
        """将已清洗的口语文本合成为原始音频字节。"""

    async def synthesize_stream(
        self, request: SynthesisRequest, on_pcm: PcmListener | None,
    ) -> SynthesizedAudio:
        """合成期间可推送音频片段，未实现流式的引擎直接返回完整音频。"""
        return await self.synthesize(request)

    @abstractmethod
    async def health_check(self) -> bool:
        """探测引擎当前是否可达可用，不向上抛网络异常。"""
