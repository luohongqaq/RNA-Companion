"""定义阿里云百炼云端 Qwen3-TTS 语音引擎的角色音色专属配置契约。

默认采用 `qwen3-tts-instruct-flash` 模型与 `Chelsie`（千雪）音色，支持按回复表情
动态解析自然语言语气指令，并负责组装百炼原生多模态生成接口的 JSON 请求体。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping


def _require_non_empty(value: str, label: str) -> str:
    """校验必填字符串非空并返回去首尾空白后的值。"""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label}不能为空。")
    return cleaned


@dataclass(frozen=True, slots=True)
class QwenCloudVoiceConfig:
    """阿里云百炼云端 Qwen3-TTS 的角色音色专属参数。

    默认采用百炼新一代 `qwen-audio-3.1-tts-flash` 模型与 `longanhuan_v3.1` 音色，
    使新建档案时传入空字典即可开箱获得自然流畅的中文发声；同时也兼容 `qwen3-tts-flash`
    等上一代模型，按模型前缀自动路由到对应的百炼原生端点。

    Attributes:
        model: 百炼语音合成模型名，默认 `qwen-audio-3.1-tts-flash`。
        voice: 系统音色名称，默认 `longanhuan_v3.1`。
        language_type: 合成语种提示（如 `Chinese`、`Japanese`、`English`、`Auto`），默认 `Chinese`。
        default_instructions: 未命中表情映射时的默认自然语言语气指令；None 表示不额外附加指令。
        emotion_instructions: 角色回复表情名到自然语言语气指令的映射。
        optimize_instructions: 是否开启百炼服务端对语气指令的语义润色，默认 True。
    """

    model: str = "qwen-audio-3.1-tts-flash"
    voice: str = "longanhuan_v3.1"
    language_type: str = "Chinese"
    default_instructions: str | None = None
    emotion_instructions: Mapping[str, str] = field(default_factory=dict)
    optimize_instructions: bool = True

    def __post_init__(self) -> None:
        """校验模型名、音色名、语种并规范化情绪语气指令映射。"""
        object.__setattr__(self, "model", _require_non_empty(self.model, "Qwen 云端模型名"))
        object.__setattr__(self, "voice", _require_non_empty(self.voice, "Qwen 云端音色名"))
        object.__setattr__(self, "language_type", _require_non_empty(self.language_type, "Qwen 云端语种"))

        default_inst = (
            self.default_instructions.strip()
            if isinstance(self.default_instructions, str)
            else None
        )
        object.__setattr__(self, "default_instructions", default_inst or None)

        normalized_instructions: dict[str, str] = {}
        for emotion_name, instruction_text in self.emotion_instructions.items():
            cleaned_emotion = _require_non_empty(str(emotion_name), "情绪名称").lower()
            normalized_instructions[cleaned_emotion] = _require_non_empty(
                str(instruction_text), "情绪语气指令",
            )
        object.__setattr__(
            self,
            "emotion_instructions",
            MappingProxyType(normalized_instructions),
        )

    @property
    def uses_speech_synthesizer_endpoint(self) -> bool:
        """判断当前模型是否走百炼 `SpeechSynthesizer` 端点（`qwen-audio-3.1-*` 系列）。"""
        return self.model.lower().startswith("qwen-audio-3.1-")

    @property
    def supports_instructions(self) -> bool:
        """判断当前所选百炼模型是否支持自然语言 `instructions` 参数。"""
        return self.uses_speech_synthesizer_endpoint or "instruct" in self.model.lower()

    def resolve_instructions(self, emotion: str | None) -> str | None:
        """按回复表情解析语气指令，未命中时回退到默认语气指令。"""
        if emotion is not None:
            matched = self.emotion_instructions.get(emotion.strip().lower())
            if matched is not None:
                return matched
        return self.default_instructions

    def build_tts_payload(
        self,
        *,
        text: str,
        emotion: str | None = None,
    ) -> dict[str, Any]:
        """组装发送给百炼 `multimodal-generation/generation` 的 JSON 请求体。

        仅当模型支持指令控制且解析出非空语气指令时才附带 `instructions` 与
        `optimize_instructions`，避免标准 `qwen3-tts-flash` 模型因多余参数报错。
        """
        input_payload: dict[str, Any] = {
            "text": text,
            "voice": self.voice,
            "language_type": self.language_type,
        }
        if self.supports_instructions:
            instructions = self.resolve_instructions(emotion)
            if instructions is not None:
                input_payload["instructions"] = instructions
                input_payload["optimize_instructions"] = self.optimize_instructions
        return {
            "model": self.model,
            "input": input_payload,
        }

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的引擎专属配置字典。"""
        return {
            "model": self.model,
            "voice": self.voice,
            "language_type": self.language_type,
            "default_instructions": self.default_instructions,
            "emotion_instructions": dict(sorted(self.emotion_instructions.items())),
            "optimize_instructions": self.optimize_instructions,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> QwenCloudVoiceConfig:
        """从持久化字典还原云端 Qwen-TTS 音色配置。"""
        raw_instructions = payload.get("emotion_instructions") or {}
        if not isinstance(raw_instructions, Mapping):
            raise ValueError("emotion_instructions 必须是对象映射。")
        return cls(
            model=str(payload.get("model", "qwen-audio-3.1-tts-flash")),
            voice=str(payload.get("voice", "longanhuan_v3.1")),
            language_type=str(payload.get("language_type", "Chinese")),
            default_instructions=payload.get("default_instructions"),
            emotion_instructions={str(k): str(v) for k, v in raw_instructions.items()},
            optimize_instructions=bool(payload.get("optimize_instructions", True)),
        )
