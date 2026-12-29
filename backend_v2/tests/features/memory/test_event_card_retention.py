"""验证独立事件卡按单角色临界活跃日冷却、近期召回防误冷与 MVCC 快照隔离。"""

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from contracts.memory import SnapshotListRequest
from contracts.recall import RecallRequest, RecallStatus
from features.conversation import build_conversation_runtime, migrate as migrate_conversation
from features.conversation.store.orm_models import ConversationRow, MessageRow, TurnRow, WindowRow
from features.memory import (
    build_memory_retention_service,
    build_memory_snapshot_service,
    migrate as migrate_memory,
)
from features.memory.domain.event.card import CardActor, CardEvent, CardState, EventCard
from features.memory.domain.event.retention import ActiveDays, EventCardRetentionPolicy
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.memory_store_sqlite import SQLiteMemoryStore
from features.memory.store.orm_models import MemoryDocumentVersionRow, MemoryEventCardRow
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from features.recall import build_recall_progress_service, migrate as migrate_recall
from features.recall.branches.memory.domain.numbering import MemoryNumbering, NumberedRecallItem
from features.recall.branches.memory.domain.progress import MemoryBranchProgress
from features.recall.domain.selection import RecallReason
from features.recall.branches.memory.domain.selection import MemoryFinalSelection
from features.recall.branches.memory.domain.tools import SelectedMemory, SelectionKind
from infrastructure.sqlite import open_sqlite
from shared.time import BackendTime


def _make_event_card(card_id: str, character_id: str, name: str, acquire_date: date, *, forgetfulness: int = 1) -> EventCard:
    return EventCard(
        card_id=card_id,
        character_id=character_id,
        name=name,
        forgetfulness=forgetfulness,
        events=(
            CardEvent(
                entry_id=f"{card_id}_e1",
                actor=CardActor.USER,
                statement=f"{name}的具体内容",
                acquire_time=acquire_date,
                source_turn_ids=("t1",),
                evidence_quotes=("原话",),
            ),
        ),
        plans=(),
    )


async def _seed_published_event_card(
    database,
    *,
    card_id: str,
    character_id: str,
    name: str,
    acquire_date: date,
    forgetfulness: int = 1,
    state: CardState = CardState.STAGED,
    linked_topic_id: str | None = None,
    now: datetime,
) -> int:
    card = _make_event_card(card_id, character_id, name, acquire_date, forgetfulness=forgetfulness)
    async with database.transaction() as session:
        session.add(MemoryDocumentVersionRow(
            document_id=card_id,
            revision=1,
            kind="event",
            parent_revision=None,
            content_hash=card.content_hash(),
            document_json=card.to_json(),
            format_version=1,
            source_fingerprint="fp",
            job_id="job_seed",
            created_at=now,
        ))
        session.add(MemoryEventCardRow(
            card_id=card_id,
            character_id=character_id,
            name=name,
            state=state.value,
            current_revision=1,
            content_hash=card.content_hash(),
            forgetfulness=forgetfulness,
            linked_topic_id=linked_topic_id,
            published_at=now,
            created_at=now,
            updated_at=now,
            acquire_date=acquire_date,
            pool="hot",
        ))
        version = await SnapshotUpdating(session).run(
            character_id,
            [
                MemorySnapshotChange(
                    memory_type=SnapshotMemoryType.EVENT,
                    document_id=card_id,
                    revision=1,
                    linked_topic_id=linked_topic_id,
                    memory_date=None if linked_topic_id else acquire_date,
                    updated_at=now,
                )
            ],
            now,
        )
        assert version is not None
        return version


async def _seed_user_messages(
    database,
    *,
    character_id: str,
    conversation_id: str,
    local_dates: list[date],
    role: str = "user",
) -> None:
    base_now = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    async with database.transaction() as session:
        if await session.get(ConversationRow, conversation_id) is None:
            session.add(ConversationRow(
                conversation_id=conversation_id,
                character_id=character_id,
                created_at=base_now,
            ))
            await session.flush()
            session.add(WindowRow(
                window_id=f"win_{conversation_id}",
                conversation_id=conversation_id,
                window_seq=1,
                status="current",
                created_at=base_now,
            ))
            await session.flush()
        for idx, day in enumerate(local_dates, start=1):
            turn_id = f"turn_{conversation_id}_{role}_{idx}"
            msg_dt = BackendTime.utc(BackendTime.local(day) + timedelta(hours=12))
            session.add(TurnRow(
                turn_id=turn_id,
                window_id=f"win_{conversation_id}",
                turn_seq=idx if role == "user" else 1000 + idx,
                turn_state="complete",
                input_version=1,
                row_version=1,
                created_at=msg_dt,
                updated_at=msg_dt,
            ))
            await session.flush()
            session.add(MessageRow(
                message_id=f"msg_{conversation_id}_{role}_{idx}",
                turn_id=turn_id,
                message_seq=1,
                role=role,
                content="hi",
                created_at=msg_dt,
            ))


