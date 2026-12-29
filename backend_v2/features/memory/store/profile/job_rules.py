"""在领取和提交画像任务时核对跨窗口取材范围。

同角色的后窗可以接管退避或失败的前窗。只有成功完成的任务才标记覆盖，
标记和阶段推进共用仓储的写事务，失败或中断不会丢失待处理窗口。
"""

from datetime import datetime

from sqlalchemy import update

from shared.errors import StoredPayloadError
from shared.jobs import JobEvent, Phase

from ...domain.job import MemoryTaskKind, memory_task_state_machine
from ...domain.job_progress import MemoryJobProgress
from ...domain.llm_progress import LlmCallProgress
from ...domain.profile.extraction import UserProfileExtraction
from ...domain.profile.progress import UserProfileJobProgress
from ...domain.profile.review import UserProfileReviewBase, collect_involved_categories
from ...domain.registration import MemoryChain
from ..job.read_pending_windows import PendingWindowReading
from ..job.window_job_rules import WindowJobRules
from ..orm_models import MemoryJobRow
from .publish_user_profiles import UserProfilePublication
from .read_active_user_profiles import ActiveUserProfilesReading


class UserProfileJobRules(WindowJobRules):
    """同角色串行提取画像，退避时允许后窗补齐此前尚未完成的材料。"""

    task_kind = MemoryTaskKind.EXTRACT_PROFILE
    chain = MemoryChain.PROFILE

    async def prepare_progress(
        self, row: MemoryJobRow, progress: MemoryJobProgress,
    ) -> UserProfileJobProgress:
        """恢复前检查是否有其他任务已经处理了原材料中的部分窗口。

        Args:
            row: 已取得租约的任务。
            progress: 上次提交的业务进度。

        Returns:
            来源不变时沿用原进度，变化时保留用量并从提取阶段重新开始。
        """
        if not isinstance(progress, UserProfileJobProgress):
            raise StoredPayloadError("画像任务进度类型错误")
        # 提取尚未提交时，窗口清单只存在于多路采样的调用快照中。
        if row.stage == "generate":
            saved_call = (row.result_json or {}).get("llm_call_progress")
            if not saved_call:
                return progress
            call = LlmCallProgress.from_json(saved_call)
            window_ids = tuple(call.source["source_window_ids"])
        else:
            if progress.review_source is None:
                raise StoredPayloadError("画像任务缺少审核材料")
            window_ids = progress.review_source.source_window_ids

        pending = await PendingWindowReading(self._session).run(row.job_id, self.task_kind, self.chain)
        if pending != window_ids:
            return self._reset_extraction(row)

        # 来源窗口未变时，若审核或发布阶段依赖的已有画像底稿已变化，仅重审不重提。
        if row.stage == "review":
            saved_call = (row.result_json or {}).get("llm_call_progress")
            if saved_call:
                call = LlmCallProgress.from_json(saved_call)
                saved_base = UserProfileReviewBase.from_revisions(call.source["revisions"])
                if not await self._review_base_matches(row.character_id, progress.drafts, saved_base):
                    return self._reset_review(row, progress)
        elif row.stage == "publish":
            if progress.review_result is None:
                raise StoredPayloadError("画像发布阶段缺少审核结果")
            if not await self._review_base_matches(
                row.character_id, progress.drafts, progress.review_result.base,
            ):
                return self._reset_review(row, progress)
        return progress

    def _reset_extraction(self, row: MemoryJobRow) -> UserProfileJobProgress:
        """清除已过期的跨窗草稿和调用快照，保留实际模型用量。"""
        fresh = UserProfileJobProgress()
        row.stage = memory_task_state_machine.initial_stage(self.task_kind)
        row.result_json = self.task_kind.store_progress(fresh, row.result_json)
        return fresh

    def _reset_review(
        self, row: MemoryJobRow, progress: UserProfileJobProgress,
    ) -> UserProfileJobProgress:
        """仅清除审核结果与审核调用快照，保留提取来源、候选与历史模型用量。"""
        fresh_review = UserProfileJobProgress(
            review_source=progress.review_source,
            drafts=progress.drafts,
        )
        row.stage = "review"
        row.result_json = self.task_kind.store_progress(fresh_review, row.result_json)
        return fresh_review

    async def _review_base_matches(
        self,
        character_id: str,
        drafts: tuple[UserProfileExtraction, ...],
        saved_base: UserProfileReviewBase,
    ) -> bool:
        """核对涉及栏目的当前有效画像版本清单是否与审核底稿完全一致。"""
        involved_categories = collect_involved_categories(drafts)
        current_profiles = await ActiveUserProfilesReading(self._session).run(
            character_id,
            categories=involved_categories if involved_categories else None,
        )
        current_base = UserProfileReviewBase.from_revisions(
            {item.fact_id: item.revision for item in current_profiles}
        )
        return current_base == saved_base

    async def commit_stage(
        self, row: MemoryJobRow, progress: MemoryJobProgress, now: datetime,
    ) -> bool:
        """核对来源并在空候选直接完成时写入所有窗口的完成标记。

        Args:
            row: 已通过租约与代次检查的任务。
            progress: 此次提交的画像阶段结果。
            now: 提交或重新排队的时间。

        Returns:
            来源一致时允许推进，否则放弃旧产物并重新排队。
        """
        if not isinstance(progress, UserProfileJobProgress) or not progress.review_source or not progress.drafts:
            raise StoredPayloadError("提交画像进度缺少来源或提取草稿")
        source = progress.review_source
        if source.character_id != row.character_id:
            raise StoredPayloadError("画像来源与任务角色不符")

        # 模型运行期间可能补登记了更早的窗口，不能给没有读取的窗口打钩。
        pending = await PendingWindowReading(self._session).run(row.job_id, self.task_kind, self.chain)
        if pending != source.source_window_ids:
            _, phase = memory_task_state_machine.next_state(
                row.job_type, row.stage, row.state, JobEvent.SOURCE_CHANGED,
            )
            self._reset_extraction(row)
            row.state = phase.value
            row.lease_until = None
            row.available_at = row.updated_at = now
            return False

        # 审核提交时复核已有画像底稿版本：仅底稿变化时退回 review 重审，保留提取候选与用量。
        if row.stage == "review":
            if progress.review_result is None:
                raise StoredPayloadError("提交画像审核进度缺少审核结果")
            if not await self._review_base_matches(
                row.character_id, progress.drafts, progress.review_result.base,
            ):
                self._reset_review(row, progress)
                row.state = Phase.READY.value
                row.lease_until = None
                row.available_at = row.updated_at = now
                return False

        # 有候选时在 publish 阶段原子落库、推进目录快照并标记本批全部来源窗口完成。
        if row.stage == "generate" and not progress.has_candidates:
            await self._mark_windows_completed(row, pending, now)
        elif row.stage == "publish":
            published = await UserProfilePublication(self._session).run(row, progress, now)
            if not published:
                self._reset_review(row, progress)
                row.state = Phase.READY.value
                row.lease_until = None
                row.available_at = row.updated_at = now
                return False
            await self._mark_windows_completed(row, pending, now)
        return True

    async def _mark_windows_completed(
        self, row: MemoryJobRow, window_ids: tuple[str, ...], now: datetime,
    ) -> None:
        """在当前事务内标记本批实际覆盖的全部画像窗口。

        Args:
            row: 完成补偿的任务。
            window_ids: 已核对的来源窗口。
            now: 写入完成标记的时间。
        """
        job = MemoryJobRow
        result = await self._session.execute(
            update(job).where(
                job.job_type == self.task_kind,
                job.character_id == row.character_id,
                job.target_key == row.target_key,
                job.scope == row.scope,
                job.window_id.in_(window_ids),
                job.completed_by.is_(None),
            ).values(completed_by=row.job_id, updated_at=now)
        )
        if result.rowcount != len(window_ids):
            raise StoredPayloadError("画像完成标记与取材窗口数量不符")
