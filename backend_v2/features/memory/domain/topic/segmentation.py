"""按获知日划分主题的局部维护范围，并校验分段边界。

超限段与左右邻段一起重分，窗口外沿用已有切点。事件和计划分别
计块，但同日不可拆开。自然切点无效时按日界二分，描述仍由模型填写。
"""

from dataclasses import dataclass
from datetime import date

from shared.errors import StoredPayloadError

from .document import TopicDocument, TopicEntry, TopicEntryKind, TopicSegment


MAX_SEGMENT_BLOCKS = 15


@dataclass(frozen=True)
class TopicSegmentWindow:
    """包含一个或多个连续旧段的有效条目，右边界含截止日。

    Attributes:
        entries: 本窗口内按获知日排序的全部有效主题条目元组。
        previous_segments: 该窗口对应的原有旧阶段定义元组。
        affected: 是否因条目变更、描述变化或块数超限而需要重新处理。
    """

    entries: tuple[TopicEntry, ...]
    previous_segments: tuple[TopicSegment, ...]
    affected: bool

    @property
    def end(self) -> date | None:
        """返回局部窗口不能移动的右边界，开放尾段为空。"""
        return self.previous_segments[-1].cut_end_date if self.previous_segments else None

    @classmethod
    def collect(cls, document: TopicDocument, base: TopicDocument | None) -> tuple["TopicSegmentWindow", ...]:
        """比较新旧正文，找出需要重新描述或切分的段。

        Args:
            document: 审核后的完整候选。
            base: 包含原切点的正式底稿，新建时为空。

        Returns:
            按时间排列且互不重叠的窗口，含未变化段及变空的封存段。
        """
        previous = base.segments if base else ()
        cuts = [segment.cut_end_date for segment in previous] or [None]
        if cuts[-1] is not None:
            raise StoredPayloadError("原主题缺少开放尾段")
        entries = document.collect_visible_entries()
        # 用同一套旧切点分别划分新旧正文。即使补入的是很早的历史，也只需比较对应日期范围。
        groups = cls.partition(entries, cuts)
        old_groups = cls.partition(base.collect_visible_entries() if base else (), cuts)
        if groups is None or old_groups is None:
            raise StoredPayloadError("原主题切点必须递增且以开放尾段结束")
        # 超限段左右两条旧边界都允许移动。两个超限段共用邻段时，
        # 中间没有固定边界，自然合成一个窗口，避免同一天被处理两次。
        movable = set()
        for index, group in enumerate(groups):
            if cls.block_count(group) > MAX_SEGMENT_BLOCKS:
                if index > 0:
                    movable.add(index - 1)
                if index + 1 < len(groups):
                    movable.add(index)

        windows = []
        start = 0
        for index, group in enumerate(groups):
            if index in movable:
                continue
            old_segments = previous[start:index + 1]
            if start < index:
                combined = tuple(entry for part in groups[start:index + 1] for entry in part)
                windows.append(cls(combined, old_segments, True))
                start = index + 1
                continue

            # 独立段保留原边界，仅在正文或描述依据变化时刷新。
            segment = previous[index] if previous else None
            changed = not segment or cls.block_count(group) > MAX_SEGMENT_BLOCKS
            if base and segment:
                old = old_groups[index]
                changed |= [e.collect_hash_fields() for e in old] != [e.collect_hash_fields() for e in group]
                changed |= base.identity.description != document.identity.description
                changed |= segment.cut_end_date is None and base.current_state != document.current_state
                if segment.current_state:
                    changed |= not set(segment.current_state.source_entry_ids) <= {
                        e.entry_id for e in group if e.kind is TopicEntryKind.EVENT
                    }
            windows.append(cls(group, old_segments, changed))
            start = index + 1
        return tuple(windows)

    @staticmethod
    def block_count(entries: tuple[TopicEntry, ...]) -> int:
        """计算不同的获知日与类型组合数。

        Args:
            entries: 已排序的有效记录。

        Returns:
            同日事件和计划分别计数的块数。
        """
        return len({(entry.acquire_time, entry.kind) for entry in entries})

    @staticmethod
    def partition(entries: tuple[TopicEntry, ...], cuts: list[date | None]) -> list[tuple[TopicEntry, ...]] | None:
        """按含当天的切点一次遍历分配记录。

        Args:
            entries: 完整或局部的有序时间线。
            cuts: 每段结束日期，只有最后一段可为空。

        Returns:
            不重不漏的各段记录，边界无序或覆盖不全时返回空值。
        """
        groups = []
        start = 0
        for index, cut in enumerate(cuts):
            if cut is None and index != len(cuts) - 1:
                return None
            if index and cut is not None and cut <= cuts[index - 1]:
                return None
            end = start
            while end < len(entries) and (cut is None or entries[end].acquire_time <= cut):
                end += 1
            groups.append(entries[start:end])
            start = end
        return groups if start == len(entries) else None

    def accepts(self, cuts: list[date | None]) -> bool:
        """核对模型选择的内部切点，禁止移动窗口外边界。

        Args:
            cuts: 模型提交的局部切点。

        Returns:
            每段非空、日界有效且未超过上限时为真。
        """
        if not cuts or cuts[-1] != self.end:
            return False
        days = {entry.acquire_time for entry in self.entries}
        if any(cut not in days for cut in cuts[:-1]):
            return False
        groups = self.partition(self.entries, cuts)
        return bool(groups) and all(0 < self.block_count(group) <= MAX_SEGMENT_BLOCKS for group in groups)

    def balanced_cuts(self) -> list[date | None]:
        """按块数接近一半的日界递归切分，保留原右边界。"""
        weights = {}
        for entry in self.entries:
            weights.setdefault(entry.acquire_time, set()).add(entry.kind)

        def split(days: list[date], end: date | None) -> list[date | None]:
            """递归切分超长日块。

            Args:
                days: 同一局部范围内的有序获知日。
                end: 本范围的最终切点。

            Returns:
                依次排列的合法切点。
            """
            total = sum(len(weights[day]) for day in days)
            if total <= MAX_SEGMENT_BLOCKS:
                return [end]
            left = 0
            # 只能在两天之间切开。左边有 left 块，右边有 total - left 块，
            # 取两侧块数差最小的日界，避免同一天的事件和计划被分到两段。
            distances = []
            for day in days[:-1]:
                left += len(weights[day])
                distances.append(abs(total - 2 * left))
            middle = distances.index(min(distances)) + 1
            return split(days[:middle], days[middle - 1]) + split(days[middle:], end)

        return split(list(weights), self.end)
