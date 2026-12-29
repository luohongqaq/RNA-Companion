"""在单笔写事务内发布审核通过的用户画像变更并推进 MVCC 目录快照。

由 `UserProfileJobRules.commit_stage()` 在 `stage == "publish"` 时调用，与任务状态推进
和窗口完成标记共用同一 SQLite 写事务。发布前复核涉及栏目的有效画像底稿版本：
若并发期间底稿已变化，返回 False 让任务仅退回 `review` 重审，绝不覆盖并发写入；
若本次审核结果为空操作（`documents == ()`），不升版本号也不空推目录快照。
"""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import UserProfileStatus
from shared.errors import StoredPayloadError
from shared.time import BackendTime

from ...domain.profile.progress import UserProfileJobProgress
from ...domain.profile.review import UserProfileReviewBase, collect_involved_categories
from ...domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from ..orm_models import MemoryDocumentVersionRow, MemoryJobRow, UserProfileFactRow
from ..snapshot.update_snapshot import SnapshotUpdating
from .read_active_user_profiles import ActiveUserProfilesReading


class UserProfilePublication:
    """将审核结果中的 4 类变更原子写入主表、不可变正文表与 MVCC 快照。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定与阶段提交共用的异步写会话。

        Args:
            session: 由仓储管理事务边界的写会话。
        """
        self._session = session

    async def run(
        self,
        row: MemoryJobRow,
        progress: UserProfileJobProgress,
        now: datetime,
    ) -> bool:
        """核对底稿版本并发布本批全部画像文档变更。

        Args:
            row: 已通过租约与代次核对的运行中画像任务。
            progress: 携带 `review_source` 与 `review_result` 的任务进度。
            now: 本次发布的统一时间戳（UTC）。

        Returns:
            发布成功（含空操作）返回 True；底稿已变化返回 False 触发重审。

        Raises:
            StoredPayloadError: 进度缺少审核结果或待发布文档归属与任务不符。
        """
        if progress.review_source is None or progress.review_result is None:
            raise StoredPayloadError("发布用户画像缺少审核结果")
        review_result = progress.review_result
        character_id = row.character_id

        # 1. 发布前复核涉及栏目的当前有效画像版本基线，防止并发写入被旧审核覆盖。
        involved_categories = collect_involved_categories(progress.drafts)
        current_profiles = await ActiveUserProfilesReading(self._session).run(
            character_id,
            categories=involved_categories if involved_categories else None,
        )
        current_base = UserProfileReviewBase.from_revisions(
            {item.fact_id: item.revision for item in current_profiles}
        )
        if current_base != review_result.base:
            return False

        # 空操作（审核确认无需变更）：直接通过，不写版本表也不空推快照版本号。
        if not review_result.documents:
            return True

        utc_now = BackendTime.utc(now)
        base_revisions = dict(review_result.base.revisions)
        snapshot_changes: list[MemorySnapshotChange] = []

        # 2. 按审核展开的待写正文逐条更新主表指针并追加不可变版本。
        for document in review_result.documents:
            if document.character_id != character_id:
                raise StoredPayloadError("待发布用户画像与任务角色不符")
            content_hash = document.content_hash()
            base_revision = base_revisions.get(document.fact_id)

            if base_revision is None:
                # 新增画像（add）：首次写入主表与 rev=1 不可变正文。
                if document.status is not UserProfileStatus.ACTIVE:
                    raise StoredPayloadError("新增用户画像必须为 active 状态")
                self._session.add(UserProfileFactRow(
                    fact_id=document.fact_id,
                    character_id=character_id,
                    category=document.category.value,
                    name=document.name,
                    status=document.status.value,
                    current_revision=1,
                    content_hash=content_hash,
                    first_seen_at=document.acquired_at,
                    acquired_at=document.acquired_at,
                    created_at=utc_now,
                    updated_at=utc_now,
                ))
                self._session.add(MemoryDocumentVersionRow(
                    document_id=document.fact_id,
                    revision=1,
                    kind=SnapshotMemoryType.PROFILE.value,
                    parent_revision=None,
                    content_hash=content_hash,
                    document_json=document.to_json(),
                    format_version=document.format_version,
                    job_id=row.job_id,
                    created_at=utc_now,
                ))
                snapshot_changes.append(MemorySnapshotChange(
                    memory_type=SnapshotMemoryType.PROFILE,
                    document_id=document.fact_id,
                    revision=1,
                    updated_at=document.acquired_at,
                ))
                continue

            # 已有画像变更（revise / archive / merge 主条与退役来源条）。
            existing = await self._session.get(UserProfileFactRow, document.fact_id)
            if (
                existing is None
                or existing.character_id != character_id
                or existing.status != UserProfileStatus.ACTIVE.value
                or existing.current_revision != base_revision
            ):
                return False

            next_revision = base_revision + 1
            existing.category = document.category.value
            existing.name = document.name
            existing.status = document.status.value
            existing.current_revision = next_revision
            existing.content_hash = content_hash
            existing.acquired_at = document.acquired_at
            existing.updated_at = utc_now

            self._session.add(MemoryDocumentVersionRow(
                document_id=document.fact_id,
                revision=next_revision,
                kind=SnapshotMemoryType.PROFILE.value,
                parent_revision=base_revision,
                content_hash=content_hash,
                document_json=document.to_json(),
                format_version=document.format_version,
                job_id=row.job_id,
                created_at=utc_now,
            ))

            if document.status is UserProfileStatus.ACTIVE:
                snapshot_changes.append(MemorySnapshotChange(
                    memory_type=SnapshotMemoryType.PROFILE,
                    document_id=document.fact_id,
                    revision=next_revision,
                    updated_at=document.acquired_at,
                ))
            else:
                # 归档或被合并退役的画像退出活跃快照区间，在线目录不再可见。
                snapshot_changes.append(MemorySnapshotChange(
                    memory_type=SnapshotMemoryType.PROFILE,
                    document_id=document.fact_id,
                    revision=None,
                ))

        # 3. 同一事务内原子推进该角色的 MVCC 目录快照版本号。
        await SnapshotUpdating(self._session).run(character_id, snapshot_changes, utc_now)
        return True
