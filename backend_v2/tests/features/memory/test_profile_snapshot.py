"""验证用户画像领域模型、V20 迁移及按栏目固定快照只读查询。"""

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from contracts.memory import (
    UserProfileCategory,
    UserProfileListRequest,
    UserProfileOperation,
    UserProfileStatus,
)
from features.memory import MEMORY_SCHEMA, MemorySnapshotService, SQLiteMemoryStore, migrate
from features.memory.domain.profile.document import UserProfileDocument
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.store.orm_models import (
    MemoryDailyRow,
    MemoryDocumentVersionRow,
    MemorySnapshotRow,
    MemorySnapshotVersionRow,
    UserProfileFactRow,
)
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from infrastructure.sqlite import ModuleSchema, SchemaMigrator, open_sqlite
from shared.errors import InvalidInputError, NotFoundError


def _ts(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 4, 10, hour, minute, tzinfo=timezone.utc)


def _schema_up_to(version: int) -> ModuleSchema:
    return ModuleSchema(name=MEMORY_SCHEMA.name, versions=MEMORY_SCHEMA.versions[:version])


def _make_profile_doc(
    *,
    fact_id: str,
    character_id: str = "char-1",
    category: UserProfileCategory = UserProfileCategory.HABITS_ROUTINES,
    name: str = "深夜写代码习惯",
    statement: str = "用户习惯在深夜处理复杂开发任务。",
    acquired_at: datetime | None = None,
    status: UserProfileStatus = UserProfileStatus.ACTIVE,
    operation: UserProfileOperation = UserProfileOperation.ADD,
    rationale: str | None = "白天会议较多，夜间更专注。",
    usage_scenarios: tuple[str, ...] = ("讨论熬夜或工作节奏时参考",),
    evidence_quotes: tuple[str, ...] = ("我一般晚上十一点后才开始写核心代码",),
    evidence_turn_ids: tuple[str, ...] = ("turn-1",),
    source_window_id: str | None = "win-1",
    change_reason: str | None = "首次提取用户作息习惯。",
) -> UserProfileDocument:
    return UserProfileDocument(
        fact_id=fact_id,
        character_id=character_id,
        category=category,
        name=name,
        statement=statement,
        acquired_at=acquired_at or _ts(10),
        rationale=rationale,
        usage_scenarios=usage_scenarios,
        evidence_quotes=evidence_quotes,
        evidence_turn_ids=evidence_turn_ids,
        status=status,
        operation=operation,
        change_reason=change_reason,
        source_window_id=source_window_id,
    )


def test_user_profile_document_roundtrip_and_public_rendering():
    document = _make_profile_doc(fact_id="pf-1", acquired_at=_ts(10, 30))

    serialized = document.to_json()
    restored = UserProfileDocument.from_stored(serialized)
    assert restored == document
    assert restored.content_hash() == document.content_hash()
    assert restored.acquired_at == _ts(10, 30)

    content = document.to_public_content()
    rendered = content.render()
    assert "深夜写代码习惯" in rendered
    assert "用户习惯在深夜处理复杂开发任务。" in rendered
    assert "白天会议较多" in rendered
    assert "讨论熬夜或工作节奏时参考" in rendered
    assert "晚上十一点后" not in rendered

    line = content.render_directory_line()
    assert "作息与行为习惯" in line
    assert "深夜写代码习惯" in line


