"""定义正式日记的公开只读视图、无证据渲染、关键词匹配与长文续读切片。

供正式记忆只读接口和在线召回快照服务共同使用，全部类型均剔除内部来源窗口、
回合标识和证据原话。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from .common import MemoryDocumentKind


# 公开日记渲染用的中文标签，与内部 DailyDocument.render(include_evidence=False) 保持一致。
_DAILY_OWNER_LABELS = {"user": "对方", "character": "我", "both": "双方"}
_DAILY_STATUS_LABELS = {"open": "待继续", "completed": "已完成", "cancelled": "已取消"}


@dataclass(frozen=True)
class DailyMemoryListItem:
    """日记列表中的单篇正式摘要，不包含完整正文。

    Attributes:
        document_id: 正式日记文档标识。
        memory_date: 日记归属日期。
        title: 日记标题。
        revision: 当前快照锁定的日记正文版本号。
        updated_at: 日记最近一次更新的 UTC 时间。
        kind: 固定为日记文档类型，便于与主题列表统一区分。
    """

    document_id: str
    memory_date: date
    title: str
    revision: int
    updated_at: datetime
    kind: MemoryDocumentKind = MemoryDocumentKind.DAILY


@dataclass(frozen=True)
class DailyMemoryPage:
    """按日记日期倒序分页返回的一页正式日记摘要。

    Attributes:
        items: 当前页的日记摘要列表，按日期倒序排列。
        next_cursor: 仍有下一页时的翻页游标；已到末尾时为 None。
    """

    items: tuple[DailyMemoryListItem, ...]
    next_cursor: str | None


@dataclass(frozen=True)
class DailyMomentView:
    """对外公开的单条日记重要时刻。

    Attributes:
        kind: 重要时刻的子分类标签。
        text: 剔除内部证据后的时刻正文。
    """

    kind: str
    text: str


@dataclass(frozen=True)
class DailyProfileFactView:
    """对外公开的单条日记人物事实。

    Attributes:
        kind: 人物事实的子分类标签。
        text: 剔除内部证据后的事实正文。
    """

    kind: str
    text: str


@dataclass(frozen=True)
class DailyIntentionView:
    """对外公开的单条日记意向记录。

    Attributes:
        owner: 意向归属方，取值为 user、character 或 both。
        certainty: 意向确定度标签。
        status: 当前状态，取值为 open、completed 或 cancelled。
        text: 剔除内部证据后的意向正文。
        target_date: 明确提到的目标日期；未提及时为 None。
    """

    owner: str
    certainty: str
    status: str
    text: str
    target_date: date | None = None


@dataclass(frozen=True)
class DailyCommitmentView:
    """对外公开的单条日记承诺记录。

    Attributes:
        owner: 承诺作出方，取值为 user、character 或 both。
        status: 当前履约状态，取值为 open、completed 或 cancelled。
        text: 剔除内部证据后的承诺正文。
        target_date: 明确提到的履约目标日期；未提及时为 None。
    """

    owner: str
    status: str
    text: str
    target_date: date | None = None


@dataclass(frozen=True)
class DailyReflectionView:
    """对外公开的单条日记反思记录。

    Attributes:
        text: 剔除内部证据后的反思正文。
    """

    text: str


@dataclass(frozen=True)
class DailyMemorySlice:
    """长日记按预算切片后的单次阅读结果与续读位置。

    Attributes:
        content: 本次交付的日记正文片段。
        offset: 本次片段在整篇渲染文本中的起始字符位置。
        next_offset: 仍有未读正文时的下一次起始位置；已读到末尾时为 None。
        total_length: 整篇渲染后日记正文的总字符数。
    """

    content: str
    offset: int
    next_offset: int | None
    total_length: int


@dataclass(frozen=True)
class DailyMemoryContent:
    """对外公开的正式日记正文，不含来源窗口、回合与证据原话。

    Attributes:
        memory_date: 日记归属日期。
        title: 日记标题。
        memorable_moments: 值得记住的时刻栏目条目。
        profile_facts: 长期事实栏目条目。
        intentions: 想做与打算栏目条目。
        commitments: 明确承诺栏目条目。
        reflections: 我的反思栏目条目。
    """

    memory_date: date
    title: str
    memorable_moments: tuple[DailyMomentView, ...] = ()
    profile_facts: tuple[DailyProfileFactView, ...] = ()
    intentions: tuple[DailyIntentionView, ...] = ()
    commitments: tuple[DailyCommitmentView, ...] = ()
    reflections: tuple[DailyReflectionView, ...] = ()

    def render(self, *, user_appellation: str = "对方") -> str:
        """渲染成不含内部来源与证据原话的完整 Markdown 正文。

        空栏目整段省略，格式与内部无证据渲染保持一致，便于模型整篇阅读或续读切片。

        Args:
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            以标题和日期开头的 Markdown 文本。
        """
        lines = [f"# {self.title}", "", f"日期：{self.memory_date}"]
        sections = (
            ("值得记住的时刻", tuple(item.text for item in self.memorable_moments)),
            ("长期事实", tuple(item.text for item in self.profile_facts)),
            ("想做与打算", tuple(self._format_intention(item) for item in self.intentions)),
            ("明确承诺", tuple(self._format_commitment(item, user_appellation=user_appellation) for item in self.commitments)),
            ("我的反思", tuple(item.text for item in self.reflections)),
        )
        for heading, section_lines in sections:
            if not section_lines:
                continue
            lines += ["", f"## {heading}", ""]
            for entry_line in section_lines:
                lines += [entry_line, ""]
        return "\n".join(lines).rstrip() + "\n"

    def contains_any_term(self, literal_terms: Sequence[str]) -> bool:
        """在标题和五栏公开正文中做大小写不敏感的 OR 字面词匹配。

        只在公开可见文本中查找，不会触碰已剔除的内部来源回合或证据原话。

        Args:
            literal_terms: 非空关键词序列。

        Returns:
            命中任意一个关键词时返回 True，否则返回 False。
        """
        normalized_terms = tuple(term.strip().casefold() for term in literal_terms if term.strip())
        if not normalized_terms:
            return False
        searchable_text = "\n".join(self._collect_searchable_segments()).casefold()
        return any(term in searchable_text for term in normalized_terms)

    def read_slice(self, *, offset: int = 0, max_chars: int | None = None) -> DailyMemorySlice:
        """按起始位置和字符预算读取日记片段，支持长日记稳定续读。

        截断时优先落在当前预算范围内的最后一个换行符后，避免把句子从中间劈开；
        单行本身超过预算时才按字符硬切，确保每次续读必定向前推进。

        Args:
            offset: 起始字符位置，首页为 0。
            max_chars: 本次最多返回的字符数；省略时返回从 offset 到末尾的全部内容。

        Returns:
            本次交付片段、起始位置、续读位置和全文总长度。

        Raises:
            ValueError: offset 越界或 max_chars 不是正整数。
        """
        full_text = self.render()
        total_length = len(full_text)
        if type(offset) is not int or offset < 0 or offset > total_length:
            raise ValueError(f"续读位置 offset 必须在 0 到 {total_length} 之间。")
        if max_chars is not None and (type(max_chars) is not int or max_chars <= 0):
            raise ValueError("单次读取上限 max_chars 必须为正整数。")

        if max_chars is None or offset + max_chars >= total_length:
            return DailyMemorySlice(
                content=full_text[offset:],
                offset=offset,
                next_offset=None,
                total_length=total_length,
            )

        hard_end = offset + max_chars
        # 优先在预算末段的换行符处切分，保证段落和条目尽量完整；找不到合适换行时按硬上限切分。
        newline_index = full_text.rfind("\n", offset, hard_end)
        if newline_index > offset:
            slice_end = newline_index + 1
        else:
            slice_end = hard_end
        return DailyMemorySlice(
            content=full_text[offset:slice_end],
            offset=offset,
            next_offset=slice_end,
            total_length=total_length,
        )

    def _collect_searchable_segments(self) -> tuple[str, ...]:
        """汇总标题与五栏公开文本供字面词匹配。

        Returns:
            包含标题与五栏公开正文的文本元组。
        """
        return (
            self.title,
            *(item.text for item in self.memorable_moments),
            *(item.text for item in self.profile_facts),
            *(item.text for item in self.intentions),
            *(item.text for item in self.commitments),
            *(item.text for item in self.reflections),
        )

    @staticmethod
    def _format_intention(item: DailyIntentionView) -> str:
        """按公开标签拼接单条意向正文与括号说明。

        Args:
            item: 单条公开意向视图。

        Returns:
            带状态和可选目标日期说明的正文行。
        """
        status_label = _DAILY_STATUS_LABELS.get(item.status, item.status)
        target_tail = f"，日期：{item.target_date}" if item.target_date is not None else ""
        return f"{item.text}（{status_label}{target_tail}）"

    @staticmethod
    def _format_commitment(item: DailyCommitmentView, *, user_appellation: str = "对方") -> str:
        """按公开标签拼接单条承诺正文与括号说明。

        Args:
            item: 单条公开承诺视图。
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            带主体、状态和可选目标日期说明的正文行。
        """
        if item.owner == "user":
            owner_label = user_appellation.strip() or "对方"
        else:
            owner_label = _DAILY_OWNER_LABELS.get(item.owner, item.owner)
        status_label = _DAILY_STATUS_LABELS.get(item.status, item.status)
        target_tail = f"，日期：{item.target_date}" if item.target_date is not None else ""
        return f"{item.text}（{owner_label}的承诺，{status_label}{target_tail}）"


@dataclass(frozen=True)
class DailyMemoryDetail:
    """单篇正式日记的公开详情。

    Attributes:
        document_id: 正式日记文档标识。
        character_id: 日记所属角色标识。
        memory_date: 日记归属日期。
        title: 日记标题。
        revision: 当前快照锁定的日记正文版本号。
        updated_at: 日记最近一次更新的 UTC 时间。
        document: 剔除内部来源与证据后的日记正文。
        kind: 固定为日记文档类型。
    """

    document_id: str
    character_id: str
    memory_date: date
    title: str
    revision: int
    updated_at: datetime
    document: DailyMemoryContent
    kind: MemoryDocumentKind = MemoryDocumentKind.DAILY

    def render(self, *, user_appellation: str = "对方") -> str:
        """渲染成不含内部证据的完整日记正文。

        Args:
            user_appellation: 角色对用户的称呼，默认“对方”。

        Returns:
            以标题和日期开头的 Markdown 文本。
        """
        return self.document.render(user_appellation=user_appellation)

    def read_slice(self, *, offset: int = 0, max_chars: int | None = None) -> DailyMemorySlice:
        """按起始位置和字符预算读取本篇日记片段。

        Args:
            offset: 起始字符位置，首页为 0。
            max_chars: 单次最多返回的字符数；省略时返回到末尾的全部正文。

        Returns:
            本次交付的片段及续读位置。
        """
        return self.document.read_slice(offset=offset, max_chars=max_chars)


@dataclass(frozen=True)
class DailyMemoryDetailPage:
    """按日期倒序分页返回的一页完整正式日记详情。

    Attributes:
        items: 当前页的日记详情列表，按日期倒序排列。
        next_cursor: 仍有下一页时的翻页游标；已到末尾时为 None。
    """

    items: tuple[DailyMemoryDetail, ...]
    next_cursor: str | None
