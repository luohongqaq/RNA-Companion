"""整理封存窗口的完整轮次、前情和摘要。

按归属日合并待处理窗口的原文，只保留首窗的背景与前驱上下文。
具体链的子类负责选择待处理窗口、读取业务底稿和组装模型请求。
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date

from contracts.character import CharacterProfile
from contracts.context_compaction import (
    PredecessorContext, SnapshotHashMismatch, SnapshotNotFound,
    SnapshotOwnershipMismatch, SnapshotUnavailable,
)
from contracts.conversation import InheritedSource, SourceMessage, TurnSource, WindowSource
from contracts.memory import MemorySourceChanged

from ..domain.generation_input import WindowContext
from ..domain.memory_source import (
    TAIL_TURNS_WITH_SUMMARY, TAIL_TURNS_WITHOUT_SUMMARY, PredecessorSummary, TurnRange,
)
from ..memory_store import MemoryStore
from ..prompts import CORRECTION_PROMPT


ReadPredecessorContext = Callable[[str, str | None], Awaitable[PredecessorContext | None]]
ReadSealedSource = Callable[[str, str], Awaitable[WindowSource | None]]
ReadProfile = Callable[[str], Awaitable[CharacterProfile]]


class ModelInputProcessor:
    """提供各记忆链共用的反馈格式，不依赖窗口读取能力。"""

    @staticmethod
    def build_correction_feedback(errors: tuple[str, ...]) -> str:
        """将本轮校验错误整理成下一条用户消息。

        Args:
            errors: 需要模型纠正的具体问题，按校验时的顺序排列。

        Returns:
            纠错指令和包含 PREVIOUS_ERRORS 的 JSON 文本。原始材料和上轮输出
            已在对话历史中，反馈消息只补充错误信息。
        """
        return CORRECTION_PROMPT + "\n" + json.dumps({"PREVIOUS_ERRORS": errors}, ensure_ascii=False)


class MemoryInputProcessor(ModelInputProcessor):
    """为日记、事件和画像读取封存窗口原文、前情摘要和角色资料。"""

    def __init__(
        self, store: MemoryStore, read_predecessor: ReadPredecessorContext,
        read_window: ReadSealedSource, read_profile: ReadProfile,
    ) -> None:
        """接入记忆仓储及前驱、封存原文和角色查询。

        Args:
            store: 读取同日底稿或正式卡的记忆仓储。
            read_predecessor: 按窗口和快照标识读取已发布摘要的方法。
            read_window: 按窗口和角色读取完整封存原文。
            read_profile: 读取已渲染的角色资料。
        """
        self._store = store
        self._read_predecessor = read_predecessor
        self._read_sealed_window = read_window
        self._read_profile = read_profile

    async def _read_predecessor_context(
        self, window_id: str, inherited: InheritedSource | None,
    ) -> tuple[InheritedSource | None, PredecessorSummary | None]:
        """读取已发布的前驱摘要，有摘要时取最后四轮，否则取最后八轮。

        Args:
            window_id: 当前封存窗口标识。
            inherited: 对话模块提供的直接前驱及其完整轮次。

        Returns:
            本次选中的前驱原文和摘要，两者均可为空。

        Raises:
            MemorySourceChanged: 摘要不可用、窗口归属不符或原文不连续。
        """
        if inherited is None:
            return None, None
        predecessor_id = inherited.predecessor_window_id
        if predecessor_id == window_id:
            raise MemorySourceChanged("记忆来源窗口不能作为自身的前驱")
        # 每次生成都查当前已发布的摘要，重试时可以用上刚发布的摘要。
        summary = await self._read_predecessor_summary(predecessor_id)
        limit = TAIL_TURNS_WITH_SUMMARY if summary else TAIL_TURNS_WITHOUT_SUMMARY
        tail = inherited.complete_turns[-limit:]
        # 从前驱最后一轮倒推应有的起点，防止原文缺轮时把残缺的尾部当成完整材料。
        start = max(1, inherited.through_seq - limit + 1)
        if len(tail) != inherited.through_seq - start + 1 or any(
            turn.window_id != predecessor_id or turn.turn_seq != seq
            for seq, turn in enumerate(tail, start)
        ):
            raise MemorySourceChanged("前驱原文归属或顺序不符")
        selected = replace(inherited, complete_turns=tail) if tail else None
        return selected, summary

    async def _read_predecessor_summary(self, predecessor_id: str) -> PredecessorSummary | None:
        """读取本次生成时已发布的摘要，保留摘要覆盖范围和引用来源。

        Args:
            predecessor_id: 直接前驱窗口标识。

        Returns:
            可用于组装模型请求的摘要，尚未发布时返回 None。

        Raises:
            MemorySourceChanged: 摘要归属、内容或覆盖范围异常。
        """
        try:
            snapshot = await self._read_predecessor(predecessor_id, None)
        except (
            SnapshotNotFound, SnapshotOwnershipMismatch,
            SnapshotUnavailable, SnapshotHashMismatch,
        ) as error:
            raise MemorySourceChanged(str(error)) from error
        if snapshot is None:
            return None
        if snapshot.window_id != predecessor_id:
            raise MemorySourceChanged("摘要快照与指定前驱不符")
        try:
            coverage = TurnRange(snapshot.from_turn_seq, snapshot.through_turn_seq)
        except ValueError as error:
            raise MemorySourceChanged(str(error)) from error
        return PredecessorSummary(
            snapshot_id=snapshot.snapshot_id,
            text=snapshot.summary_text,
            coverage=coverage,
            source_turn_ids=snapshot.source_turn_ids,
        )

    async def assemble_window_context(
        self, window_id: str, source: WindowSource, *, memory_date: date | None = None,
    ) -> WindowContext[TurnSource, InheritedSource]:
        """将本窗原文与直接前驱的尾部原文和摘要组装为单窗上下文。

        日记和事件按归属日取当日轮和更早背景轮，每次生成时现读摘要；
        省略日期时保留整窗完整轮。

        Args:
            window_id: 用于核对原文归属的当前窗口标识。
            source: 对话模块提供的本窗原文和前驱材料。
            memory_date: 归属日，省略时保留整窗完整轮。

        Returns:
            归属轮、本窗背景轮、选中的前驱原文和摘要。

        Raises:
            MemorySourceChanged: 原文缺失、回合归属错误或前情异常。
        """
        # 先核对本窗原文，避免把其他窗口的轮次带进本次请求。
        if not source.turns or any(
            turn.window_id != window_id or not turn.user_messages for turn in source.turns
        ):
            raise MemorySourceChanged("记忆来源缺少完整轮或包含其他窗口的轮次")
        current_turns = source.turns
        earlier_date_turns = ()
        if memory_date is not None:
            current_turns = tuple(t for t in source.turns if t.user_messages[0].local_date == memory_date)
            earlier_date_turns = tuple(t for t in source.turns if t.user_messages[0].local_date < memory_date)
            if not current_turns:
                raise MemorySourceChanged("来源窗口没有归属这一天的完整轮")
        predecessor_source, predecessor_summary = await self._read_predecessor_context(window_id, source.inherited)
        return WindowContext(current_turns, earlier_date_turns, predecessor_source, predecessor_summary)

    async def _merge_pending_window_contexts(
        self, character_id: str, window_ids: tuple[str, ...], day: date | None,
    ) -> tuple[str, WindowContext[TurnSource, InheritedSource]]:
        """合并多个待处理窗口的原文，只保留首窗的背景与前驱上下文。

        Args:
            character_id: 封存窗口所属角色。
            window_ids: 按封存顺序排列的待处理窗口，最后一项为当前任务窗口。
            day: 日记和事件按当地日期筛选，画像传 None 保留跨日原文。

        Returns:
            当前任务的对话标识，以及按发言时间合并的窗口上下文。

        Raises:
            MemorySourceChanged: 待处理窗口缺失、归属不符或前驱上下文异常。
        """
        if not window_ids:
            raise MemorySourceChanged("缺少待处理的封存窗口")
        contexts = []
        for window_id in window_ids:
            source = await self._read_sealed_window(window_id, character_id)
            if source is None:
                raise MemorySourceChanged("来源窗口未封存、归属不符或缺少完整轮")
            # 后续窗口的前情可能重复前窗原文，组装前去掉它，也省去重复查询摘要。
            if contexts:
                source = replace(source, inherited=None)
            contexts.append(await self.assemble_window_context(window_id, source, memory_date=day))

        # 保留每轮原始窗口标识，便于发布时核对实际覆盖的窗口。
        turns = [turn for context in contexts for turn in context.current_turns]
        # 画像按窗口封存顺序及各窗内部轮次编号；同日续写沿用发言时间排序。
        if day is not None:
            turns.sort(key=lambda turn: turn.user_messages[0].created_at)
        return source.conversation_id, replace(contexts[0], current_turns=tuple(turns))

    @staticmethod
    def _turn_payload(turn: TurnSource, turn_number: int) -> dict[str, object]:
        """返回模型协议里的一个完整回合。

        Args:
            turn: 窗口原文里的回合。
            turn_number: 调用方为该回合分配的临时编号。

        Returns:
            用编号代替标识的回合字典。
        """
        return {
            "turn": turn_number,
            "user_messages": [
                MemoryInputProcessor._message_payload(message) for message in turn.user_messages
            ],
            "accepted_reply": MemoryInputProcessor._message_payload(turn.accepted_reply),
        }

    @staticmethod
    def _message_payload(message: SourceMessage) -> dict[str, object]:
        """返回模型协议里的一条消息。

        Args:
            message: 窗口原文里的消息。

        Returns:
            带本地日期的消息字典。
        """
        return {
            "role": message.role,
            "content": message.content,
            "created_at": message.created_at.isoformat(),
            "local_date": message.local_date.isoformat(),
        }
