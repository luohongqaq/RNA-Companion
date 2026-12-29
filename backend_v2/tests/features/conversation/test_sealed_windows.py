"""验证已封存窗口的登记事实：封存顺序、复合键翻页、完整轮统计与归属日期。"""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import text

from contracts.conversation import SealedWindowFacts
from features.conversation import CONVERSATION_SCHEMA, build_conversation_services
from infrastructure.sqlite import SchemaMigrator, open_sqlite
from shared.time import BackendTime


INSERT_WINDOW = """
INSERT INTO windows (
    window_id, conversation_id, window_seq, status, created_at, sealed_at,
    predecessor_window_id
) VALUES (
    :window_id, :conversation_id, :window_seq, :status, :created_at, :sealed_at,
    :predecessor
)
"""

INSERT_TURN = """
INSERT INTO turns (
    turn_id, window_id, turn_seq, turn_state, created_at, updated_at
) VALUES (:turn_id, :window_id, :turn_seq, :turn_state, :moment, :moment)
"""

INSERT_MESSAGE = """
INSERT INTO messages (
    message_id, turn_id, message_seq, role, content, created_at
) VALUES (:message_id, :turn_id, :message_seq, :role, :content, :created_at)
"""


def moment(*, day: int, hour: int = 0, minute: int = 0) -> datetime:
    """构造 2026 年 1 月的 UTC 时间。"""
    return datetime(2026, 1, day, hour, minute, tzinfo=timezone.utc)


def iso(value: datetime) -> str:
    """把时间写成库里的 UTC 文本。"""
    return value.astimezone(timezone.utc).isoformat()


async def seed_window(
    database,
    conversation_id: str,
    *,
    window_id: str,
    seq: int,
    sealed_at: datetime | None,
    status: str = "sealed",
    predecessor: str | None = None,
) -> None:
    """插入一个窗口，默认已经封存。

    Args:
        database: 已打开的业务库。
        conversation_id: 所属对话。
        window_id: 窗口标识。
        seq: 窗口序号。
        sealed_at: 封存时间；进行中的窗口不传。
        status: current 或 sealed。
        predecessor: 直接前驱窗口。
    """
    async with database.transaction() as session:
        await session.execute(
            text(INSERT_WINDOW),
            {
                "window_id": window_id,
                "conversation_id": conversation_id,
                "window_seq": seq,
                "status": status,
                "created_at": iso(sealed_at or moment(day=1)),
                "sealed_at": None if sealed_at is None else iso(sealed_at),
                "predecessor": predecessor,
            },
        )


async def seed_turn(
    database,
    window_id: str,
    seq: int,
    *,
    users: list[datetime],
    state: str = "complete",
    reply: bool = True,
    accepted: bool = True,
) -> None:
    """插入一个回合、它的用户消息和可选的采用回复。

    Args:
        database: 已打开的业务库。
        window_id: 所属窗口。
        seq: 轮次序号。
        users: 每条用户消息的落库时间，从早到晚。
        state: current 或 complete。
        reply: 是否写一条角色回复。
        accepted: 回合的采用结果是否指向那条回复；False 模拟残缺数据。
    """
    turn_id = f"{window_id}-t{seq}"
    reply_id = f"{turn_id}-r" if reply else None
    async with database.transaction() as session:
        await session.execute(
            text(INSERT_TURN),
            {
                "turn_id": turn_id,
                "window_id": window_id,
                "turn_seq": seq,
                "turn_state": state,
                "moment": iso(users[0]),
            },
        )
        for index, created_at in enumerate(users, start=1):
            await session.execute(
                text(INSERT_MESSAGE),
                {
                    "message_id": f"{turn_id}-u{index}",
                    "turn_id": turn_id,
                    "message_seq": index,
                    "role": "user",
                    "content": f"第 {seq} 轮的第 {index} 句",
                    "created_at": iso(created_at),
                },
            )
        if reply_id is not None:
            await session.execute(
                text(INSERT_MESSAGE),
                {
                    "message_id": reply_id,
                    "turn_id": turn_id,
                    "message_seq": len(users) + 1,
                    "role": "character",
                    "content": f"第 {seq} 轮的回复",
                    "created_at": iso(users[-1]),
                },
            )
        await session.execute(
            text("UPDATE turns SET accepted_message_id = :accepted WHERE turn_id = :turn_id"),
            {"accepted": reply_id if accepted else None, "turn_id": turn_id},
        )


