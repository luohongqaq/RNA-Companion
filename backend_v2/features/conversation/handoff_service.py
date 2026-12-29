"""完整轮结束后推进窗口交接，并受理用户手动发起的封存。

回合完成和手动封存共用窗口交接流程。服务协调摘要进度与交接时机，
主动通知与定期补查共用封存操作，仓储在事务内复核请求并保存变更。
"""

import logging
from collections.abc import Callable

from features.context_compaction import ContextCompactionService

from contracts.conversation import CancelSealResult, SealRequest, SealTarget
from .conversation_store import ConversationStore


logger = logging.getLogger("rna_companion.handoff")


class HandoffService:
    """按窗口用量和摘要状态推进交接，也受理手动封存。

    判定交给压缩模块：这里只把用量报过去，再按它给出的状态决定换不换窗。
    窗口和回合属于对话模块，换窗事务留在这里。

    Args:
        store: 读窗口用量、执行换窗、记录封存请求的对话仓储。
        compaction: 负责登记摘要、回答摘要状态的压缩服务。
    """

    def __init__(
        self, store: ConversationStore, compaction: ContextCompactionService,
        *, notify_sealed: Callable[[], None] | None = None,
    ) -> None:
        """接入对话仓储和压缩服务。

        Args:
            store: 维护对话和封存事件的仓储。
            compaction: 处理窗口摘要请求的压缩服务。
            notify_sealed: 封存事务提交后唤醒登记协程的回调，可省略。
        """
        self._store = store
        self._compaction = compaction
        self._notify_sealed = notify_sealed

    async def handle_turn_adopted(self, window_id: str) -> None:
        """处理"完整轮被采用"：把用量报给压缩模块，再按摘要状态决定换不换窗。

        Args:
            window_id: 刚完成一轮的窗口标识。
        """
        usage = await self._store.read_window_usage(window_id)
        await self._compaction.request_compaction(window_id, usage)
        await self._switch_window(window_id)

    async def handle_compaction_published(self, window_id: str) -> dict | None:
        """处理"压缩产物已发布"：先看有没有封存在等它，没有就按硬线判断换不换窗。

        Args:
            window_id: 产出摘要的窗口。

        Returns:
            换窗或封存结果；还在等摘要、还没到硬线或换不了时为 None。
        """
        pending = await self._store.read_pending_seal(window_id)
        if pending is not None:
            return await self._complete_seal(pending)
        return await self._switch_window(window_id)

    async def request_seal(
        self, conversation_id: str, request_id: str, target: SealTarget,
    ) -> SealRequest:
        """受理一次手动封存：封一个窗口，或者封整条对话。

        摘要已经覆盖整窗时当场封；否则登记一条覆盖整窗的摘要任务，等它写好再封。
        这期间这个窗口不收新消息，用户还可以取消。

        Args:
            conversation_id: 对话标识。
            request_id: 客户端生成的幂等标识。
            target: 封一个窗口，还是封整条对话。

        Returns:
            封存请求的当前进度。重复请求也可能返回已取消的记录。

        Raises:
            NotFoundError: 对话不存在。
            ConversationSealed: 这条对话已经归档。
            NothingToSeal: 窗口里还没有完整的一轮。
            TurnInProgress: 这一轮还在生成。
            SealInProgress: 这个窗口已经有一次封存在等。
            InvalidStateError: 摘要任务登记不上。
        """
        request, created = await self._store.begin_seal(conversation_id, request_id, target)
        if not created:
            return request

        try:
            covered = await self._compaction.request_manual_compaction(
                request.window_id, request.through_turn_seq, request.request_id,
            )
        except BaseException:
            # 摘要登记失败时把请求收回，否则这个窗口会一直拒绝新消息。
            await self._store.cancel_seal(request_id)
            raise
        if covered is None:
            return request

        await self._complete_seal(request, covered)
        latest = await self._store.read_seal_request(request_id)
        return latest or request

    async def handle_manual_failure(self, request_id: str) -> None:
        """结束摘要已失败的封存等待，允许用户继续发送消息。

        Args:
            request_id: 原封存请求标识，仓储只取消仍在等待的这一条请求。
        """
        await self._store.cancel_seal(request_id)

    async def resume_pending_seals(self) -> None:
        """启动派发器前补办上次退出时尚未完成的封存通知。

        摘要已发布时完成交接。仍有匹配任务时保留原退避进度，否则解除等待，
        避免在摘要终态提交与通知之间退出后一直阻止用户发送消息。
        """
        for request in await self._store.list_pending_seals():
            progress = await self._compaction.read_compaction_state(request.window_id)
            if progress.covers(request.through_turn_seq):
                await self._complete_seal(request, progress.through_turn_seq)
            elif not await self._compaction.resume_manual_compaction(
                request.window_id, request.through_turn_seq, request.request_id,
            ):
                await self.handle_manual_failure(request.request_id)

    async def cancel_seal(self, conversation_id: str, request_id: str) -> CancelSealResult:
        """取消一次还在等的封存，窗口和消息保持原样。

        Args:
            conversation_id: 对话标识。
            request_id: 封存请求标识。

        Returns:
            是否取消了，以及请求标识。重复取消和"刚好完成"都返回未取消。
        """
        request = await self._store.read_seal_request(request_id)
        if request is None or request.conversation_id != conversation_id:
            return CancelSealResult(request_id=None)
        cancelled = await self._store.cancel_seal(request_id)
        if cancelled is None:
            return CancelSealResult(request_id=None)
        try:
            await self._compaction.cancel_pending_compaction(cancelled.window_id, request_id)
        except Exception:
            # 请求已经取消、输入已经放开；留下的任务写完也没人读。
            logger.warning("handoff.seal_cancel_summary_failed window_id=%s", cancelled.window_id)
        return CancelSealResult(request_id=cancelled.request_id)

    async def read_seal(self, conversation_id: str) -> SealRequest | None:
        """读一条对话最近一次封存请求。

        Args:
            conversation_id: 对话标识。

        Returns:
            请求的公开字段；一次都没发起过时为 None。
        """
        return await self._store.read_seal_state(conversation_id)

    async def check_pending_seal(self, request: SealRequest) -> None:
        """补办遗漏的摘要通知，等待中的请求可能仍在登记摘要任务。

        Args:
            request: 本轮扫描读到的待封存请求，提交时按请求标识复核。
        """
        progress = await self._compaction.read_compaction_state(request.window_id)
        if progress.covers(request.through_turn_seq):
            await self._complete_seal(request, progress.through_turn_seq)
        # 运行期间不能像启动恢复那样把查不到任务当作失败。
        elif await self._compaction.manual_compaction_failed(
            request.window_id, request.through_turn_seq, request.request_id,
        ):
            await self.handle_manual_failure(request.request_id)

    async def _complete_seal(self, request: SealRequest, covered: int | None = None) -> dict | None:
        """摘要已经覆盖整窗时执行封存；封到哪一层由请求的 target 决定。

        Args:
            request: 还在等的封存请求。
            covered: 摘要覆盖到的轮次；不传时现读一次。

        Returns:
            封存结果；摘要还没覆盖整窗、换了目标或者换不了窗时为 None。
        """
        if covered is None:
            progress = await self._compaction.read_compaction_state(request.window_id)
            if not progress.covers(request.through_turn_seq):
                return None
            covered = progress.through_turn_seq
        if request.target is SealTarget.CONVERSATION:
            result = await self._store.complete_conversation_seal(request.request_id, covered)
        else:
            result = await self._store.complete_window_seal(
                request.request_id, covered, self._compaction.window_tokens,
            )
        return self._after_commit(result)

    async def _switch_window(self, window_id: str) -> dict | None:
        """用量到硬线时在完整轮边界换窗。

        摘要还没写好也照切：这一窗只带走冻结点之后的原文，冻结点之前那一段等摘要
        写出来后由后继窗口从前驱摘要补上。

        Args:
            window_id: 当前窗口。

        Returns:
            换窗结果；还没到硬线、还有进行中的轮，或没有可带走的内容时为 None。
        """
        window_tokens = self._compaction.window_tokens
        usage = await self._store.read_window_usage(window_id)
        if not self._compaction.is_handoff_due(usage):
            return None
        progress = await self._compaction.read_compaction_state(window_id)
        result = await self._store.switch_window(
            window_id,
            summary_through_turn_seq=progress.through_turn_seq,
            window_tokens=window_tokens,
        )
        return self._after_commit(result)

    def _after_commit(self, result: dict | None) -> dict | None:
        """封存提交后唤醒消费者，未接入时事件仍保留在库中。

        Args:
            result: 仓储提交结果，未发生封存时为 None。

        Returns:
            原样返回仓储的提交结果。
        """
        if result is not None and self._notify_sealed is not None:
            self._notify_sealed()
        return result
