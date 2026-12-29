"""验证 10.3f 用户画像运行时装配、历史窗口补登、真实封窗、跨日接管、反序重试、重启恢复与无向量库运行。"""

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

from pydantic import SecretStr
from sqlalchemy import select, update

from contracts.character import CharacterProfile
from contracts.conversation import SealedWindowFacts, WindowSource
from contracts.memory import UserProfileListRequest, UserProfileCategory
from features.memory import (
    MemoryConfig,
    MemoryProductionService,
    SQLiteMemoryStore,
    build_memory_runtime,
    build_memory_snapshot_service,
    migrate,
)
from features.memory.domain.job import MemoryTaskKind
from features.memory.domain.registration import MemoryChain
from features.memory.store.orm_models import MemoryJobRow
from features.memory.window_task_builder import DailyTaskBuilder, UserProfileTaskBuilder
from infrastructure.sqlite import open_sqlite
from shared.jobs import Phase
from shared.llm import LlmResponse
from tests.features.memory.test_daily_generation import output as daily_output, turn
from tests.features.memory.test_generators import review_response as daily_review_response
from tests.features.memory.test_daily_registration import facts


async def _wait_until(predicate, *, timeout: float = 5.0) -> None:
    """轮询等待异步或同步条件成立，超时则抛出 TimeoutError。"""
    async with asyncio.timeout(timeout):
        while True:
            result = predicate()
            if asyncio.iscoroutine(result):
                result = await result
            if result:
                return
            await asyncio.sleep(0.01)


async def _read_profile_jobs(database) -> list[MemoryJobRow]:
    async with database.db_session() as session:
        rows = (await session.scalars(
            select(MemoryJobRow)
            .where(MemoryJobRow.job_type == MemoryTaskKind.EXTRACT_PROFILE.value)
            .order_by(MemoryJobRow.created_at, MemoryJobRow.job_id)
        )).all()
    return list(rows)


def _profile_extraction_json(
    *,
    name: str,
    statement: str,
    category: str = UserProfileCategory.COMMUNICATION_STYLE.value,
    source_turn_ids: list[int] | None = None,
) -> str:
    return json.dumps({
        "selection_notes": [],
        "candidates": [
            {
                "category": category,
                "related_categories": [],
                "name": name,
                "statement": statement,
                "rationale": "用户在对话中明确表达了该偏好。",
                "usage_scenarios": ["日常聊天与讨论问题时"],
                "source_turn_ids": source_turn_ids or [1],
                "explicit_action": None,
            }
        ],
    }, ensure_ascii=False)


def _profile_review_add_json(
    *,
    name: str,
    statement: str,
    category: str = UserProfileCategory.COMMUNICATION_STYLE.value,
    source_turn_ids: list[int] | None = None,
    handled_candidate_refs: list[int] | None = None,
) -> str:
    return json.dumps({
        "selection_notes": [
            {
                "item": name,
                "decision": "keep",
                "reason": "长期稳定偏好，证据明确",
                "candidate_refs": handled_candidate_refs or [1],
                "source_turn_ids": source_turn_ids or [1],
            },
        ],
        "operations": [
            {
                "op": "add",
                "target_ref": None,
                "merge_refs": [],
                "handled_candidate_refs": handled_candidate_refs or [1],
                "category": category,
                "name": name,
                "statement": statement,
                "rationale": "用户在对话中明确表达了该偏好。",
                "usage_scenarios": ["日常聊天与讨论问题时"],
                "source_turn_ids": source_turn_ids or [1],
                "change_reason": "首次建立该条用户画像",
            }
        ],
    }, ensure_ascii=False)


