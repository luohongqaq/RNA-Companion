"""提供选材工具的单条预览截断、超长正文切片、剩余导航预算控制。

所有查阅工具共用这里的预算辅助逻辑：
- `keyword_search` 复用 `clip_preview()` 将单条预览限制在 600 Token 内；
- `list` / `expand` 遇到极端超长单篇正文时，用 `slice_text()` 按 8192 Token 切片续读；
- `fit_remaining_previews()` 确保 `remaining` 预览不会撑破本页剩余预算。
"""

from __future__ import annotations

from collections.abc import Sequence

from shared.tokens import TokenCounter

from ..domain.tools import MemoryPreview, RemainingMaterials
from ..material_reader import MAX_PREVIEW_TOKENS


class RecallTextBudget:
    """按 Token 计数器执行预览截断、超长正文切片与导航信息预算控制。"""

    @staticmethod
    def clip_preview(
        text: str,
        counter: TokenCounter,
        *,
        max_tokens: int = MAX_PREVIEW_TOKENS,
    ) -> tuple[str, bool]:
        """将单条搜索预览截断至指定 Token 上限以内。

        Args:
            text: 待展示的原始预览正文。
            counter: 选材模型使用的本地分词计数器。
            max_tokens: 单条预览 Token 上限，默认 600。

        Returns:
            `(限长后的文本, 是否发生截断)`。
        """
        end_index = counter.find_prefix_end(text, max_tokens)
        if end_index >= len(text):
            return text, False
        return text[:end_index], True

    @staticmethod
    def slice_text(
        text: str,
        counter: TokenCounter,
        *,
        char_offset: int,
        max_tokens: int,
    ) -> tuple[str, int | None]:
        """从指定字符偏移起按 Token 上限切出一段完整正文，并返回下一片起始偏移。

        当单篇日记、事件卡或主题单日块超过整页 8192 Token 预算时，直接调用分词器的
        `find_prefix_end()` 一步确定切点，并保证至少推进 1 个字符、绝不卡死在同一截开头。

        Args:
            text: 完整记忆正文。
            counter: 本地分词计数器。
            char_offset: 本次开始读取的字符下标（从 0 起）。
            max_tokens: 本片允许占用的最大 Token 数。

        Returns:
            `(本片正文, 下一片起始字符偏移或 None)`。
        """
        if char_offset >= len(text):
            return "", None
        remaining_text = text[char_offset:]
        prefix_length = counter.find_prefix_end(remaining_text, max_tokens)
        if prefix_length >= len(remaining_text):
            return remaining_text, None

        # 极端情况下单个字符超限时至少推进 1 个字符，避免续读游标停滞。
        step = max(1, prefix_length)
        next_offset = char_offset + step
        return remaining_text[:step], next_offset

    @staticmethod
    def fit_remaining_previews(
        remaining_count: int,
        previews: Sequence[MemoryPreview],
        counter: TokenCounter,
        *,
        remaining_tokens: int,
    ) -> RemainingMaterials | None:
        """在剩余页预算内组装最多 3 条无编号导航预览，超预算时降级只给总数。

        Args:
            remaining_count: 本次查询尚未展示的结果总数。
            previews: 按续读顺序排列的候选导航预览。
            counter: 本地分词计数器。
            remaining_tokens: 当前页装完正文后剩余的可用 Token 数。

        Returns:
            有剩余结果时返回 `RemainingMaterials`，无剩余时返回 None。
        """
        if remaining_count <= 0:
            return None
        capped_previews = list(previews[: min(3, remaining_count)])
        chosen: list[MemoryPreview] = []
        used = 0
        for preview in capped_previews:
            cost = counter.count(
                f"{preview.title} {preview.segment_title or ''} {preview.segment_description or ''}"
            ) + 12
            if used + cost > remaining_tokens:
                break
            chosen.append(preview)
            used += cost
        return RemainingMaterials(remaining_count=remaining_count, previews=tuple(chosen))
