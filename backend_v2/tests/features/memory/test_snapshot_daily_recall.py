"""验证 09.2b：只有日记的角色按日期直读、关键词 OR 检索、整篇浏览与长日记续读。"""

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from contracts.memory import KeywordSearchRequest, SnapshotListRequest, SnapshotUnavailableError
from features.memory import build_memory_snapshot_service, migrate
from features.memory.domain.daily.document import (
    IntentionStatus, DailyCommitment, DailyDocument, DailyIntention,
    DailyMoment, DailyProfileFact, DailyReflection, IntentionCertainty,
    IntentionOwner, MomentKind, ProfileFactKind,
)
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.store.orm_models import MemoryDocumentVersionRow
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from infrastructure.sqlite import open_sqlite
from shared.errors import InvalidInputError


def _ts(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 3, 20, hour, minute, tzinfo=timezone.utc)


def _make_daily(
    memory_date: date,
    title: str,
    *,
    moment_text: str = "今天聊得很开心。",
    evidence_quote: str = "这是内部原话，不该被公开检索到。",
    extra_reflections: tuple[str, ...] = (),
) -> DailyDocument:
    return DailyDocument(
        memory_date=memory_date,
        title=title,
        source_window_ids=("window-1",),
        memorable_moments=(
            DailyMoment(
                kind=MomentKind.RELATIONSHIP,
                text=moment_text,
                source_turn_ids=("turn-secret-1",),
                evidence_quotes=(evidence_quote,),
            ),
        ),
        profile_facts=(
            DailyProfileFact(
                kind=ProfileFactKind.PREFERENCE,
                text="喜欢喝拿铁",
                source_turn_ids=("turn-1",),
                evidence_quotes=("拿铁好喝",),
            ),
        ),
        intentions=(
            DailyIntention(
                owner=IntentionOwner.USER,
                certainty=IntentionCertainty.PLAN,
                status=IntentionStatus.OPEN,
                text="周末去书店",
                target_date=date(2026, 3, 22),
                source_turn_ids=("turn-1",),
                evidence_quotes=("周末去书店",),
            ),
        ),
        commitments=(
            DailyCommitment(
                owner=IntentionOwner.CHARACTER,
                status=IntentionStatus.OPEN,
                text="提醒他带伞",
                target_date=date(2026, 3, 21),
                source_turn_ids=("turn-1",),
                evidence_quotes=("我会提醒你带伞",),
            ),
        ),
        reflections=tuple(
            DailyReflection(
                text=reflection_text,
                source_turn_ids=("turn-1",),
                evidence_quotes=("反思原话",),
            )
            for reflection_text in extra_reflections
        ),
    )


async def _publish_dailies(
    database,
    character_id: str,
    entries: list[tuple[str, int, DailyDocument]],
    now: datetime,
) -> int:
    async with database.transaction() as session:
        changes: list[MemorySnapshotChange] = []
        for document_id, revision, document in entries:
            session.add(MemoryDocumentVersionRow(
                document_id=document_id,
                revision=revision,
                kind="daily",
                parent_revision=revision - 1 if revision > 1 else None,
                content_hash=document.content_hash(),
                document_json=document.to_json(),
                format_version=1,
                created_at=now,
            ))
            changes.append(MemorySnapshotChange(
                memory_type=SnapshotMemoryType.DAILY,
                document_id=document_id,
                revision=revision,
                memory_date=document.memory_date,
                updated_at=now,
            ))
        version = await SnapshotUpdating(session).run(character_id, changes, now)
        assert version is not None
        return version


