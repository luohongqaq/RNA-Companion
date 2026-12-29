"""整理聊天回复与单回合输入设置。

回复服务使用模型名称和生成参数，网关地址与密钥由应用装配为共用连接。
"""

from dataclasses import dataclass

from contracts.settings import UNSET, ModelConnectionSettings, Unset

from .parameter_settings import ParameterSettings


@dataclass(frozen=True, kw_only=True)
class ReplySettings(ParameterSettings):
    """保存回复生成选项，连接信息由共用模型客户端读取。"""

    temperature: float | None | Unset = UNSET
    max_output_tokens: int | None | Unset = UNSET
    reasoning_effort: str | None | Unset = UNSET

    def to_overrides(self, profile: ModelConnectionSettings | None = None) -> dict:
        """将所选模型名称与本次生成参数交给回复配置。"""
        changes = self._parameters()
        if profile:
            changes["model"] = profile.model
        return changes


@dataclass(frozen=True, kw_only=True)
class ConversationSettings(ParameterSettings):
    """单回合输入上限由对话模块在保存消息时使用。"""

    turn_input_limit: int | Unset = UNSET

    def to_overrides(self) -> dict:
        """生成独立的对话配置覆盖值。"""
        return self._parameters()