async def test_v19_to_v20_migration_preserves_existing_memories_and_enables_profiles(tmp_path):
    async with open_sqlite(tmp_path / "v19_to_v20.db") as db:
        await SchemaMigrator(db).apply((_schema_up_to(19),))

        async with db.transaction() as session:
            session.add(MemoryDailyRow(
                document_id="daily-1", character_id="char-1", memory_date=date(2026, 4, 1),
                title="四月一日", current_revision=1, content_hash="h-d1",
                published_at=_ts(9), created_at=_ts(9), updated_at=_ts(9),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="daily-1", revision=1, kind="daily", parent_revision=None,
                content_hash="h-d1", document_json={"title": "四月一日"}, format_version=1,
                created_at=_ts(9),
            ))
            session.add(MemorySnapshotVersionRow(
                character_id="char-1", current_version=1, oldest_available_version=1,
                updated_at=_ts(9),
            ))
            session.add(MemorySnapshotRow(
                character_id="char-1", memory_type="daily", document_id="daily-1",
                revision=1, valid_from=1, valid_until=None, memory_date=date(2026, 4, 1),
                updated_at=_ts(9),
            ))

        # 升级到 V20
        await migrate(db)

        async with db.db_session() as session:
            daily_versions = (await session.scalars(
                select(MemoryDocumentVersionRow).where(MemoryDocumentVersionRow.document_id == "daily-1")
            )).all()
            assert len(daily_versions) == 1
            assert daily_versions[0].content_hash == "h-d1"

            snapshots = (await session.scalars(
                select(MemorySnapshotRow).where(MemorySnapshotRow.character_id == "char-1")
            )).all()
            assert len(snapshots) == 1
            assert snapshots[0].memory_type == "daily"

        # 确认 V20 可写入 user_profile_facts + kind='profile' + memory_type='profile'
        doc = _make_profile_doc(fact_id="pf-migrated", acquired_at=_ts(10, 15))
        async with db.transaction() as session:
            session.add(UserProfileFactRow(
                fact_id="pf-migrated", character_id="char-1",
                category=doc.category.value, name=doc.name, status=doc.status.value,
                current_revision=1, content_hash=doc.content_hash(),
                first_seen_at=_ts(10, 15), acquired_at=_ts(10, 15),
                created_at=_ts(10, 20), updated_at=_ts(10, 20),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="pf-migrated", revision=1, kind="profile", parent_revision=None,
                content_hash=doc.content_hash(), document_json=doc.to_json(), format_version=1,
                created_at=_ts(10, 20),
            ))
            await SnapshotUpdating(session).run(
                "char-1",
                (
                    MemorySnapshotChange(
                        memory_type=SnapshotMemoryType.PROFILE,
                        document_id="pf-migrated",
                        revision=1,
                        updated_at=_ts(10, 15),
                    ),
                ),
                now=_ts(10, 20),
            )

        service = MemorySnapshotService(SQLiteMemoryStore(db))
        detail = await service.get_snapshot_user_profile("char-1", 2, "pf-migrated")
        assert detail.document_id == "pf-migrated"
        assert detail.category is UserProfileCategory.HABITS_ROUTINES
        assert detail.status is UserProfileStatus.ACTIVE
        assert detail.acquired_at == _ts(10, 15)
        # read_snapshot_coverage 忽略 profile 行不报错
        coverage = await service.read_snapshot_coverage("char-1", 2)
        assert coverage.daily_count == 1
        assert coverage.event_count == 0
        assert coverage.topic_count == 0