async def test_daily_only_character_reads_by_date_and_lists_full_details(tmp_path):
    """只有日记的角色不依赖向量服务即可按日期直读与整篇分页浏览。"""
    async with open_sqlite(tmp_path / "daily_only.db") as database:
        await migrate(database)
        service = build_memory_snapshot_service(database)

        daily_10 = _make_daily(date(2026, 3, 10), "第一次聊天", moment_text="他说平时叫小名就好。")
        daily_12 = _make_daily(date(2026, 3, 12), "周末电影", moment_text="一起讨论了科幻电影。")
        daily_15 = _make_daily(date(2026, 3, 15), "深夜长谈", moment_text="聊起未来的打算。")
        version = await _publish_dailies(
            database,
            "character_01",
            [("daily_01", 1, daily_10), ("daily_02", 1, daily_12), ("daily_03", 1, daily_15)],
            _ts(10),
        )
        assert version == 1

        # 1. 按确切日期直读：存在返回完整详情，无日记的日期返回 None
        detail_15 = await service.get_snapshot_daily_by_date("character_01", version, date(2026, 3, 15))
        assert detail_15 is not None
        assert detail_15.document_id == "daily_03"
        assert detail_15.render() == daily_15.render(include_evidence=False)

        missing_day = await service.get_snapshot_daily_by_date("character_01", version, date(2026, 3, 14))
        assert missing_day is None

        # 2. 按日期范围倒序分页直接返回完整详情
        page_1 = await service.list_snapshot_daily_details(SnapshotListRequest(
            "character_01", version, limit=2, start_date=date(2026, 3, 10), end_date=date(2026, 3, 15),
        ))
        assert [item.memory_date for item in page_1.items] == [date(2026, 3, 15), date(2026, 3, 12)]
        assert "科幻电影" in page_1.items[1].render()
        assert page_1.next_cursor is not None

        page_2 = await service.list_snapshot_daily_details(SnapshotListRequest(
            "character_01", version, limit=2, cursor=page_1.next_cursor,
            start_date=date(2026, 3, 10), end_date=date(2026, 3, 15),
        ))
        assert [item.memory_date for item in page_2.items] == [date(2026, 3, 10)]
        assert page_2.next_cursor is None

        # 3. 历史正文行被删除时，按日期直读必须报错而非误判为当天没日记
        async with database.transaction() as session:
            await session.execute(
                delete(MemoryDocumentVersionRow).where(
                    MemoryDocumentVersionRow.document_id == "daily_02",
                    MemoryDocumentVersionRow.revision == 1,
                )
            )
        with pytest.raises(SnapshotUnavailableError):
            await service.get_snapshot_daily_by_date("character_01", version, date(2026, 3, 12))


