"""管理语音合成总开关、本地引擎地址与文本清洗选项。

音色档案由语音模块单独保存。云端密钥不进入设置页的参数列表。
"""

from dataclasses import dataclass, field

from contracts.settings import UNSET, ModelSettingsUpdate, Unset
from shared.errors import InvalidInputError

from .parameter_settings import ParameterSettings


@dataclass(frozen=True, kw_only=True)
class TtsSettings(ParameterSettings):
    """全局语音选项与独立密钥，密钥不参与可编辑字段枚举和调试输出。"""

    enabled: bool | Unset = UNSET
    strip_parenthetical: bool | Unset = UNSET
    max_text_length: int | Unset = UNSET
    gpt_sovits_base_url: str | Unset = UNSET
    sbv2_base_url: str | Unset = UNSET
    voice_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """检查语音表单类型，地址和密钥沿用已有连接校验。"""
        for value in (self.enabled, self.strip_parenthetical):
            if value is not UNSET and type(value) is not bool:
                raise InvalidInputError("语音开关必须为布尔值")
        if self.max_text_length is not UNSET and type(self.max_text_length) is not int:
            raise InvalidInputError("语音文本长度必须是整数")
        for address in (self.gpt_sovits_base_url, self.sbv2_base_url):
            if address is UNSET:
                continue
            if not isinstance(address, str):
                raise InvalidInputError("请输入本地语音服务地址")
            ModelSettingsUpdate("voice", base_url=address)
        if self.voice_key:
            ModelSettingsUpdate("voice", api_key=self.voice_key)

    def to_overrides(self) -> dict:
        """仅在用户设置独立密钥时覆盖环境密钥。"""
        changes = self._parameters()
        if self.voice_key:
            changes["qwen_api_key"] = self.voice_key
        return changes