async def _seed_completed_recall_selection(
    progress_service,
    *,
    character_id: str,
    conversation_id: str,
    turn_id: str,
    event_card_id: str,
    completed_at: datetime,
) -> None:
    request = RecallRequest(
        conversation_id=conversation_id,
        turn_id=turn_id,
        input_version=1,
        job_id=f"job_{turn_id}",
        retry_count=0,
    )
    progress = await progress_service.claim_or_resume_progress(character_id, request, now=completed_at)
    await progress_service.pin_snapshot_version(
        progress.recall_id, execution_epoch=progress.execution_epoch, snapshot_version=1, now=completed_at,
    )
    numbering = (
        NumberedRecallItem(
            item_id=1, kind=SelectionKind.EVENT, document_id=event_card_id,
            revision=1, title="事件卡", acquire_date=date(2026, 1, 1),
        ),
        NumberedRecallItem(
            item_id=2, kind=SelectionKind.DAILY, document_id="daily_1",
            revision=1, title="日记", acquire_date=date(2026, 1, 1),
        ),
    )
    selection = MemoryFinalSelection(
        reason=RecallReason.SELECTED,
        selected=(
            SelectedMemory(kind=SelectionKind.EVENT, id=1, reason="命中事件卡"),
            SelectedMemory(kind=SelectionKind.DAILY, id=2, reason="命中日记"),
        ),
        unresolved=(),
    )
    await progress_service.save_branch_progress(
        progress.recall_id,
        execution_epoch=progress.execution_epoch,
        branch_progress=MemoryBranchProgress().with_selection(
            numbering=MemoryNumbering(items=numbering),
            final_selection=selection,
        ).to_branch_progress(),
        now=completed_at,
    )
    await progress_service.complete_recall_progress(
        progress.recall_id,
        execution_epoch=progress.execution_epoch,
        result_status=RecallStatus.READY,
        reason=RecallReason.SELECTED,
        summary_text="总结正文",
        now=completed_at,
    )


def test_cutoff_date_is_mathematically_equivalent_to_half_life_threshold():
    """验证临界活跃日 `cutoff_date` 与半衰期 7 天、阈值 0.1 的精确等价性。"""
    assert EventCardRetentionPolicy.COLD_AFTER_ACTIVE_DAYS == 24

    # 仅 23 个活跃日时没有任何卡可能达到 24 天，返回 None。
    days_23 = ActiveDays.of([date(2026, 1, 2) + timedelta(days=i) for i in range(23)])
    assert EventCardRetentionPolicy.cooling_cutoff_date(days_23) is None

    # 满 24 个活跃日（1-02..1-25）时，cutoff_date = 1-02：
    # 1-01 < 1-02 → score < 0.1（冷却）；1-02 == 1-02 → score >= 0.1（保留）。
    days_24 = ActiveDays.of([date(2026, 1, 2) + timedelta(days=i) for i in range(24)])
    cutoff = EventCardRetentionPolicy.cooling_cutoff_date(days_24)
    assert cutoff == date(2026, 1, 2)
    assert EventCardRetentionPolicy.evaluate_score(date(2026, 1, 1), date(2026, 1, 25), days_24) < 0.1
    assert EventCardRetentionPolicy.evaluate_score(date(2026, 1, 2), date(2026, 1, 25), days_24) >= 0.1