async def _seed_profile_versions(db):
    """写入三个快照版本的画像演变数据供 MVCC 与按栏目分页查询测试。"""
    doc1_v1 = _make_profile_doc(
        fact_id="pf-1",
        category=UserProfileCategory.HABITS_ROUTINES,
        name="熬夜写代码",
        statement="用户经常熬夜写代码。",
        acquired_at=_ts(10),
        operation=UserProfileOperation.ADD,
        change_reason="首次记录作息习惯。",
    )
    doc2_v1 = _make_profile_doc(
        fact_id="pf-2",
        category=UserProfileCategory.COMMUNICATION_STYLE,
        name="偏好直接给结论",
        statement="用户希望回复先给核心结论再展开细节。",
        acquired_at=_ts(11),
        rationale="节省沟通时间。",
        evidence_quotes=("直接告诉我结论就行",),
        operation=UserProfileOperation.ADD,
        change_reason="首次记录沟通风格。",
    )
    doc1_v2 = _make_profile_doc(
        fact_id="pf-1",
        category=UserProfileCategory.HABITS_ROUTINES,
        name="深夜写代码且喜欢喝冰美式",
        statement="用户习惯深夜写代码，并经常搭配冰美式提神。",
        acquired_at=_ts(12),
        operation=UserProfileOperation.REVISE,
        source_window_id="win-2",
        change_reason="补充了夜间饮品偏好。",
    )
    doc3_v1 = _make_profile_doc(
        fact_id="pf-3",
        category=UserProfileCategory.HABITS_ROUTINES,
        name="周末晨跑",
        statement="用户周六早晨习惯去公园慢跑 5 公里。",
        acquired_at=_ts(13),
        rationale="缓解久坐压力。",
        evidence_quotes=("周六早上跑完五公里很舒服",),
        operation=UserProfileOperation.ADD,
        source_window_id="win-2",
        change_reason="新增周末运动习惯。",
    )
    doc2_v2_archived = _make_profile_doc(
        fact_id="pf-2",
        category=UserProfileCategory.COMMUNICATION_STYLE,
        name="偏好直接给结论",
        statement="用户希望回复先给核心结论再展开细节。",
        acquired_at=_ts(14),
        status=UserProfileStatus.ARCHIVED,
        operation=UserProfileOperation.ARCHIVE,
        source_window_id="win-3",
        change_reason="用户明确表示现在喜欢循序渐进的讲解。",
    )

    async with db.transaction() as session:
        # 快照 V1: pf-1@1, pf-2@1
        for doc in (doc1_v1, doc2_v1):
            session.add(UserProfileFactRow(
                fact_id=doc.fact_id, character_id=doc.character_id,
                category=doc.category.value, name=doc.name, status=doc.status.value,
                current_revision=1, content_hash=doc.content_hash(),
                first_seen_at=doc.acquired_at, acquired_at=doc.acquired_at,
                created_at=doc.acquired_at, updated_at=doc.acquired_at,
            ))
            session.add(MemoryDocumentVersionRow(
                document_id=doc.fact_id, revision=1, kind="profile", parent_revision=None,
                content_hash=doc.content_hash(), document_json=doc.to_json(), format_version=1,
                created_at=doc.acquired_at,
            ))
        await SnapshotUpdating(session).run(
            "char-1",
            (
                MemorySnapshotChange(SnapshotMemoryType.PROFILE, "pf-1", 1, updated_at=doc1_v1.acquired_at),
                MemorySnapshotChange(SnapshotMemoryType.PROFILE, "pf-2", 1, updated_at=doc2_v1.acquired_at),
            ),
            now=_ts(11),
        )

        # 快照 V2: pf-1@2 (revised), pf-3@1 (created)
        pf1_row = await session.get(UserProfileFactRow, "pf-1")
        assert pf1_row is not None
        pf1_row.name = doc1_v2.name
        pf1_row.current_revision = 2
        pf1_row.content_hash = doc1_v2.content_hash()
        pf1_row.acquired_at = doc1_v2.acquired_at
        pf1_row.updated_at = doc1_v2.acquired_at
        session.add(MemoryDocumentVersionRow(
            document_id="pf-1", revision=2, kind="profile", parent_revision=1,
            content_hash=doc1_v2.content_hash(), document_json=doc1_v2.to_json(), format_version=1,
            created_at=doc1_v2.acquired_at,
        ))
        session.add(UserProfileFactRow(
            fact_id="pf-3", character_id="char-1",
            category=doc3_v1.category.value, name=doc3_v1.name, status=doc3_v1.status.value,
            current_revision=1, content_hash=doc3_v1.content_hash(),
            first_seen_at=doc3_v1.acquired_at, acquired_at=doc3_v1.acquired_at,
            created_at=doc3_v1.acquired_at, updated_at=doc3_v1.acquired_at,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id="pf-3", revision=1, kind="profile", parent_revision=None,
            content_hash=doc3_v1.content_hash(), document_json=doc3_v1.to_json(), format_version=1,
            created_at=doc3_v1.acquired_at,
        ))
        await SnapshotUpdating(session).run(
            "char-1",
            (
                MemorySnapshotChange(SnapshotMemoryType.PROFILE, "pf-1", 2, updated_at=doc1_v2.acquired_at),
                MemorySnapshotChange(SnapshotMemoryType.PROFILE, "pf-3", 1, updated_at=doc3_v1.acquired_at),
            ),
            now=_ts(13),
        )

        # 快照 V3: pf-2@2 归档并从活跃快照区间移除（仅保留最新有效画像）
        pf2_row = await session.get(UserProfileFactRow, "pf-2")
        assert pf2_row is not None
        pf2_row.status = UserProfileStatus.ARCHIVED.value
        pf2_row.current_revision = 2
        pf2_row.content_hash = doc2_v2_archived.content_hash()
        pf2_row.acquired_at = doc2_v2_archived.acquired_at
        pf2_row.updated_at = doc2_v2_archived.acquired_at
        session.add(MemoryDocumentVersionRow(
            document_id="pf-2", revision=2, kind="profile", parent_revision=1,
            content_hash=doc2_v2_archived.content_hash(), document_json=doc2_v2_archived.to_json(),
            format_version=1, created_at=doc2_v2_archived.acquired_at,
        ))
        await SnapshotUpdating(session).run(
            "char-1",
            (
                MemorySnapshotChange(SnapshotMemoryType.PROFILE, "pf-2", revision=None),
            ),
            now=_ts(14),
        )


