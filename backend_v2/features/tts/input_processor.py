"""将角色回复台词整理为适合语音合成引擎朗读的纯口语文本。

由 `SpeechService` 在计算缓存键与调用语音引擎之前使用。角色回复本身为纯文本台词，
此处只做最小且无副作用的口语预处理：清理偶尔出现的 Emoji、按配置决定是否保留
括号独白、规范化空白与判空跳过，以及超长文本句末截断。
"""

from __future__ import annotations

import re

import emoji

# 可选去除的括号旁白（支持中文全角括号与英文圆括号，仅匹配单行非嵌套内容）。
_PARENTHETICAL_PATTERN = re.compile(r"[（(][^（）()\n]+[）)]")
# 连续空白字符与多余换行规范化。
_HORIZONTAL_SPACE_PATTERN = re.compile(r"[ \t\u3000]+")
_MULTI_NEWLINE_PATTERN = re.compile(r"\n{2,}")
# 至少包含一个中/日/韩文字、英文字母或数字，避免把纯标点送去合成。
_SPEAKABLE_CHAR_PATTERN = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7afA-Za-z0-9]")
# 截断超长文本时优先回退到的句末标点集合。
_SENTENCE_END_CHARS = frozenset("。！？!?；;.\n")


class TtsInputProcessor:
    """将角色回复原始台词整理为语音合成输入的处理器。

    Attributes:
        strip_parenthetical: 是否去除括号内的动作或旁白，默认 False（保留独白）。
        max_text_length: 允许送入语音引擎的最大字符数，超出时尽量在句末标点处截断。
    """

    def __init__(
        self,
        *,
        strip_parenthetical: bool = False,
        max_text_length: int = 2000,
    ) -> None:
        """初始化语音输入处理器。

        Args:
            strip_parenthetical: 是否剔除括号包裹内容，默认 False。
            max_text_length: 单次朗读文本最大长度，必须大于 0。
        """
        if max_text_length <= 0:
            raise ValueError("max_text_length 必须大于 0。")
        self._strip_parenthetical = strip_parenthetical
        self._max_text_length = max_text_length

    @property
    def strip_parenthetical(self) -> bool:
        """当前是否启用了去除括号旁白。"""
        return self._strip_parenthetical

    @property
    def max_text_length(self) -> int:
        """当前允许的最大口语文本字符数。"""
        return self._max_text_length

    def prepare_speech_text(self, raw_text: str) -> str | None:
        """清洗台词正文并返回适合朗读的纯口语文本。

        Args:
            raw_text: 角色回复原始台词文本。

        Returns:
            清洗并截断后的口语文本；若不存在可朗读文字则返回 None。
        """
        if not raw_text or not raw_text.strip():
            return None

        # 1. 统一换行并去除偶尔出现的 Unicode Emoji，防止本地引擎念出乱码或切句异常。
        cleaned_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
        cleaned_text = emoji.replace_emoji(cleaned_text, replace="")

        # 2. 仅在明确开启开关时去除括号旁白；默认保留括号内的角色独白。
        if self._strip_parenthetical:
            cleaned_text = _PARENTHETICAL_PATTERN.sub("", cleaned_text)

        # 3. 规范化空白与多余空行，保证送入引擎的文本紧凑自然。
        normalized_lines = [
            _HORIZONTAL_SPACE_PATTERN.sub(" ", line).strip()
            for line in cleaned_text.split("\n")
        ]
        cleaned_text = "\n".join(line for line in normalized_lines if line)
        cleaned_text = _MULTI_NEWLINE_PATTERN.sub("\n", cleaned_text).strip()

        # 4. 若清洗后只剩标点或空白，不再调用语音引擎。
        if not _SPEAKABLE_CHAR_PATTERN.search(cleaned_text):
            return None

        # 5. 超长文本按上限截断，尽量在句末标点处收尾。
        if len(cleaned_text) > self._max_text_length:
            cleaned_text = self._truncate_at_sentence_boundary(cleaned_text)
            if not _SPEAKABLE_CHAR_PATTERN.search(cleaned_text):
                return None

        return cleaned_text

    def _truncate_at_sentence_boundary(self, text: str) -> str:
        """将超长文本截断至上限以内，优先保留到最后一个完整句末标点。"""
        candidate = text[: self._max_text_length]
        # 只在后半段寻找句末标点，避免因为第一句很短就过度截断正文。
        min_boundary_index = self._max_text_length // 2
        for index in range(len(candidate) - 1, min_boundary_index - 1, -1):
            if candidate[index] in _SENTENCE_END_CHARS:
                return candidate[: index + 1].strip()
        return candidate.strip()
