"""在同一只读会话内读取指定角色的全部当前有效用户画像及其正式版本号。

由 `SQLiteMemoryStore.read_active_user_profiles()` 调用，为 10.3b 审核阶段一次性
锁定全部 7 个栏目的有效画像底稿与正文，逐条核对角色归属、状态与内容指纹。
"""

from collections.abc import Sequence

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import UserProfileCategory, UserProfileStatus
from shared.errors import StoredPayloadError

from ...domain.profile.document import UserProfileDocument
from ...domain.profile.review import PublishedUserProfile
from ...domain.snapshot import SnapshotMemoryType
from ..orm_models import MemoryDocumentVersionRow, UserProfileFactRow


class ActiveUserProfilesReading:
    """在单次只读查询中加载指定角色的全部有效用户画像与当前版本正文。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定由仓储管理的只读异步会话。

        Args:
            session: 当前只读会话。
        """
        self._session = session

    async def run(
        self,
        character_id: str,
        *,
        categories: Sequence[UserProfileCategory] | None = None,
    ) -> tuple[PublishedUserProfile, ...]:
        """读取角色全部（或指定栏目下）`status='active'` 的画像及锁定版本正文，逐条校验指纹。

        Args:
            character_id: 所属角色标识。
            categories: 可选限定的栏目序列；为 None 时读取该角色全部 7 个栏目。

        Returns:
            按 `(category, acquired_at DESC, fact_id)` 排列的有效画像元组；
            零画像时返回空元组。

        Raises:
            StoredPayloadError: 当前版本正文缺失、角色归属不符或内容指纹不一致。
        """
        fact = UserProfileFactRow
        version = MemoryDocumentVersionRow
        conditions = [
            fact.character_id == character_id,
            fact.status == UserProfileStatus.ACTIVE.value,
        ]
        if categories is not None:
            category_values = tuple(dict.fromkeys(cat.value for cat in categories))
            if not category_values:
                return ()
            conditions.append(fact.category.in_(category_values))

        rows = (await self._session.execute(
            select(fact, version)
            .outerjoin(
                version,
                and_(
                    version.document_id == fact.fact_id,
                    version.revision == fact.current_revision,
                    version.kind == SnapshotMemoryType.PROFILE.value,
                ),
            )
            .where(*conditions)
            .order_by(fact.category.asc(), fact.acquired_at.desc(), fact.fact_id.asc())
        )).all()

        profiles: list[PublishedUserProfile] = []
        for fact_row, version_row in rows:
            if version_row is None:
                raise StoredPayloadError(
                    f"用户画像 {fact_row.fact_id}@{fact_row.current_revision} 缺少正式正文版本"
                )
            document = UserProfileDocument.from_stored(version_row.document_json)
            if (
                document.fact_id != fact_row.fact_id
                or document.character_id != character_id
                or document.status is not UserProfileStatus.ACTIVE
            ):
                raise StoredPayloadError(
                    f"用户画像 {fact_row.fact_id}@{fact_row.current_revision} 归属或状态不一致"
                )
            expected_hash = document.content_hash()
            if expected_hash != fact_row.content_hash or expected_hash != version_row.content_hash:
                raise StoredPayloadError(
                    f"用户画像 {fact_row.fact_id}@{fact_row.current_revision} 内容指纹不一致"
                )
            profiles.append(
                PublishedUserProfile(
                    fact_id=fact_row.fact_id,
                    revision=fact_row.current_revision,
                    document=document,
                )
            )
        return tuple(profiles)
