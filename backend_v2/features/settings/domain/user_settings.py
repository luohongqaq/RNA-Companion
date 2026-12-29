"""将一份用户偏好解析为各业务的设置对象。

SettingsService 在启动和保存前使用同一入口。这里只生成装配参数，
各业务 Config 的范围校验和新旧运行时切换由应用层负责。
"""

from dataclasses import dataclass

from contracts.settings import SettingsPlan, UserSettingsSnapshot
from shared.errors import InvalidInputError

from .compaction_settings import CompactionSettings
from .memory_settings import MemorySettings
from .model_settings import ModelSettings
from .recall_settings import RecallSettings
from .reply_settings import ConversationSettings, ReplySettings
from .tts_settings import TtsSettings


@dataclass(frozen=True, kw_only=True)
class UserSettings:
    """一次提交中所有用途的模型和各业务显式设置的参数。"""

    models: ModelSettings
    reply: ReplySettings
    conversation: ConversationSettings
    memory: MemorySettings
    recall: RecallSettings
    compaction: CompactionSettings
    tts: TtsSettings

    @staticmethod
    def editable_fields() -> dict[str, tuple[str, ...]]:
        """列出可从启动配置读取默认值的表单字段。"""
        return {
            "reply": ReplySettings.editable_fields(),
            "conversation": ConversationSettings.editable_fields(),
            "memory": MemorySettings.editable_fields(),
            "recall": RecallSettings.editable_fields(),
            "compaction": CompactionSettings.editable_fields(),
            "tts": TtsSettings.editable_fields(),
        }

    @classmethod
    def from_preferences(cls, preferences: UserSettingsSnapshot) -> "UserSettings":
        """按表单前缀分组，在构造对象前拒绝未知字段及混入普通参数的密钥。"""
        groups = {group: {} for group in cls.editable_fields()}
        for key, value in preferences.values.items():
            group, _, name = key.partition(".")
            if group not in groups:
                raise InvalidInputError("包含不支持的设置项")
            groups[group][name] = value

        return cls(
            models=ModelSettings.from_preferences(preferences),
            reply=ReplySettings.from_values(groups["reply"]),
            conversation=ConversationSettings.from_values(groups["conversation"]),
            memory=MemorySettings.from_values(groups["memory"], vector=preferences.vector),
            recall=RecallSettings.from_values(groups["recall"]),
            compaction=CompactionSettings.from_values(groups["compaction"]),
            tts=TtsSettings.from_values(groups["tts"], voice_key=preferences.voice_key),
        )

    def to_plan(self) -> SettingsPlan:
        """按运行时配置的归属生成独立覆盖值，不修改原表单或正在运行的配置。"""
        return SettingsPlan(
            fields=self.editable_fields(),
            changes={
                "reply": self.reply.to_overrides(self.models.reply),
                "conversation": self.conversation.to_overrides(),
                "memory": self.memory.to_overrides(self.models),
                "recall": self.recall.to_overrides(),
                "compaction": self.compaction.to_overrides(self.models.compaction),
                "tts": self.tts.to_overrides(),
            },
            reply=self.models.reply,
            chat_only=self.models.chat_only,
            recall_enabled=self.recall.enabled,
            search=self.models.search,
            summary=self.models.summary,
        )
