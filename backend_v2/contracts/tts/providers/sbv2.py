"""定义本地 Style-Bert-VITS2 (`server_fastapi.py`) 语音引擎的角色音色专属配置契约。

封装模型目录名、说话人、风格映射与声学参数，并提供将统一语速换算为 SBV2
`length` 参数并组装 `POST /voice` 查询参数的方法。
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
class StyleBertVits2VoiceConfig:
    """本地 Style-Bert-VITS2 (`server_fastapi.py`) 的角色音色专属参数。

    Attributes:
        model_name: `model_assets` 下的模型目录名（如 `kizuna`）。
        speaker_name: 说话人名称；为空时默认使用模型 0 号说话人。
        language: 文本语言代码（`JP` / `ZH` / `EN`），默认 `JP`。
        default_style: 未命中情绪映射时回退使用的默认风格名，默认 `Neutral`。
        emotion_styles: 角色回复表情名到 SBV2 风格名（`style2id` 键名）的映射。
        style_weight: 风格强度，默认 1.0。
        sdp_ratio: SDP/DP 混合比例（0~1），越高抑扬起伏越大，默认 0.2。
        noise: 采样噪声比例，默认 0.6。
        noisew: SDP 噪声比例，默认 0.8。
        auto_split: 是否按换行分段合成，默认 True。
        split_interval: 分段拼接静音间隔（秒），默认 0.5。
        reference_audio_path: 可选通过外部参考音频指定风格的路径。
    """

    model_name: str
    speaker_name: str | None = None
    language: str = "JP"
    default_style: str = "Neutral"
    emotion_styles: Mapping[str, str] = field(default_factory=dict)
    style_weight: float = 1.0
    sdp_ratio: float = 0.2
    noise: float = 0.6
    noisew: float = 0.8
    auto_split: bool = True
    split_interval: float = 0.5
    reference_audio_path: str | None = None

    def __post_init__(self) -> None:
        """校验模型名、语言、风格映射与数值范围。"""
        object.__setattr__(self, "model_name", _require_non_empty(self.model_name, "SBV2 模型名称"))
        speaker = self.speaker_name.strip() if isinstance(self.speaker_name, str) else None
        object.__setattr__(self, "speaker_name", speaker or None)

        language = _require_non_empty(self.language, "SBV2 语言代码").upper()
        if language not in {"JP", "ZH", "EN"}:
            raise ValueError(f"不支持的 Style-Bert-VITS2 语言代码：{language}")
        object.__setattr__(self, "language", language)
        object.__setattr__(self, "default_style", _require_non_empty(self.default_style, "SBV2 默认风格"))

        if not 0.0 <= self.sdp_ratio <= 1.0:
            raise ValueError("sdp_ratio 必须在 [0, 1] 范围内。")
        if self.noise < 0.0 or self.noisew < 0.0:
            raise ValueError("noise 与 noisew 不能为负数。")
        if self.split_interval < 0.0:
            raise ValueError("split_interval 不能为负数。")

        ref_path = self.reference_audio_path.strip() if isinstance(self.reference_audio_path, str) else None
        object.__setattr__(self, "reference_audio_path", ref_path or None)

        normalized_styles: dict[str, str] = {}
        for emotion_name, style_name in self.emotion_styles.items():
            cleaned_emotion = _require_non_empty(str(emotion_name), "情绪名称").lower()
            normalized_styles[cleaned_emotion] = _require_non_empty(str(style_name), "SBV2 风格名称")
        object.__setattr__(self, "emotion_styles", MappingProxyType(normalized_styles))

    def resolve_style(self, emotion: str | None) -> str:
        """按回复表情解析 SBV2 风格名，未配置时回退到默认风格。"""
        if emotion is not None:
            matched = self.emotion_styles.get(emotion.strip().lower())
            if matched is not None:
                return matched
        return self.default_style

    def build_voice_params(
        self,
        *,
        text: str,
        speed: float = 1.0,
        emotion: str | None = None,
    ) -> dict[str, Any]:
        """组装发送给本地 SBV2 `POST /voice` 的查询参数字典。

        SBV2 的 `length` 参数表示时长倍率（越大越慢），因此按 `1.0 / speed` 换算。
        """
        params: dict[str, Any] = {
            "text": text,
            "model_name": self.model_name,
            "language": self.language,
            "style": self.resolve_style(emotion),
            "style_weight": self.style_weight,
            "sdp_ratio": self.sdp_ratio,
            "noise": self.noise,
            "noisew": self.noisew,
            "length": round(1.0 / speed, 4),
            "auto_split": self.auto_split,
            "split_interval": self.split_interval,
        }
        if self.speaker_name is not None:
            params["speaker_name"] = self.speaker_name
        if self.reference_audio_path is not None:
            params["reference_audio_path"] = self.reference_audio_path
        return params

    def to_dict(self) -> dict[str, Any]:
        """序列化为可持久化的引擎专属配置字典。"""
        return {
            "model_name": self.model_name,
            "speaker_name": self.speaker_name,
            "language": self.language,
            "default_style": self.default_style,
            "emotion_styles": dict(sorted(self.emotion_styles.items())),
            "style_weight": self.style_weight,
            "sdp_ratio": self.sdp_ratio,
            "noise": self.noise,
            "noisew": self.noisew,
            "auto_split": self.auto_split,
            "split_interval": self.split_interval,
            "reference_audio_path": self.reference_audio_path,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> StyleBertVits2VoiceConfig:
        """从持久化字典还原 Style-Bert-VITS2 音色配置。"""
        raw_styles = payload.get("emotion_styles") or {}
        if not isinstance(raw_styles, Mapping):
            raise ValueError("emotion_styles 必须是对象映射。")
        return cls(
            model_name=str(payload.get("model_name", "")),
            speaker_name=payload.get("speaker_name"),
            language=str(payload.get("language", "JP")),
            default_style=str(payload.get("default_style", "Neutral")),
            emotion_styles={str(k): str(v) for k, v in raw_styles.items()},
            style_weight=float(payload.get("style_weight", 1.0)),
            sdp_ratio=float(payload.get("sdp_ratio", 0.2)),
            noise=float(payload.get("noise", 0.6)),
            noisew=float(payload.get("noisew", 0.8)),
            auto_split=bool(payload.get("auto_split", True)),
            split_interval=float(payload.get("split_interval", 0.5)),
            reference_audio_path=payload.get("reference_audio_path"),
        )