async def test_daily_keyword_search_or_case_insensitive_snapshot_isolated_and_excludes_evidence(tmp_path):
    """验证 OR 大小写不敏感检索、排除内部证据、快照隔离、跨批次翻页与游标绑定。"""
    async with open_sqlite(tmp_path / "daily_search.db") as database:
        await migrate(database)
        service = build_memory_snapshot_service(database)

        # 构造 25 篇日记（超过单次扫描批次 20），测试跨批次翻页不漏项。
        base_day = date(2026, 2, 1)
        entries: list[tuple[str, int, DailyDocument]] = []
        for offset_days in range(25):
            day = base_day + timedelta(days=offset_days)
            if offset_days == 2:
                doc = _make_daily(day, "早春笔记", moment_text="约定平时叫 Python 小名。")
            elif offset_days == 12:
                # 仅在内部原话里包含“隐藏暗号”，公开正文中没有，绝对不能被搜到。
                doc = _make_daily(day, "普通一天", moment_text="平淡无奇。", evidence_quote="隐藏暗号和Python")
            elif offset_days == 23:
                doc = _make_daily(day, "晚冬散步", moment_text="提到了新的称呼习惯。")
            else:
                doc = _make_daily(day, f"日常-{offset_days}", moment_text="随便聊了聊天气。")
            entries.append((f"daily_{offset_days:02d}", 1, doc))

        v1 = await _publish_dailies(database, "character_01", entries, _ts(9))
        assert v1 == 1

        # 1. OR + 大小写不敏感：python（小写）命中 offset=2，称呼命中 offset=23；offset=12 仅原话含词不命中
        page_1 = await service.search_snapshot_dailies(KeywordSearchRequest(
            "character_01", v1, literal_terms=("python", "称呼"), limit=1,
        ))
        assert [item.document_id for item in page_1.items] == ["daily_23"]
        assert page_1.next_cursor is not None

        # 2. 翻页中途发布 v2：给 daily_20 续写加入“称呼”
        updated_daily_20 = _make_daily(base_day + timedelta(days=20), "续写日常", moment_text="后来补聊了称呼。")
        v2 = await _publish_dailies(database, "character_01", [("daily_20", 2, updated_daily_20)], _ts(11))
        assert v2 == 2

        # v1 续读第 2 页：仍然只命中 daily_02，看不到 v2 新加入的 daily_20；且关键词换顺序仍等价
        page_2 = await service.search_snapshot_dailies(KeywordSearchRequest(
            "character_01", v1, literal_terms=("称呼", "PYTHON"), limit=1, cursor=page_1.next_cursor,
        ))
        assert [item.document_id for item in page_2.items] == ["daily_02"]
        assert page_2.next_cursor is None

        # v2 搜索可以看到 daily_23、daily_20、daily_02
        v2_all = await service.search_snapshot_dailies(KeywordSearchRequest(
            "character_01", v2, literal_terms=("python", "称呼"), limit=10,
        ))
        assert [item.document_id for item in v2_all.items] == ["daily_23", "daily_20", "daily_02"]

        # 仅出现在内部原话中的词搜不到
        secret_page = await service.search_snapshot_dailies(KeywordSearchRequest(
            "character_01", v2, literal_terms=("隐藏暗号",), limit=10,
        ))
        assert secret_page.items == ()
        assert secret_page.next_cursor is None

        # 改关键词或改快照版本再传旧游标一律拒绝
        with pytest.raises(InvalidInputError):
            await service.search_snapshot_dailies(KeywordSearchRequest(
                "character_01", v1, literal_terms=("称呼",), limit=1, cursor=page_1.next_cursor,
            ))
        with pytest.raises(InvalidInputError):
            await service.search_snapshot_dailies(KeywordSearchRequest(
                "character_01", v2, literal_terms=("python", "称呼"), limit=1, cursor=page_1.next_cursor,
            ))
        with pytest.raises(InvalidInputError):
            await service.search_snapshot_dailies(KeywordSearchRequest("character_01", v1, literal_terms=(" ",), limit=1))


def test_long_daily_slice_continues_without_repeating_prefix():
    """验证长日记按段落优先切分、单行超长硬切与逐段拼接还原全文。"""
    long_line = "这是一段没有任何换行的超长连续记录，" * 20
    reflections = tuple(f"第 {index} 条反思：记录今天相处的细节与感受。" for index in range(1, 16))
    document = _make_daily(
        date(2026, 3, 15),
        "深夜长谈",
        moment_text=long_line,
        extra_reflections=reflections,
    )
    public_content = document.to_public_content()
    full_text = public_content.render()
    assert full_text == document.render(include_evidence=False)

    # 1. 按较小预算连续续读，收集全部片段
    collected: list[str] = []
    offset: int | None = 0
    seen_offsets: set[int] = set()
    while offset is not None:
        assert offset not in seen_offsets
        seen_offsets.add(offset)
        part = public_content.read_slice(offset=offset, max_chars=120)
        assert len(part.content) <= 120
        assert part.total_length == len(full_text)
        collected.append(part.content)
        offset = part.next_offset

    assert len(collected) > 5
    assert "".join(collected) == full_text

    # 2. 非法偏移或上限拒绝
    with pytest.raises(ValueError):
        public_content.read_slice(offset=-1, max_chars=100)
    with pytest.raises(ValueError):
        public_content.read_slice(offset=len(full_text) + 1, max_chars=100)
    with pytest.raises(ValueError):
        public_content.read_slice(offset=0, max_chars=0)
