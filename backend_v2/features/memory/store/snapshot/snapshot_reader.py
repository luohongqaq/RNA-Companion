"""为快照目录和详情查询提供一致的可见性与正文校验规则。

仓储提供读会话。每次查询先校验角色目录版本，再按区间行锁定的正文版本读取。
同一回合内的模型等待和跨页调用均不占用本次会话。
"""

from datetime import date

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.memory import (
    DailyMemoryDetail, EventCardMemoryDetail, MemorySnapshotVersion,
    SnapshotUnavailableError, TopicMemoryDetail, UserProfileDetail, UserProfileListItem,
    UserProfileCategory, UserProfileStatus,
)
from shared.errors import InvalidInputError, NotFoundError, StoredPayloadError

from ...domain.daily.document import DailyDocument
from ...domain.event.card import EventCard
from ...domain.index_representation import version_key
from ...domain.profile.document import UserProfileDocument
from ...domain.retrieval import SnapshotIndexVersions
from ...domain.snapshot import SnapshotMemoryType
from ...domain.topic.document import TopicDocument
from ..orm_models import MemoryDocumentVersionRow, MemorySnapshotRow, MemorySnapshotVersionRow


class SnapshotReader:
    """在仓储提供的会话内读取指定版本的独立记忆。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定目录区间和历史正文共用的读会话。

        Args:
            session: 由仓储管理的异步只读会话。
        """
        self._session = session

    async def read_version(self, character_id: str) -> MemorySnapshotVersion:
        """读取角色目录的可用版本范围，尚未发布的角色返回空目录版本 0。

        Args:
            character_id: 所属角色标识。

        Returns:
            角色的目录版本水位与最早可读下限。
        """
        row = await self._session.get(MemorySnapshotVersionRow, character_id)
        if row is None:
            return MemorySnapshotVersion(character_id=character_id, current_version=0, oldest_available_version=0)
        return MemorySnapshotVersion(
            character_id=character_id, current_version=row.current_version,
            oldest_available_version=row.oldest_available_version,
        )

    async def ensure_readable(self, character_id: str, snapshot_version: int) -> None:
        """校验请求版本仍在可完整读取的范围内，包括空目录版本 0。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 待校验的目录快照版本号。

        Raises:
            InvalidInputError: 版本号不是非负整数。
            SnapshotUnavailableError: 版本已回收或尚未发布。
        """
        if type(snapshot_version) is not int or snapshot_version < 0:
            raise InvalidInputError("目录快照版本号必须为非负整数。")
        versions = await self.read_version(character_id)
        if not versions.oldest_available_version <= snapshot_version <= versions.current_version:
            raise SnapshotUnavailableError(
                f"角色 {character_id} 的目录快照版本 {snapshot_version} 不可用"
                f"（当前可读范围 {versions.oldest_available_version}..{versions.current_version}）。"
            )

    @staticmethod
    def _visible_documents(character_id: str, snapshot_version: int, memory_type: SnapshotMemoryType) -> Select:
        """按左闭右开区间读取独立文档，排除只用于间接命中主题的关联卡。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            memory_type: 待查询的记忆类型。

        Returns:
            已关联版本表并带可见区间条件的 SQLAlchemy 查询语句。
        """
        snapshot = MemorySnapshotRow
        document_version = MemoryDocumentVersionRow
        # 外连接保留正文丢失的目录项，避免翻页时静默漏掉一项。
        return (
            select(snapshot, document_version)
            .outerjoin(document_version, (
                (document_version.document_id == snapshot.document_id)
                & (document_version.revision == snapshot.revision)
                & (document_version.kind == memory_type.value)
            ))
            .where(
                snapshot.character_id == character_id,
                snapshot.memory_type == memory_type.value,
                snapshot.linked_topic_id.is_(None),
                snapshot.valid_from <= snapshot_version,
                or_(snapshot.valid_until.is_(None), snapshot.valid_until > snapshot_version),
            )
        )

    async def read_index_versions(self, character_id: str, snapshot_version: int) -> SnapshotIndexVersions:
        """在向量检索之前固定两路可见版本，不加载正文。

        Args:
            character_id: 本轮角色。
            snapshot_version: 本轮固定的目录版本。

        Returns:
            仅包含独立事件卡与正式主题的版本键。
        """
        await self.ensure_readable(character_id, snapshot_version)
        versions = {}
        for kind in (SnapshotMemoryType.EVENT, SnapshotMemoryType.TOPIC):
            query = self._visible_documents(character_id, snapshot_version, kind)
            rows = await self._session.execute(query.with_only_columns(
                MemorySnapshotRow.document_id, MemorySnapshotRow.revision,
            ))
            versions[kind] = tuple(version_key(document_id, revision) for document_id, revision in rows)
        return SnapshotIndexVersions(versions[SnapshotMemoryType.EVENT], versions[SnapshotMemoryType.TOPIC])

    async def read_document_version(
        self, character_id: str, snapshot_version: int, memory_type: SnapshotMemoryType, document_id: str,
    ) -> tuple[MemorySnapshotRow, MemoryDocumentVersionRow]:
        """读取指定目录项和对应正文，区分无权阅读与历史正文缺失。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            memory_type: 目录中的记忆类型。
            document_id: 待展开的正式文档标识。

        Returns:
            该快照内生效的区间行及其正文版本行。
        """
        await self.ensure_readable(character_id, snapshot_version)
        statement = self._visible_documents(character_id, snapshot_version, memory_type)
        result = await self._session.execute(statement.where(MemorySnapshotRow.document_id == document_id))
        row = result.one_or_none()
        if row is None:
            raise NotFoundError(f"文档 {document_id} 在快照版本 {snapshot_version} 中不存在")
        return self._require_document_version(*row)

    @staticmethod
    def _active_profiles(statement: Select) -> Select:
        """按快照锁定的版本过滤归档画像，保留缺失正文的行供上层报告错误。"""
        document = MemoryDocumentVersionRow
        status = func.json_extract(document.document_json, "$.status")
        return statement.where(or_(status.is_(None), status == UserProfileStatus.ACTIVE.value))

    async def count_user_profiles_by_category(
        self, character_id: str, snapshot_version: int,
    ) -> dict[UserProfileCategory, int]:
        """在数据库中按历史版本的栏目分组，避免读取全部画像和证据。

        Args:
            character_id: 画像所属角色。
            snapshot_version: 本轮召回固定的目录版本。

        Returns:
            各非空栏目的有效条数。
        """
        await self.ensure_readable(character_id, snapshot_version)
        if snapshot_version == 0:
            return {}
        # 主表的栏目可能已经改过，统计和翻页必须使用同一版正文。
        visible = self._visible_documents(character_id, snapshot_version, SnapshotMemoryType.PROFILE)
        category = func.json_extract(MemoryDocumentVersionRow.document_json, "$.category")
        statement = self._active_profiles(visible).with_only_columns(category, func.count()).group_by(category)
        counts = {}
        for value, count in await self._session.execute(statement):
            if value is None:
                raise SnapshotUnavailableError("快照缺少用户画像正文或栏目")
            counts[UserProfileCategory(value)] = count
        return counts

    async def read_page(
        self, character_id: str, snapshot_version: int, memory_type: SnapshotMemoryType, limit: int,
        *, cursor: tuple[date, str] | None, start_date: date | None = None, end_date: date | None = None,
        verify_version: bool = True, profile_category: UserProfileCategory | None = None,
    ) -> tuple[list[tuple[MemorySnapshotRow, MemoryDocumentVersionRow]], bool]:
        """按固定版本取一页目录和正文，排序值相同时按文档 ID 倒序。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            memory_type: 决定日期字段和可见范围的记忆类型。
            limit: 实际交付的条数上限。
            cursor: 上页最后一项的日期或更新时间及文档标识。
            start_date: 日记或事件的起始日期，含当天。
            end_date: 日记或事件的结束日期，含当天。
            verify_version: 是否在本次分页前校验快照版本范围；同一读事务内连续分批扫描时可仅首批校验。
            profile_category: 画像目录按历史栏目筛选，先过滤再计算分页位置。

        Returns:
            本页区间和正文版本对，以及是否还有下一页。
        """
        if verify_version:
            await self.ensure_readable(character_id, snapshot_version)
        snapshot = MemorySnapshotRow
        statement = self._visible_documents(character_id, snapshot_version, memory_type)
        if memory_type == SnapshotMemoryType.PROFILE:
            statement = self._active_profiles(statement)
            if profile_category is not None:
                category = func.json_extract(MemoryDocumentVersionRow.document_json, "$.category")
                statement = statement.where(or_(category.is_(None), category == profile_category.value))
        if start_date is not None:
            statement = statement.where(snapshot.memory_date >= start_date)
        if end_date is not None:
            statement = statement.where(snapshot.memory_date <= end_date)

        # 主题与用户画像不绑定单一获知日，均按当时的更新时间倒序翻页。
        order_column = (
            snapshot.updated_at
            if memory_type in (SnapshotMemoryType.TOPIC, SnapshotMemoryType.PROFILE)
            else snapshot.memory_date
        )
        if cursor is not None:
            last_value, last_id = cursor
            statement = statement.where(or_(
                order_column < last_value,
                (order_column == last_value) & (snapshot.document_id < last_id),
            ))
        # 额外的一行只判断是否还有下一页，不参与本页游标计算。
        rows = (await self._session.execute(
            statement.order_by(order_column.desc(), snapshot.document_id.desc()).limit(limit + 1)
        )).all()
        return [self._require_document_version(*row) for row in rows[:limit]], len(rows) > limit

    @staticmethod
    def _require_document_version(
        snapshot: MemorySnapshotRow, document_version: MemoryDocumentVersionRow | None,
    ) -> tuple[MemorySnapshotRow, MemoryDocumentVersionRow]:
        """检查目录锁定的正文是否存在，禁止用最新版本替代。

        Args:
            snapshot: 本快照中生效的目录区间行。
            document_version: 外连接查到的历史正文版本行。

        Returns:
            确认非空的 `(目录区间行, 历史正文版本行)` 元组。

        Raises:
            SnapshotUnavailableError: 历史正文版本缺失。
        """
        if document_version is None:
            raise SnapshotUnavailableError(f"快照缺少文档 {snapshot.document_id}@{snapshot.revision} 的历史正文版本")
        return snapshot, document_version

    async def read_daily_by_date(
        self, character_id: str, snapshot_version: int, memory_date: date,
    ) -> tuple[MemorySnapshotRow, MemoryDocumentVersionRow] | None:
        """按归属日期读取快照内单篇正式日记，当天无日记时返回 None。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            memory_date: 目标日记归属日期。

        Returns:
            当天生效的区间行及正文版本行；当天无日记时返回 None。

        Raises:
            SnapshotUnavailableError: 快照版本不可用，或目录存在但历史正文缺失。
        """
        await self.ensure_readable(character_id, snapshot_version)
        statement = self._visible_documents(character_id, snapshot_version, SnapshotMemoryType.DAILY)
        result = await self._session.execute(statement.where(MemorySnapshotRow.memory_date == memory_date))
        row = result.one_or_none()
        if row is None:
            return None
        return self._require_document_version(*row)

    @classmethod
    def build_daily_detail(
        cls, snapshot: MemorySnapshotRow, document_version: MemoryDocumentVersionRow,
    ) -> DailyMemoryDetail:
        """解析并校验历史日记正文，组装不含内部证据的公开详情。

        Args:
            snapshot: 本快照中生效的日记区间行。
            document_version: 对应正文版本行。

        Returns:
            通过指纹校验的日记公开详情。
        """
        document = cls.parse_daily(document_version)
        assert snapshot.memory_date is not None
        return DailyMemoryDetail(
            document_id=snapshot.document_id,
            character_id=snapshot.character_id,
            memory_date=snapshot.memory_date,
            title=document.title,
            revision=snapshot.revision,
            updated_at=snapshot.updated_at,
            document=document.to_public_content(),
        )

    @classmethod
    def build_event_card_detail(
        cls, snapshot: MemorySnapshotRow, document_version: MemoryDocumentVersionRow,
    ) -> EventCardMemoryDetail:
        """解析并校验历史事件卡正文，组装不含内部证据的公开详情。

        Args:
            snapshot: 本快照中生效的事件卡区间行。
            document_version: 对应正文版本行。

        Returns:
            已排除被更正条目与内部证据的独立事件卡公开详情。
        """
        card = cls.parse_event_card(snapshot, document_version)
        assert snapshot.memory_date is not None
        return EventCardMemoryDetail(
            document_id=snapshot.document_id,
            character_id=snapshot.character_id,
            title=card.name,
            acquire_date=snapshot.memory_date,
            revision=snapshot.revision,
            updated_at=snapshot.updated_at,
            document=card.to_public_content(snapshot.memory_date),
        )

    @classmethod
    def build_topic_detail(
        cls, snapshot: MemorySnapshotRow, document_version: MemoryDocumentVersionRow,
    ) -> TopicMemoryDetail:
        """解析并校验历史主题正文，组装不含内部证据的公开详情。

        Args:
            snapshot: 本快照中生效的主题区间行。
            document_version: 对应正文版本行。

        Returns:
            仅含有效可见条目与可见分段的主题公开详情。
        """
        document = cls.parse_topic(snapshot, document_version)
        return TopicMemoryDetail(
            document_id=snapshot.document_id,
            character_id=snapshot.character_id,
            title=document.name,
            revision=snapshot.revision,
            updated_at=snapshot.updated_at,
            document=document.to_public_content(),
        )

    @classmethod
    def build_user_profile_list_item(
        cls, snapshot: MemorySnapshotRow, document_version: MemoryDocumentVersionRow,
    ) -> UserProfileListItem:
        """解析并校验历史画像正文，组装目录分页项。

        Args:
            snapshot: 本快照中生效的画像区间行。
            document_version: 对应正文版本行。

        Returns:
            通过归属与指纹校验的用户画像目录项。
        """
        document = cls.parse_profile(snapshot, document_version)
        return UserProfileListItem(
            document_id=snapshot.document_id,
            category=document.category,
            name=document.name,
            statement=document.statement,
            usage_scenarios=document.usage_scenarios,
            status=document.status,
            revision=snapshot.revision,
            acquired_at=document.acquired_at,
            updated_at=snapshot.updated_at,
        )

    @classmethod
    def build_user_profile_detail(
        cls, snapshot: MemorySnapshotRow, document_version: MemoryDocumentVersionRow,
    ) -> UserProfileDetail:
        """解析并校验历史画像正文，组装完整公开详情。

        Args:
            snapshot: 本快照中生效的画像区间行。
            document_version: 对应正文版本行。

        Returns:
            通过归属与指纹校验的用户画像公开详情。
        """
        document = cls.parse_profile(snapshot, document_version)
        return UserProfileDetail(
            document_id=snapshot.document_id,
            character_id=snapshot.character_id,
            category=document.category,
            name=document.name,
            status=document.status,
            revision=snapshot.revision,
            acquired_at=document.acquired_at,
            updated_at=snapshot.updated_at,
            document=document.to_public_content(),
        )

    async def read_all_visible(
        self, character_id: str, snapshot_version: int, memory_type: SnapshotMemoryType,
    ) -> list[tuple[MemorySnapshotRow, MemoryDocumentVersionRow]]:
        """读取固定快照下某类记忆的全部独立可见记录与正文版本。

        Args:
            character_id: 所属角色标识。
            snapshot_version: 本轮固定的目录版本。
            memory_type: 目标记忆类型。

        Returns:
            所有可见 `(区间行, 正文版本行)` 列表，空目录版本 0 返回空列表。
        """
        await self.ensure_readable(character_id, snapshot_version)
        if snapshot_version == 0:
            return []
        statement = self._visible_documents(character_id, snapshot_version, memory_type)
        rows = (await self._session.execute(statement)).all()
        return [self._require_document_version(*row) for row in rows]

    @staticmethod
    def parse_daily(document_version: MemoryDocumentVersionRow) -> DailyDocument:
        """还原日记，用该正文版本自身的指纹核对内容。

        Args:
            document_version: 历史日记正文版本行。

        Returns:
            通过指纹校验的 DailyDocument 对象。

        Raises:
            StoredPayloadError: 正文内容与版本记录的内容指纹不一致。
        """
        document = DailyDocument.from_stored(document_version.document_json)
        if document.content_hash() != document_version.content_hash:
            raise StoredPayloadError(f"正式日记 {document_version.document_id}@{document_version.revision} 内容指纹不一致")
        return document

    @staticmethod
    def parse_event_card(snapshot: MemorySnapshotRow, document_version: MemoryDocumentVersionRow) -> EventCard:
        """还原事件卡并核对其标识、角色归属和正文指纹。

        Args:
            snapshot: 本快照中生效的事件卡区间行。
            document_version: 对应事件卡历史正文版本行。

        Returns:
            通过归属与指纹校验的 EventCard 对象。

        Raises:
            StoredPayloadError: 归属不符或正文内容指纹不一致。
        """
        card = EventCard.from_stored(document_version.document_json)
        if card.card_id != snapshot.document_id or card.character_id != snapshot.character_id:
            raise StoredPayloadError(f"事件卡 {snapshot.document_id}@{snapshot.revision} 归属与目录不一致")
        if card.content_hash() != document_version.content_hash:
            raise StoredPayloadError(f"事件卡 {snapshot.document_id}@{snapshot.revision} 内容指纹不一致")
        return card

    @staticmethod
    def parse_topic(snapshot: MemorySnapshotRow, document_version: MemoryDocumentVersionRow) -> TopicDocument:
        """还原主题并核对其标识、角色归属和正文指纹。

        Args:
            snapshot: 本快照中生效的主题区间行。
            document_version: 对应主题历史正文版本行。

        Returns:
            通过归属与指纹校验的 TopicDocument 对象。

        Raises:
            StoredPayloadError: 归属不符或正文内容指纹不一致。
        """
        document = TopicDocument.from_stored(document_version.document_json)
        if document.topic_id != snapshot.document_id or document.character_id != snapshot.character_id:
            raise StoredPayloadError(f"主题 {snapshot.document_id}@{snapshot.revision} 归属与目录不一致")
        if document.content_hash() != document_version.content_hash:
            raise StoredPayloadError(f"主题 {snapshot.document_id}@{snapshot.revision} 内容指纹不一致")
        return document

    @staticmethod
    def parse_profile(snapshot: MemorySnapshotRow, document_version: MemoryDocumentVersionRow) -> UserProfileDocument:
        """还原用户画像并核对其标识、角色归属和正文指纹。

        Args:
            snapshot: 本快照中生效的画像区间行。
            document_version: 对应画像历史正文版本行。

        Returns:
            通过归属与指纹校验的 `UserProfileDocument` 对象。

        Raises:
            StoredPayloadError: 归属不符或正文内容指纹不一致。
        """
        document = UserProfileDocument.from_stored(document_version.document_json)
        if document.fact_id != snapshot.document_id or document.character_id != snapshot.character_id:
            raise StoredPayloadError(f"用户画像 {snapshot.document_id}@{snapshot.revision} 归属与目录不一致")
        if document.content_hash() != document_version.content_hash:
            raise StoredPayloadError(f"用户画像 {snapshot.document_id}@{snapshot.revision} 内容指纹不一致")
        return document
