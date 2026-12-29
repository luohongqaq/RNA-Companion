"""定义语音合成引擎枚举与运行状态契约。

路由层、配置装配和音色档案共用这些类型来标识语音引擎及其可用状态。
新增本地或云端引擎时，只需在此追加枚举值并注册对应适配器。
"""

from dataclasses import dataclass
from enum import StrEnum


class TtsProvider(StrEnum):
    """已支持的语音合成引擎标识。"""

    GPT_SOVITS = "gpt_sovits"
    STYLE_BERT_VITS2 = "style_bert_vits2"
    QWEN_CLOUD = "qwen_cloud"
    STUB = "stub"


@dataclass(frozen=True, slots=True)
class TtsProviderInfo:
    """单个语音合成引擎的公开状态视图。

    Attributes:
        provider: 引擎枚举标识。
        display_name: 面向界面的引擎名称。
        is_local: 是否为本机部署引擎（False 表示云端引擎）。
        available: 当前引擎是否已在运行时注册且可用。
        detail: 可选的附加状态说明（如连接地址或不可用原因）。
    """

    provider: TtsProvider
    display_name: str
    is_local: bool
    available: bool
    detail: str = ""