async def test_lists_sealed_windows_in_seal_order(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        cid = conversation.conversation_id
        await seed_window(database, cid, window_id="w-third", seq=3, sealed_at=moment(day=3))
        await seed_window(
            database, cid, window_id="w-first", seq=1, sealed_at=moment(day=1),
        )
        await seed_window(
            database, cid, window_id="w-second", seq=2, sealed_at=moment(day=2),
            predecessor="w-first",
        )
        await seed_window(database, cid, window_id="w-open", seq=4, sealed_at=None, status="current")

        facts = await services.context.list_sealed_windows(None, 20)

    assert [item.window_id for item in facts] == ["w-first", "w-second", "w-third"]
    assert all(isinstance(item, SealedWindowFacts) for item in facts)
    assert facts[0].character_id == "c1"
    assert facts[0].conversation_id == cid
    assert facts[0].sealed_at == moment(day=1)
    assert facts[0].predecessor_window_id is None
    assert facts[1].predecessor_window_id == "w-first"


async def test_same_sealed_at_pages_by_window_identifier(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        cid = conversation.conversation_id
        stamp = moment(day=4)
        await seed_window(database, cid, window_id="s-b", seq=2, sealed_at=stamp)
        await seed_window(database, cid, window_id="s-a", seq=1, sealed_at=stamp)

        first = await services.context.list_sealed_windows(None, 1)
        second = await services.context.list_sealed_windows(
            (first[-1].sealed_at, first[-1].window_id), 1,
        )
        rest = await services.context.list_sealed_windows(
            (second[-1].sealed_at, second[-1].window_id), 1,
        )

    assert [item.window_id for item in first] == ["s-a"]
    assert [item.window_id for item in second] == ["s-b"]
    assert rest == ()


async def test_includes_windows_of_archived_conversations(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        cid = conversation.conversation_id
        await seed_window(database, cid, window_id="w-archived", seq=1, sealed_at=moment(day=5))
        async with database.transaction() as session:
            await session.execute(
                text("UPDATE conversations SET sealed_at = :moment WHERE conversation_id = :cid"),
                {"moment": iso(moment(day=6)), "cid": cid},
            )

        facts = await services.context.list_sealed_windows(None, 20)

    assert [item.window_id for item in facts] == ["w-archived"]


async def test_counts_complete_turns_and_uses_first_message_date(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        cid = conversation.conversation_id
        await seed_window(database, cid, window_id="w-1", seq=1, sealed_at=moment(day=8))
        midnight = BackendTime.local(date(2026, 1, 6))
        # 一轮跨午夜：首条消息在 5 日 23:59，第二条在 6 日 00:01，整轮归 5 日。
        await seed_turn(
            database, "w-1", 1,
            users=[midnight - timedelta(minutes=1), midnight + timedelta(minutes=1)],
        )
        await seed_turn(
            database, "w-1", 2, users=[midnight + timedelta(days=1, hours=9)],
        )

        facts = await services.context.list_sealed_windows(None, 20)

        source = await services.context.read_sealed_window_source("w-1", "c1")
        assert [turn.turn_seq for turn in source.turns] == [1, 2]
        assert await services.context.read_sealed_window_source("w-1", "other") is None
        assert await services.context.read_sealed_window_source("missing", "c1") is None

    item = facts[0]
    assert item.turn_total == 2
    assert item.complete_count == 2
    assert item.through_turn_seq == 2
    assert item.attribution_dates == (date(2026, 1, 5), date(2026, 1, 7))


async def test_unfinished_and_broken_turns_stay_counted_as_anomalies(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        cid = conversation.conversation_id
        await seed_window(database, cid, window_id="w-1", seq=1, sealed_at=moment(day=9))
        await seed_turn(database, "w-1", 1, users=[moment(day=9, hour=9)])
        await seed_turn(database, "w-1", 2, users=[moment(day=9, hour=10)], state="current")
        # 回合已完成，但没有采用回复：数据残缺，不能算完整轮。
        await seed_turn(database, "w-1", 3, users=[moment(day=9, hour=11)], reply=False)
        # 有回复，但回合记的采用结果不是它：同样不算完整轮。
        await seed_turn(
            database, "w-1", 4, users=[moment(day=9, hour=12)], accepted=False,
        )

        facts = await services.context.list_sealed_windows(None, 20)

        assert await services.context.read_sealed_window_source("w-1", "c1") is None

    item = facts[0]
    assert item.turn_total == 4
    assert item.complete_count == 1
    assert item.through_turn_seq == 1
    assert item.attribution_dates == (BackendTime.local(moment(day=9, hour=9)).date(),)


async def test_empty_window_reports_zero_counts(tmp_path):
    async with open_sqlite(tmp_path / "app.db") as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        services = build_conversation_services(database)
        conversation = (await services.conversations.open_conversation("c1")).conversation
        cid = conversation.conversation_id
        await seed_window(database, cid, window_id="w-empty", seq=1, sealed_at=moment(day=10))

        facts = await services.context.list_sealed_windows(None, 20)

    item = facts[0]
    assert (item.turn_total, item.complete_count, item.through_turn_seq) == (0, 0, 0)
    assert item.attribution_dates == ()


def test_facts_are_intact_only_when_counts_agree():
    """总轮数、完整轮数和最后完整轮序号一致时才允许登记。"""
    base = SealedWindowFacts(
        window_id="w1",
        conversation_id="c1",
        character_id="char",
        predecessor_window_id=None,
        sealed_at=moment(day=1),
        through_turn_seq=2,
        complete_count=2,
        turn_total=2,
        attribution_dates=(date(2026, 1, 1),),
    )

    assert base.is_intact()
    assert not replace(base, complete_count=1).is_intact()
    assert not replace(base, turn_total=3).is_intact()
    assert not replace(
        base, turn_total=0, complete_count=0, through_turn_seq=0, attribution_dates=(),
    ).is_intact()


async def test_upgrade_backfills_sealed_only_and_orders_deferred_events_per_character(tmp_path):
    from infrastructure.sqlite import ModuleSchema

    path = tmp_path / "db"
    async with open_sqlite(path) as database:
        legacy = ModuleSchema(
            name="conversation", versions=CONVERSATION_SCHEMA.versions[:23], rebuilds=(19,),
        )
        await SchemaMigrator(database).apply((legacy,))
        service = build_conversation_services(database).conversations
        for character, ids in (("A", ("a1", "a2")), ("B", ("b1",))):
            cid = (await service.open_conversation(character)).conversation.conversation_id
            for seq, key in enumerate(ids, 1):
                await seed_window(database, cid, window_id=key, seq=seq, sealed_at=moment(day=seq))
                await seed_turn(database, key, 1, users=[moment(day=seq)])
            await seed_window(database, cid, window_id=character, seq=3, sealed_at=None, status="current")
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        events = build_conversation_services(database).window_events
        first, = await events.list_pending_events(1)
        assert first.event_id == "a1" and first.has_due_successor
        await events.defer_event("a1", "TestError")
        other, = await events.list_pending_events(32)
        assert other.event_id == "b1" and not other.has_due_successor
        await events.ensure_event("b1")

    async with open_sqlite(path) as database:
        await SchemaMigrator(database).apply((CONVERSATION_SCHEMA,))
        events = build_conversation_services(database).window_events
        assert await events.list_pending_events(32) == ()
        async with database.transaction() as session:
            assert await session.scalar(text("SELECT count(*) FROM window_sealed_events")) == 3
            await session.execute(text("UPDATE window_sealed_events SET available_at=created_at"))
        event, = await events.list_pending_events(32)
        assert event.event_id == "a1" and event.facts.is_intact()
        await events.ensure_event("a1")
        last, = await events.list_pending_events(32)
        assert last.event_id == "a2" and not last.has_due_successor
