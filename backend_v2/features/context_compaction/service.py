"""窗口政策与摘要生成的入口：算冻结点、读摘要，为冻结范围生成一份摘要。

任务表和快照由 `CompactionStore` 提供，这里只处理"这份摘要长什么样"。
"""

import hashlib

from shared.errors import InvalidStateError
from shared.tokens import TokenCounter

from contracts.context_compaction import (
    CompactionState,
    PredecessorContext,
    SnapshotHashMismatch,
    SnapshotNotFound,
    SnapshotOwnershipMismatch,
    SnapshotUnavailable,
)
from contracts.conversation import WindowUsage, WindowSource

from .input_processor import CompactionInputProcessor, MaterialLoader
from .output_parser import CompactionOutputParser
from .compaction_store import CompactionStore
from .writer import CompactionWriter
from .domain.policy import HandoffAction, HandoffPolicy
from .domain.summary import (
    GeneratedSummary, SummarySnapshot,
)


class ContextCompactionService:
    """按窗口政策算冻结点和额度，并为冻结范围生成一份摘要。

    Args:
        writer: 调用摘要模型的生成端口。
        load_material: 按对话标识读取提示词所需的角色材料。
        counter: 核对交接摘要 token 预算的计数器。
        policy: 窗口水位、保留轮数和摘要额度。
        store: 压缩任务与摘要快照的仓储。
    """

    def __init__(
        self,
        writer: CompactionWriter,
        load_material: MaterialLoader,
        counter: TokenCounter,
        policy: HandoffPolicy,
        *,
        store: CompactionStore,
    ) -> None:
        """保存生成摘要和核算额度所需的依赖。"""
        self._writer = writer
        self._input_processor = CompactionInputProcessor(load_material, store, policy)
        self._output_parser = CompactionOutputParser(counter, policy)
        self._policy = policy
        self._store = store

    async def request_compaction(self, window_id: str, usage: WindowUsage) -> None:
        """按窗口用量决定要不要登记摘要任务，并自己写进任务表。

        冻结点由这一层的政策决定：80%–95% 之间冻结前 `N−4` 轮；到硬线却凑不出保留
        轮数时整窗冻结；到硬线却一份任务都没有时补一份整窗的。重复登记由任务表的
        唯一索引挡下。

        Args:
            window_id: 刚完成一轮的窗口。
            usage: 当前窗口完整轮的对话用量。
        """
        through_turn_seq = self.compute_freeze_point(usage)
        if through_turn_seq is not None:
            await self._store.register_compaction_job(window_id, through_turn_seq)
            return
        if not self.is_handoff_due(usage):
            return
        progress = await self.read_compaction_state(window_id)
        if progress.through_turn_seq is None:
            await self._store.register_compaction_job(window_id, usage.dialogue_turns)

    async def read_compaction_state(self, window_id: str) -> CompactionState:
        """读窗口的压缩状态：摘要覆盖到哪一轮、写好了没有。

        手动封存还需按请求标识单独确认失败，窗口可能已有覆盖范围较小的摘要。

        Args:
            window_id: 窗口标识。

        Returns:
            能切时是覆盖到的轮次（降级时取冻结点），以及 ready / failed / pending。
        """
        return await self._store.read_compaction_state(window_id)

    async def manual_compaction_failed(
        self, window_id: str, through_turn_seq: int, request_id: str,
    ) -> bool:
        """核对本次手动封存的摘要任务是否已停止重试。

        Args:
            window_id: 待封存窗口。
            through_turn_seq: 封存要求覆盖的最后一轮。
            request_id: 正在等待的封存请求标识。

        Returns:
            仅匹配的任务已终态失败时返回 True，尚未登记时返回 False。
        """
        return await self._store.manual_compaction_failed(window_id, through_turn_seq, request_id)

    async def request_manual_compaction(self, window_id: str, through_turn_seq: int, request_id: str) -> int | None:
        """为手动封存登记一条覆盖到 through 的摘要任务。

        手动封存要整窗的摘要，不沿用自动任务的冻结点：先作废这个窗口上没跑完的自动
        任务，再登记一条覆盖整窗的。已经有快照覆盖到这个轮次时不再登记。

        Args:
            window_id: 要封的窗口。
            through_turn_seq: 封存要覆盖到的最后一轮。
            request_id: 用于选择手动重试策略和通知失败的封存请求标识。

        Returns:
            已有快照覆盖到这个轮次时返回它覆盖到的轮次；需要等摘要时返回 None。

        Raises:
            InvalidStateError: 摘要任务登记不上，等不到这份摘要。
        """

        progress = await self.read_compaction_state(window_id)
        if progress.covers(through_turn_seq):
            return progress.through_turn_seq
        job_id = await self._store.register_compaction_job(
            window_id, through_turn_seq, seal_request_id=request_id,
        )
        if job_id is not None:
            return None
        # 同一冻结点的旧任务已经做完：重新读一次，看快照是不是刚好覆盖到了。
        progress = await self.read_compaction_state(window_id)
        if progress.covers(through_turn_seq):
            return progress.through_turn_seq
        raise InvalidStateError("摘要任务登记不上，这次封存等不到摘要。")

    async def resume_manual_compaction(self, window_id: str, through_turn_seq: int, request_id: str) -> bool:
        """启动时核对尚在等待的手动封存与摘要任务。

        Args:
            window_id: 待封存窗口。
            through_turn_seq: 整窗冻结点。
            request_id: 封存请求标识。

        Returns:
            是否存在可继续等待的任务。
        """
        return await self._store.resume_manual_compaction(window_id, through_turn_seq, request_id)

    async def cancel_pending_compaction(self, window_id: str, request_id: str) -> int:
        """作废这个窗口上还没跑完的摘要任务。

        手动封存被取消时用：摘要不再需要，任务也不该再写回快照。

        Args:
            window_id: 窗口标识。
            request_id: 原手动封存请求标识。

        Returns:
            作废了几条。
        """
        return await self._store.cancel_compaction_jobs(window_id, request_id)

    async def read_predecessor_summary(self, predecessor_window_id: str) -> str | None:
        """读前驱窗口的摘要正文，供后继窗口的回复使用。

        Args:
            predecessor_window_id: 前驱窗口标识。

        Returns:
            摘要正文；前驱还没有摘要时为 None。
        """
        snapshot = await self._store.read_inherited_snapshot(predecessor_window_id)
        return None if snapshot is None else snapshot.summary_text

    async def read_predecessor_context(
        self, window_id: str, *, snapshot_id: str | None = None,
    ) -> PredecessorContext | None:
        """读前驱窗口的已发布摘要，供记忆取材。

        不传 `snapshot_id` 时取这个窗口最新一份已发布摘要；传了就只按该标识读，
        不存在、跨窗、已丢弃、哈希不符分别报错，不回退到最新版。

        Args:
            window_id: 前驱窗口标识。
            snapshot_id: 已固定的快照标识；首次读取不传。

        Returns:
            摘要的公开读模型；还没有已发布摘要时为 None。

        Raises:
            SnapshotNotFound: 指定的快照不存在。
            SnapshotOwnershipMismatch: 快照属于别的窗口。
            SnapshotUnavailable: 快照已被丢弃。
            SnapshotHashMismatch: 正文与记录的哈希不符。
        """

        if snapshot_id is None:
            snapshot = await self._store.read_inherited_snapshot(window_id)
            if snapshot is None:
                return None
            self._verify_snapshot(snapshot)
            return self._present_snapshot(snapshot)

        snapshot = await self._store.read_snapshot(snapshot_id)
        if snapshot is None:
            raise SnapshotNotFound(f"摘要快照 {snapshot_id} 不存在。")
        if snapshot.window_id != window_id:
            raise SnapshotOwnershipMismatch(
                f"摘要快照 {snapshot_id} 属于窗口 {snapshot.window_id}。"
            )
        if snapshot.state not in ("ready", "adopted"):
            raise SnapshotUnavailable(f"摘要快照 {snapshot_id} 已不可用。")
        self._verify_snapshot(snapshot)
        return self._present_snapshot(snapshot)

    @staticmethod
    def _verify_snapshot(snapshot: SummarySnapshot) -> None:
        """核对摘要正文与记录的哈希。

        Args:
            snapshot: 从仓储读到的快照。

        Raises:
            SnapshotHashMismatch: 正文和哈希对不上。
        """

        digest = hashlib.sha256(snapshot.summary_text.encode("utf-8")).hexdigest()
        if digest != snapshot.content_hash:
            raise SnapshotHashMismatch(f"摘要快照 {snapshot.snapshot_id} 的正文与哈希不符。")

    @staticmethod
    def _present_snapshot(snapshot: SummarySnapshot) -> PredecessorContext:
        """把内部快照投影成公开读模型。

        Args:
            snapshot: 已核验的快照。

        Returns:
            记忆模块使用的公开读模型。
        """

        return PredecessorContext(
            window_id=snapshot.window_id,
            snapshot_id=snapshot.snapshot_id,
            from_turn_seq=snapshot.from_turn_seq,
            through_turn_seq=snapshot.through_turn_seq,
            summary_text=snapshot.summary_text,
            content_hash=snapshot.content_hash,
            summary_json=snapshot.summary_json or None,
            source_turn_ids=SummarySnapshot.collect_source_turn_ids(snapshot.summary_json),
        )

    @property
    def window_tokens(self) -> int:
        """返回换窗事务需要的窗口总额度，硬线由压缩策略内部判断。"""
        return self._policy.window_tokens

    def is_handoff_due(self, usage: WindowUsage) -> bool:
        """判断一个窗口是否到了硬线、该在完整轮边界换窗。

        Args:
            usage: 当前窗口完整轮的对话用量。

        Returns:
            到硬线时为 True。
        """
        return self._policy.decide(usage.dialogue_tokens) is HandoffAction.HANDOFF

    def compute_freeze_point(self, usage: WindowUsage) -> int | None:
        """按当前完整轮用量确定预生成摘要的冻结点。

        Args:
            usage: 当前窗口完整轮的对话用量。

        Returns:
            摘要覆盖的最后一轮序号。无需预生成或范围为空时返回 None。
        """
        action = self._policy.decide(usage.dialogue_tokens)
        if action is HandoffAction.PREPARE:
            through_turn_seq = usage.dialogue_turns - self._policy.retain_turns
            if through_turn_seq >= 1:
                return through_turn_seq
        elif action is HandoffAction.HANDOFF and usage.dialogue_turns <= self._policy.retain_turns:
            # 到硬线却凑不出"保留 4 轮"（整窗都是长消息）：整窗进摘要，尾部为空。
            return usage.dialogue_turns
        return None

    async def compact(self, source: WindowSource) -> GeneratedSummary:
        """为冻结范围内的完整回合生成并验收摘要。

        Args:
            source: 本段完整回合、对话归属和前驱材料。

        Returns:
            渲染文本、结构化内容和哈希。

        Raises:
            PermanentFailure: 冻结范围内没有完整回合。
            SummaryOutputError: 模型输出未通过摘要验收。
            JobExecutionError: 摘要模型请求失败或响应无法使用。
        """
        prompt, payload = await self._input_processor.build(source)
        content = await self._writer.write(prompt, payload)
        return self._output_parser.parse(content, payload)
