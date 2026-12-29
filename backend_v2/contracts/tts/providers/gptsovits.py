"""定义本地 GPT-SoVITS (`api_v2.py`) 语音引擎的角色音色专属配置契约。

封装参考音频、情绪参考映射、权重路径与采样参数，并提供直接组装 `POST /tts`
请求体的方法。本模块仅包含公开数据契约与纯校验规则，不依赖任何 HTTP 客户端。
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
class GptSovitsReferenceAudio:
    """GPT-SoVITS 单条参考音频及其对应提示文本。

    Attributes:
        ref_audio_path: 本机参考音频路径（供 `api_v2.py` 直接读取）。
        prompt_text: 参考音频对应的逐字文本。
        prompt_lang: 参考音频语种代码（如 `zh`、`ja`、`en`、`all_zh`）。
    """

    ref_audio_path: str
    prompt_text: str
    prompt_lang: str = "zh"

    def __post_init__(self) -> None:
        """校验参考音频路径、提示文本和语种均非空。"""
        object.__setattr__(self, "ref_audio_path", _require_non_empty(self.ref_audio_path, "参考音频路径"))
        object.__setattr__(self, "prompt_text", _require_non_empty(self.prompt_text, "参考音频文本"))
        object.__setattr__(self, "prompt_lang", _require_non_empty(self.prompt_lang, "参考音频语种"))

    def to_dict(self) -> dict[str, str]:
        """序列化为可持久化的字典。"""
        return {
            "ref_audio_path": self.ref_audio_path,
            "prompt_text": self.prompt_text,
            "prompt_lang": self.prompt_lang,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> GptSovitsReferenceAudio:
        """从持久化字典还原参考音频配置。"""
        return cls(
            ref_audio_path=str(payload.get("ref_audio_path", "")),
            prompt_text=str(payload.get("prompt_text", "")),
            prompt_lang=str(payload.get("prompt_lang", "zh")),
        )


@dataclass(frozen=True, slots=True)
class GptSovitsVoiceConfig:
    """本地 GPT-SoVITS (`api_v2.py`) 的角色音色专属参数。

    Attributes:
        default_reference: 默认参考音频（未命中情绪映射时回退使用）。
        text_lang: 待合成回复文本的默认语种代码（如 `zh`、`auto`）。
        gpt_weights_path: 可选 GPT 权重路径；非空时合成前按需切换。
        sovits_weights_path: 可选 SoVITS 权重路径；非空时合成前按需切换。
        emotion_refs: 角色表情名称到专属参考音频的映射（例如 `happy` -> 开心参考音频）。
        text_split_method: `api_v2.py` 内部切句策略，默认 `cut5`。
        audio_format: 期望返回的音频封装格式（`wav` / `ogg` / `aac`），默认 `wav`。
        top_k: 采样 top_k 参数，默认 15。
        top_p: 采样 top_p 参数，默认 1.0。
        temperature: 采样温度，默认 1.0。
        fragment_interval: 内部切句拼接静音间隔（秒），默认 0.3。
        seed: 固定随机种子；-1 表示每次随机。
    """

    default_reference: GptSovitsReferenceAudio
    text_lang: str = "zh"
    gpt_weights_path: str | None = None
    sovits_weights_path: str | None = None
    emotion_refs: Mapping[str, GptSovitsReferenceAudio] = field(default_factory=dict)
    text_split_method: str = "cut5"
    audio_format: str = "wav"
    top_k: int = 15
    top_p: float = 1.0
    temperature: float = 1.0
    fragment_interval: float = 0.3
    seed: int = -1

    def __post_init__(self) -> None:
        """规范化权重路径、情绪映射表并校验数值范围。"""
        object.__setattr__(self, "text_lang", _require_non_empty(self.text_lang, "合成文本语种"))
        object.__setattr__(self, "text_split_method", _require_non_empty(self.text_split_method, "切句策略"))
        audio_format = _require_non_empty(self.audio_format, "音频格式").lower()
        if audio_format not in {"wav", "ogg", "aac"}:
            raise ValueError(f"不支持的 GPT-SoVITS 音频格式：{audio_format}")
        object.__setattr__(self, "audio_format", audio_format)

        gpt_path = self.gpt_weights_path.strip() if isinstance(self.gpt_weights_path, str) else None
        sovits_path = self.sovits_weights_path.strip() if isinstance(self.sovits_weights_path, str) else None
        object.__setattr__(self, "gpt_weights_path", gpt_path or None)
        object.__setattr__(self, "sovits_weights_path", sovits_path or None)

        if self.top_k < 1:
            raise ValueError("top_k 必须为正整数。")
        if not 0.0 < self.top_p <= 1.0:
            raise ValueError("top_p 必须在 (0, 1] 范围内。")
        if self.temperature <= 0.0:
            raise ValueError("temperature 必须大于 0。")
        if self.fragment_interval < 0.0:
            raise ValueError("fragment_interval 不能为负数。")

        normalized_emotions: dict[str, GptSovitsReferenceAudio] = {}
        for emotion_name, reference in self.emotion_refs.items():
            cleaned_emotion = _require_non_empty(str(emotion_name), "情绪名称").lower()
            normalized_emotions[cleaned_emotion] = reference
        object.__setattr__(self, "emotion_refs", MappingProxyType(normalized_emotions))

    def resolve_reference(self, emotion: str | None) -> GptSovitsReferenceAudio:
        """按回复表情解析对应参考音频，未配置时回退到默认参考音频。

        Args:
            emotion: 角色回复携带的表情名称，可为 None。

        Returns:
            本次合成实际使用的参考音频。
        """
        if emotion is not None:
            matched = self.emotion_refs.get(emotion.strip().lower())
            if matched is not None:
                return matched
        return self.default_reference

    def build_tts_payload(
        self,
        *,
        text: str,
        speed_factor: float = 1.0,
        emotion: str | None = None,
    ) -> dict[str, Any]:
        """组装发送给本地 GPT-SoVITS `POST /tts` 的请求体字典。

        Args:
            text: 经口语预处理后的待朗读文本。
            speed_factor: 语速倍率。
            emotion: 可选角色回复表情，用于自动匹配情绪参考音频。

        Returns:
            符合 `api_v2.py` 协议的 JSON 请求体字典。
        """
        reference = self.resolve_reference(emotion)
        return {
            "text": text,
            "text_lang": self.text_lang,
            "ref_audio_path": reference.ref_audio_path,
            "prompt_text": reference.prompt_text,
            "prompt_lang": reference.prompt_lang,
            "top_k": self.top_k,
            "top_p": self.top_p,
            "temperature": self.temperature,
            "text_split_method": self.text_split_method,
            "speed_factor": speed_factor,
            "fragment_interval": self.fragment_interval,
            "seed": self.seed,
            "media_type": self.audio_format,
            # 2 为动态分块，长句不必等到句末才开始播放。
            "streaming_mode": 2 if self.audio_format == "wav" else False,
        }

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的引擎专属配置字典。"""
        return {
            "default_reference": self.default_reference.to_dict(),
            "text_lang": self.text_lang,
            "gpt_weights_path": self.gpt_weights_path,
            "sovits_weights_path": self.sovits_weights_path,
            "emotion_refs": {
                key: ref.to_dict() for key, ref in sorted(self.emotion_refs.items())
            },
            "text_split_method": self.text_split_method,
            "audio_format": self.audio_format,
            "top_k": self.top_k,
            "top_p": self.top_p,
            "temperature": self.temperature,
            "fragment_interval": self.fragment_interval,
            "seed": self.seed,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> GptSovitsVoiceConfig:
        """从持久化字典还原 GPT-SoVITS 音色配置。"""
        raw_default = payload.get("default_reference")
        if not isinstance(raw_default, Mapping):
            raise ValueError("GPT-SoVITS 音色配置缺少 default_reference。")
        raw_emotions = payload.get("emotion_refs") or {}
        if not isinstance(raw_emotions, Mapping):
            raise ValueError("emotion_refs 必须是对象映射。")
        return cls(
            default_reference=GptSovitsReferenceAudio.from_dict(raw_default),
            text_lang=str(payload.get("text_lang", "zh")),
            gpt_weights_path=payload.get("gpt_weights_path"),
            sovits_weights_path=payload.get("sovits_weights_path"),
            emotion_refs={
                str(key): GptSovitsReferenceAudio.from_dict(value)
                for key, value in raw_emotions.items()
            },
            text_split_method=str(payload.get("text_split_method", "cut5")),
            audio_format=str(payload.get("audio_format", "wav")),
            top_k=int(payload.get("top_k", 15)),
            top_p=float(payload.get("top_p", 1.0)),
            temperature=float(payload.get("temperature", 1.0)),
            fragment_interval=float(payload.get("fragment_interval", 0.3)),
            seed=int(payload.get("seed", -1)),
        )