async def test_profile_snapshot_mvcc_isolation(tmp_path):
    async with open_sqlite(tmp_path / "mvcc_profile.db") as db:
        await migrate(db)
        await _seed_profile_versions(db)
        service = MemorySnapshotService(SQLiteMemoryStore(db))

        # V1: 仅可见 pf-1@1 和 pf-2@1，不可见 pf-3
        v1_page = await service.list_snapshot_user_profiles(UserProfileListRequest("char-1", 1))
        assert [(item.document_id, item.revision, item.acquired_at) for item in v1_page.items] == [
            ("pf-2", 1, _ts(11)),
            ("pf-1", 1, _ts(10)),
        ]
        with pytest.raises(NotFoundError):
            await service.get_snapshot_user_profile("char-1", 1, "pf-3")

        counts = await service.count_user_profiles_by_category("char-1", 1)
        assert counts == {item.category: 1 for item in v1_page.items}
        assert sum(counts.values()) == 2

        # V2: pf-1 更新到 rev=2，pf-3 出现，pf-2 仍为 active@1
        v2_page = await service.list_snapshot_user_profiles(UserProfileListRequest("char-1", 2))
        assert [(item.document_id, item.revision, item.status) for item in v2_page.items] == [
            ("pf-3", 1, UserProfileStatus.ACTIVE),
            ("pf-1", 2, UserProfileStatus.ACTIVE),
            ("pf-2", 1, UserProfileStatus.ACTIVE),
        ]

        # V3: pf-2 已归档退出快照，仅保留最新有效画像 pf-3 和 pf-1
        v3_active = await service.list_snapshot_user_profiles(UserProfileListRequest("char-1", 3))
        assert await service.count_user_profiles_by_category("char-1", 3) == {
            UserProfileCategory.HABITS_ROUTINES: 2,
        }
        assert [item.document_id for item in v3_active.items] == ["pf-3", "pf-1"]
        with pytest.raises(NotFoundError):
            await service.get_snapshot_user_profile("char-1", 3, "pf-2")


async def test_profile_snapshot_category_filtering_and_pagination(tmp_path):
    async with open_sqlite(tmp_path / "category_profile.db") as db:
        await migrate(db)
        await _seed_profile_versions(db)
        service = MemorySnapshotService(SQLiteMemoryStore(db))

        # 按栏目读取 + 分页
        page1 = await service.list_snapshot_user_profiles(UserProfileListRequest(
            "char-1", 3, limit=1, category=UserProfileCategory.HABITS_ROUTINES,
        ))
        assert [item.document_id for item in page1.items] == ["pf-3"]
        assert page1.next_cursor is not None

        # 游标绑定栏目，篡改栏目应被拒绝
        with pytest.raises(InvalidInputError):
            await service.list_snapshot_user_profiles(UserProfileListRequest(
                "char-1", 3, limit=1, cursor=page1.next_cursor,
                category=UserProfileCategory.COMMUNICATION_STYLE,
            ))

        page2 = await service.list_snapshot_user_profiles(UserProfileListRequest(
            "char-1", 3, limit=1, cursor=page1.next_cursor,
            category=UserProfileCategory.HABITS_ROUTINES,
        ))
        assert [item.document_id for item in page2.items] == ["pf-1"]
        assert page2.next_cursor is None

        # 已无有效条目的栏目返回空页
        empty_page = await service.list_snapshot_user_profiles(UserProfileListRequest(
            "char-1", 3, category=UserProfileCategory.COMMUNICATION_STYLE,
        ))
        assert empty_page.items == ()
        assert empty_page.next_cursor is None