async def test_cool_event_cards_per_character_isolation_and_mvcc_visibility(tmp_path):
    """验证单角色临界日冷却、未到期卡不扫描、豁免项、MVCC 双版本隔离及后台热池过滤。"""
    db_path = tmp_path / "retention.db"
    now = datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc)
    async with open_sqlite(db_path) as database:
        await migrate_conversation(database)
        await migrate_memory(database)
        await migrate_recall(database)

        # 角色 A：4 张卡（1 张到期可遗忘、1 张刚好在临界日未到期、1 张不可遗忘、1 张已关联 Topic）
        await _seed_published_event_card(
            database, card_id="card_a_expired", character_id="char_a",
            name="路过买咖啡", acquire_date=date(2026, 1, 1), forgetfulness=1, now=now,
        )
        await _seed_published_event_card(
            database, card_id="card_a_fresh", character_id="char_a",
            name="临界日当天新卡", acquire_date=date(2026, 1, 2), forgetfulness=1, now=now,
        )
        await _seed_published_event_card(
            database, card_id="card_a_keep", character_id="char_a",
            name="重要约定", acquire_date=date(2026, 1, 1), forgetfulness=0, now=now,
        )
        v_before = await _seed_published_event_card(
            database, card_id="card_a_linked", character_id="char_a",
            name="已入主题卡", acquire_date=date(2026, 1, 1), forgetfulness=1,
            state=CardState.LINKED, linked_topic_id="topic_1", now=now,
        )

        # 角色 B：1 张可遗忘卡
        await _seed_published_event_card(
            database, card_id="card_b_forget", character_id="char_b",
            name="角色B小事", acquire_date=date(2026, 1, 1), forgetfulness=1, now=now,
        )

        # 角色 A 在 1-02..1-25 有 24 个用户活跃日（cutoff_date = 1-02）；
        # 角色 B 只有 5 个用户活跃日 + 30 个助手消息日（不足 24 个用户活跃日，直接跳过）。
        await _seed_user_messages(
            database, character_id="char_a", conversation_id="conv_a",
            local_dates=[date(2026, 1, 2) + timedelta(days=i) for i in range(24)],
            role="user",
        )
        await _seed_user_messages(
            database, character_id="char_b", conversation_id="conv_b",
            local_dates=[date(2026, 1, 2) + timedelta(days=i) for i in range(5)],
            role="user",
        )
        await _seed_user_messages(
            database, character_id="char_b", conversation_id="conv_b",
            local_dates=[date(2026, 1, 10) + timedelta(days=i) for i in range(30)],
            role="character",
        )

        conv_services, _ = build_conversation_runtime(database)
        recall_progress = build_recall_progress_service(database)
        retention = build_memory_retention_service(
            database,
            list_user_active_days=conv_services.context.list_user_active_days,
            list_recently_used_event_card_ids=recall_progress.list_recently_used_event_card_ids,
        )
        snapshot_service = build_memory_snapshot_service(database)
        memory_store = SQLiteMemoryStore(database)

        cooled_total = await retention.cool_all_characters(today=date(2026, 2, 20))
        assert cooled_total == 1

        async with database.db_session() as session:
            pools = dict((await session.execute(
                select(MemoryEventCardRow.card_id, MemoryEventCardRow.pool)
            )).all())
        assert pools == {
            "card_a_expired": "cold",
            "card_a_fresh": "hot",
            "card_a_keep": "hot",
            "card_a_linked": "hot",
            "card_b_forget": "hot",
        }

        # MVCC 双版本隔离：旧版本仍可见 card_a_expired；新版本在线查询不再可见。
        old_cards = await snapshot_service.list_snapshot_event_cards(SnapshotListRequest("char_a", v_before))
        assert {item.document_id for item in old_cards.items} == {
            "card_a_expired", "card_a_fresh", "card_a_keep",
        }
        v_after = (await snapshot_service.get_snapshot_version("char_a")).current_version
        assert v_after == v_before + 1
        new_cards = await snapshot_service.list_snapshot_event_cards(SnapshotListRequest("char_a", v_after))
        assert {item.document_id for item in new_cards.items} == {"card_a_fresh", "card_a_keep"}

        # 后台生产只查热池：不再返回冷池卡。
        hot_versions = await memory_store.read_event_versions("char_a", CardState.STAGED, ("hot",))
        assert set(hot_versions) == {"card_a_fresh:1", "card_a_keep:1"}


async def test_recently_recalled_event_card_is_protected_without_reply_writes(tmp_path):
    """验证临界日之后被在线召回使用过的独立事件卡自动免于冷却，早于临界日的旧召回不保护。"""
    db_path = tmp_path / "recent_recall.db"
    now = datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc)
    async with open_sqlite(db_path) as database:
        await migrate_conversation(database)
        await migrate_memory(database)
        await migrate_recall(database)

        await _seed_published_event_card(
            database, card_id="card_recalled_recent", character_id="char_a",
            name="近期被回忆的卡", acquire_date=date(2026, 1, 1), forgetfulness=1, now=now,
        )
        await _seed_published_event_card(
            database, card_id="card_recalled_old", character_id="char_a",
            name="很久以前被回忆的卡", acquire_date=date(2025, 12, 20), forgetfulness=1, now=now,
        )
        # 24 个活跃日：1-02..1-25 → cutoff_date = 2026-01-02
        await _seed_user_messages(
            database, character_id="char_a", conversation_id="conv_a",
            local_dates=[date(2026, 1, 2) + timedelta(days=i) for i in range(24)],
            role="user",
        )

        recall_progress = build_recall_progress_service(database)
        # card_recalled_recent 在 1-15（>= cutoff_date）被召回选中 → 应免于冷却
        await _seed_completed_recall_selection(
            recall_progress,
            character_id="char_a",
            conversation_id="conv_a",
            turn_id="turn_recent",
            event_card_id="card_recalled_recent",
            completed_at=BackendTime.utc(BackendTime.local(date(2026, 1, 15)) + timedelta(hours=12)),
        )
        # card_recalled_old 仅在 1-01（< cutoff_date）被召回选中 → 不再保护，应当冷却
        await _seed_completed_recall_selection(
            recall_progress,
            character_id="char_a",
            conversation_id="conv_a",
            turn_id="turn_old",
            event_card_id="card_recalled_old",
            completed_at=BackendTime.utc(BackendTime.local(date(2026, 1, 1)) + timedelta(hours=12)),
        )

        conv_services, _ = build_conversation_runtime(database)
        retention = build_memory_retention_service(
            database,
            list_user_active_days=conv_services.context.list_user_active_days,
            list_recently_used_event_card_ids=recall_progress.list_recently_used_event_card_ids,
        )

        cooled = await retention.cool_character_event_cards("char_a", today=date(2026, 1, 25))
        assert cooled == 1

        async with database.db_session() as session:
            pools = dict((await session.execute(
                select(MemoryEventCardRow.card_id, MemoryEventCardRow.pool)
            )).all())
        assert pools == {
            "card_recalled_recent": "hot",
            "card_recalled_old": "cold",
        }