async def test_backfill_historical_windows_in_sealed_order_idempotently_without_qdrant(tmp_path):
    """无向量库启动时先按封存顺序幂等补登历史日记窗口，不碰未消费的封存窗口。"""
    w1 = replace(facts("w1"), sealed_at=datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc))
    w2 = replace(facts("w2"), sealed_at=datetime(2026, 4, 2, 10, 0, tzinfo=timezone.utc))
    w3_unconsumed = replace(facts("w3"), sealed_at=datetime(2026, 4, 3, 10, 0, tzinfo=timezone.utc))

    async with open_sqlite(tmp_path / "backfill.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        service = MemoryProductionService(store, AsyncMock(), AsyncMock(), AsyncMock(), batch_size=1)
        # 模拟历史上仅登记过日记链的两个旧窗口；w3 尚未被登记消费。
        await service.register_window(w1, DailyTaskBuilder())
        await service.register_window(w2, DailyTaskBuilder())

        def make_list_windows():
            pages = [(w1,), (w2,), (w3_unconsumed,), ()]
            index = 0

            async def _list(cursor, limit):
                nonlocal index
                page = pages[index]
                index += 1
                return page

            return _list

        config = MemoryConfig(_env_file=None, registration_batch_size=1, review_api_key=SecretStr("review-key"))
        # 第一次启动：不传 qdrant，派发器尚未启动时历史窗口已经按封存顺序补登完成。
        async with build_memory_runtime(
            database=database,
            config=config,
            base_url="https://example.invalid",
            api_key=SecretStr("gen-key"),
            list_pending_events=AsyncMock(return_value=()),
            ensure_event=AsyncMock(),
            defer_event=AsyncMock(),
            read_window=AsyncMock(),
            read_profile=AsyncMock(),
            read_predecessor=AsyncMock(return_value=None),
            qdrant=None,
            list_windows=make_list_windows(),
        ) as (_, runtime):
            assert runtime.topic_enabled is False
            assert runtime.semantic_search is None
            assert runtime.generator_factory.build_user_profile_generator() is not None
            profile_jobs = await _read_profile_jobs(database)
            assert [job.window_id for job in profile_jobs] == ["w1", "w2"]
            assert all(job.state == Phase.READY.value for job in profile_jobs)
            registered = await store.read_registered_windows(MemoryChain.PROFILE, ("w1", "w2", "w3"))
            assert registered == {"w1", "w2"}

        # 第二次重复启动：幂等跳过已补登窗口，不产生重复任务。
        async with build_memory_runtime(
            database=database,
            config=config,
            base_url="https://example.invalid",
            api_key=SecretStr("gen-key"),
            list_pending_events=AsyncMock(return_value=()),
            ensure_event=AsyncMock(),
            defer_event=AsyncMock(),
            read_window=AsyncMock(),
            read_profile=AsyncMock(),
            read_predecessor=AsyncMock(return_value=None),
            qdrant=None,
            list_windows=make_list_windows(),
        ):
            profile_jobs_after = await _read_profile_jobs(database)
            assert [job.window_id for job in profile_jobs_after] == ["w1", "w2"]


async def test_real_sealed_window_publishes_profile_without_qdrant(tmp_path):
    """真实封窗事件在无向量库时同时完成日记与用户画像生产，并写入 MVCC 快照。"""
    from features.conversation import build_conversation_services
    from features.conversation.conversation_store_sqlite import SQLiteConversationStore
    from tests.features.conversation.test_seal import conversation_with_turns, migrate as setup_conversation

    async with open_sqlite(tmp_path / "real_seal.db") as database:
        await setup_conversation(database)
        await migrate(database)
        _, window_id = await conversation_with_turns(database)
        await SQLiteConversationStore(database).switch_window(
            window_id, summary_through_turn_seq=2, window_tokens=10000,
        )

        conversation_services = build_conversation_services(database)
        window_events = conversation_services.window_events
        sealed_event, = await window_events.list_pending_events(32)
        character_id = sealed_event.facts.character_id

        def respond_generation(messages):
            payload = json.loads(messages[1].content)
            if "WINDOW_TURNS" in payload and "WINDOW_META" not in payload:
                return LlmResponse(
                    "profile-gen",
                    _profile_extraction_json(
                        name="偏好直接给出结论",
                        statement="沟通时偏好先给核心结论再展开细节。",
                        source_turn_ids=[1],
                    ),
                )
            return LlmResponse("daily-gen", daily_output())

        def respond_review(messages):
            payload = json.loads(messages[1].content)
            if "EXISTING_PROFILES_PAGE" in payload:
                return LlmResponse(
                    "profile-review",
                    _profile_review_add_json(
                        name="偏好直接给出结论",
                        statement="沟通时偏好先给核心结论再展开细节。",
                        source_turn_ids=[1],
                    ),
                )
            return daily_review_response()

        config = MemoryConfig(
            _env_file=None,
            event_generation_count=1,
            registration_polling_interval=3600,
            review_api_key=SecretStr("review-key"),
        )
        async with build_memory_runtime(
            database=database,
            config=config,
            base_url="https://example.invalid",
            api_key=SecretStr("gen-key"),
            list_pending_events=window_events.list_pending_events,
            ensure_event=window_events.ensure_event,
            defer_event=window_events.defer_event,
            read_window=conversation_services.context.read_sealed_window_source,
            read_profile=AsyncMock(return_value=CharacterProfile("小雨", "阿风", "角色卡", "格式")),
            read_predecessor=AsyncMock(return_value=None),
            qdrant=None,
            list_windows=conversation_services.context.list_sealed_windows,
        ) as (_, runtime):
            generator_factory = runtime.generator_factory
            generator_factory.generation_writer = AsyncMock()
            generator_factory.daily_writer = generator_factory.generation_writer
            generator_factory.generation_writer.write.side_effect = respond_generation
            generator_factory.review_writer = AsyncMock()
            generator_factory.review_writer.write.side_effect = respond_review

            async def all_jobs_done():
                async with database.db_session() as session:
                    rows = (await session.scalars(select(MemoryJobRow))).all()
                    for row in rows:
                        assert row.state != Phase.FAILED.value, row.failure_json
                    return len(rows) >= 2 and all(row.state == Phase.DONE.value for row in rows)

            async with runtime.build_dispatcher(polling_interval=3600), runtime.registration_polling_worker():
                await _wait_until(all_jobs_done)

        assert await window_events.list_pending_events(32) == ()
        snapshot_service = build_memory_snapshot_service(database)
        snapshot_version = (await snapshot_service.get_snapshot_version(character_id)).current_version
        assert snapshot_version >= 1
        page = await snapshot_service.list_snapshot_user_profiles(UserProfileListRequest(
            character_id,
            snapshot_version,
            category=UserProfileCategory.COMMUNICATION_STYLE,
        ))
        assert len(page.items) == 1
        assert page.items[0].name == "偏好直接给出结论"
        assert page.items[0].statement == "沟通时偏好先给核心结论再展开细节。"


async def test_cross_day_catchup_and_out_of_order_retry_through_runtime(tmp_path):
    """前窗失败时后窗可跨日接管合并处理并标记 completed_by；反序重试后旧窗不再重复重开。"""
    w1 = SealedWindowFacts(
        window_id="w1",
        conversation_id="conv-1",
        character_id="c1",
        predecessor_window_id=None,
        sealed_at=datetime(2026, 4, 1, 22, 0, tzinfo=timezone.utc),
        through_turn_seq=1,
        turn_total=1,
        complete_count=1,
        attribution_dates=(date(2026, 4, 1),),
    )
    w2 = SealedWindowFacts(
        window_id="w2",
        conversation_id="conv-1",
        character_id="c1",
        predecessor_window_id="w1",
        sealed_at=datetime(2026, 4, 2, 22, 0, tzinfo=timezone.utc),
        through_turn_seq=1,
        turn_total=1,
        complete_count=1,
        attribution_dates=(date(2026, 4, 2),),
    )
    w3 = SealedWindowFacts(
        window_id="w3",
        conversation_id="conv-1",
        character_id="c1",
        predecessor_window_id="w2",
        sealed_at=datetime(2026, 4, 3, 22, 0, tzinfo=timezone.utc),
        through_turn_seq=1,
        turn_total=1,
        complete_count=1,
        attribution_dates=(date(2026, 4, 3),),
    )
    w4 = SealedWindowFacts(
        window_id="w4",
        conversation_id="conv-1",
        character_id="c1",
        predecessor_window_id="w3",
        sealed_at=datetime(2026, 4, 4, 22, 0, tzinfo=timezone.utc),
        through_turn_seq=1,
        turn_total=1,
        complete_count=1,
        attribution_dates=(date(2026, 4, 4),),
    )

    window_day_map = {"w1": 1, "w2": 2, "w3": 3, "w4": 4}
    seen_turn_counts: list[int] = []

    async def read_window(window_id: str, character_id: str) -> WindowSource:
        day = window_day_map[window_id]
        source_turn = replace(turn(f"t-{window_id}", day=day), window_id=window_id)
        return WindowSource("conv-1", (source_turn,), None)

    def respond_generation(messages):
        payload = json.loads(messages[1].content)
        turns = payload["WINDOW_TURNS"]
        seen_turn_counts.append(len(turns))
        turn_numbers = [entry["turn"] for entry in turns]
        return LlmResponse(
            "profile-gen",
            _profile_extraction_json(
                name=f"跨窗习惯-{len(seen_turn_counts)}",
                statement=f"跨两个窗口确认的习惯（共 {len(turns)} 轮）。",
                category=UserProfileCategory.HABITS_ROUTINES.value,
                source_turn_ids=turn_numbers,
            ),
        )

    def respond_review(messages):
        payload = json.loads(messages[1].content)
        turns = payload["WINDOW_TURNS"]
        turn_numbers = [entry["turn"] for entry in turns]
        return LlmResponse(
            "profile-review",
            _profile_review_add_json(
                name=f"跨窗习惯-{len(seen_turn_counts)}",
                statement=f"跨两个窗口确认的习惯（共 {len(turns)} 轮）。",
                category=UserProfileCategory.HABITS_ROUTINES.value,
                source_turn_ids=turn_numbers,
            ),
        )

    async with open_sqlite(tmp_path / "catchup.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        builder = UserProfileTaskBuilder()
        for window in (w1, w2):
            await store.register_window_tasks(builder.registration_for(window), builder.build_tasks(window))

        # 让 w1 处于 FAILED，验证 w2 接管并跨日合并 [w1, w2]。
        async with database.transaction() as session:
            await session.execute(
                update(MemoryJobRow)
                .where(MemoryJobRow.window_id == "w1")
                .values(state=Phase.FAILED.value)
            )

        config = MemoryConfig(
            _env_file=None,
            event_generation_count=1,
            registration_polling_interval=3600,
            review_api_key=SecretStr("review-key"),
        )
        async with build_memory_runtime(
            database=database,
            config=config,
            base_url="https://example.invalid",
            api_key=SecretStr("gen-key"),
            list_pending_events=AsyncMock(return_value=()),
            ensure_event=AsyncMock(),
            defer_event=AsyncMock(),
            read_window=read_window,
            read_profile=AsyncMock(return_value=CharacterProfile("小雨", "阿风", "角色卡", "格式")),
            read_predecessor=AsyncMock(return_value=None),
            qdrant=None,
        ) as (production_service, runtime):
            generator_factory = runtime.generator_factory
            generator_factory.generation_writer = AsyncMock()
            generator_factory.daily_writer = generator_factory.generation_writer
            generator_factory.generation_writer.write.side_effect = respond_generation
            generator_factory.review_writer = AsyncMock()
            generator_factory.review_writer.write.side_effect = respond_review

            async with runtime.build_dispatcher(polling_interval=3600):
                await _wait_until(
                    lambda: _all_windows_covered(database, ("w1", "w2")),
                )
                rows_12 = {row.window_id: row for row in await _read_profile_jobs(database)}
                assert rows_12["w2"].state == Phase.DONE.value
                assert rows_12["w1"].completed_by == rows_12["w2"].job_id
                assert rows_12["w2"].completed_by == rows_12["w2"].job_id
                assert seen_turn_counts == [2]
                # w1 已被 w2 覆盖，手动重开必须返回 0。
                assert await production_service.retry_failed_window("w1") == 0

                # 反序重试：w3、w4 同时失败，先手动重试 w4（晚封存窗口），应接管 [w3, w4] 并覆盖 w3。
                for window in (w3, w4):
                    await store.register_window_tasks(builder.registration_for(window), builder.build_tasks(window))
                async with database.transaction() as session:
                    await session.execute(
                        update(MemoryJobRow)
                        .where(MemoryJobRow.window_id.in_(("w3", "w4")))
                        .values(state=Phase.FAILED.value)
                    )
                assert await production_service.retry_failed_window("w4") == 1
                await _wait_until(
                    lambda: _all_windows_covered(database, ("w3", "w4")),
                )
                rows_34 = {row.window_id: row for row in await _read_profile_jobs(database)}
                assert rows_34["w4"].state == Phase.DONE.value
                assert rows_34["w3"].completed_by == rows_34["w4"].job_id
                assert seen_turn_counts == [2, 2]
                # w3 已被 w4 覆盖，再重试 w3 返回 0。
                assert await production_service.retry_failed_window("w3") == 0


async def _all_windows_covered(database, window_ids: tuple[str, ...]) -> bool:
    async with database.db_session() as session:
        rows = (await session.scalars(
            select(MemoryJobRow).where(
                MemoryJobRow.job_type == MemoryTaskKind.EXTRACT_PROFILE.value,
                MemoryJobRow.window_id.in_(window_ids),
            )
        )).all()
    return len(rows) == len(window_ids) and all(row.completed_by is not None for row in rows)


async def test_restart_recovery_reclaims_interrupted_profile_job_without_reextracting(tmp_path):
    """进程在审核阶段中断后重启，收回运行态任务并从审核阶段续跑，不重复执行提取。"""
    window = replace(facts("w-restart"), character_id="c1")
    source_turn = replace(turn("t-restart", day=1), window_id="w-restart")

    async with open_sqlite(tmp_path / "restart.db") as database:
        await migrate(database)
        store = SQLiteMemoryStore(database)
        builder = UserProfileTaskBuilder()
        await store.register_window_tasks(builder.registration_for(window), builder.build_tasks(window))

        config = MemoryConfig(
            _env_file=None,
            event_generation_count=1,
            registration_polling_interval=3600,
            review_api_key=SecretStr("review-key"),
        )
        read_window = AsyncMock(return_value=WindowSource("conv-1", (source_turn,), None))
        read_profile = AsyncMock(return_value=CharacterProfile("小雨", "阿风", "角色卡", "格式"))

        # 第一段进程：完成 generate 阶段提交，进入 review 并模拟在 RUNNING 时进程崩溃。
        async with build_memory_runtime(
            database=database,
            config=config,
            base_url="https://example.invalid",
            api_key=SecretStr("gen-key"),
            list_pending_events=AsyncMock(return_value=()),
            ensure_event=AsyncMock(),
            defer_event=AsyncMock(),
            read_window=read_window,
            read_profile=read_profile,
            read_predecessor=AsyncMock(return_value=None),
            qdrant=None,
        ) as (_, runtime_before):
            runtime_before.generator_factory.generation_writer = AsyncMock()
            runtime_before.generator_factory.generation_writer.write.return_value = LlmResponse(
                "profile-gen",
                _profile_extraction_json(
                    name="重启恢复验证画像",
                    statement="用户习惯在深夜专注攻克复杂问题。",
                    category=UserProfileCategory.HABITS_ROUTINES.value,
                    source_turn_ids=[1],
                ),
            )
            profile_job_id = (await _read_profile_jobs(database))[0].job_id
            claimed = await store.claim_memory_job(profile_job_id, frozenset({MemoryTaskKind.EXTRACT_PROFILE}))
            assert claimed is not None
            from features.memory.domain.execution import MemoryJobExecutionContext

            generator = runtime_before.generator_factory.build_user_profile_generator()
            progress = await generator.generate(MemoryJobExecutionContext(claimed))
            await store.complete_memory_stage(claimed.job_id, claimed.attempt, progress)
            # 阶段提交后任务已推进到 review 且仍停留在 RUNNING 状态（模拟进程在此中断）。
            interrupted_row = (await _read_profile_jobs(database))[0]
            assert interrupted_row.state == Phase.RUNNING.value
            assert interrupted_row.stage == "review"

        # 第二段进程重启：build_memory_runtime 收回 RUNNING -> READY 并保留 review 阶段进度。
        async with build_memory_runtime(
            database=database,
            config=config,
            base_url="https://example.invalid",
            api_key=SecretStr("gen-key"),
            list_pending_events=AsyncMock(return_value=()),
            ensure_event=AsyncMock(),
            defer_event=AsyncMock(),
            read_window=read_window,
            read_profile=read_profile,
            read_predecessor=AsyncMock(return_value=None),
            qdrant=None,
        ) as (_, runtime_after):
            reclaimed_row = (await _read_profile_jobs(database))[0]
            assert reclaimed_row.state == Phase.READY.value
            assert reclaimed_row.stage == "review"

            # 如果重启后重复调提取模型，立即失败断言。
            runtime_after.generator_factory.generation_writer = AsyncMock()
            runtime_after.generator_factory.generation_writer.write.side_effect = AssertionError("重启恢复不应重复执行 generate")
            runtime_after.generator_factory.review_writer = AsyncMock()
            runtime_after.generator_factory.review_writer.write.return_value = LlmResponse(
                "profile-review",
                _profile_review_add_json(
                    name="重启恢复验证画像",
                    statement="用户习惯在深夜专注攻克复杂问题。",
                    category=UserProfileCategory.HABITS_ROUTINES.value,
                    source_turn_ids=[1],
                ),
            )

            async with runtime_after.build_dispatcher(polling_interval=3600):
                await _wait_until(
                    lambda: _all_windows_covered(database, ("w-restart",)),
                )

            runtime_after.generator_factory.generation_writer.write.assert_not_called()
            runtime_after.generator_factory.review_writer.write.assert_awaited_once()

        snapshot_service = build_memory_snapshot_service(database)
        version = (await snapshot_service.get_snapshot_version("c1")).current_version
        page = await snapshot_service.list_snapshot_user_profiles(UserProfileListRequest(
            "c1", version, category=UserProfileCategory.HABITS_ROUTINES,
        ))
        assert len(page.items) == 1
        assert page.items[0].name == "重启恢复验证画像"
