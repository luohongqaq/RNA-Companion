"""验证 10.3e 用户画像单事务发布、MVCC 快照推进、并发冲突回退与事务回滚。"""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from features.memory.domain.profile.extraction import UserProfileExtraction
from .profile_samples import profile_draft
from contracts.conversation import SealedWindowFacts
from contracts.memory import UserProfileListRequest, UserProfileCategory, UserProfileOperation, UserProfileStatus
from features.memory import MemorySnapshotService, SQLiteMemoryStore, migrate
from features.memory.domain.execution import MemoryJobExecutionContext
from features.memory.domain.job import MemoryTaskKind, StageCommitResult
from features.memory.domain.profile import (
    UserProfileChange,
    UserProfileDocument,
    UserProfileJobProgress,
    UserProfileReviewBase,
    UserProfileReviewResult,
    UserProfileReviewSource,
    UserProfileTurnEvidence,
)
from features.memory.domain.snapshot import MemorySnapshotChange, SnapshotMemoryType
from features.memory.production.user_profile.generator import UserProfileGenerator
from features.memory.production.user_profile.input_processor import UserProfileInputProcessor
from features.memory.production.user_profile.output_parser import UserProfileOutputParser
from features.memory.store.orm_models import (
    MemoryDailyRow,
    MemoryDocumentVersionRow,
    MemoryJobRow,
    MemorySnapshotRow,
    UserProfileFactRow,
)
from features.memory.store.snapshot.update_snapshot import SnapshotUpdating
from features.memory.window_task_builder import UserProfileTaskBuilder
from features.memory.writer import MemoryWriter
from infrastructure.sqlite import open_sqlite
from shared.errors import NotFoundError, StoredPayloadError
from shared.time import BackendTime


def _source_for_draft():
    return UserProfileReviewSource(
        source_window_ids=("w1",), character_id="char", user_appellation="主人", payload={},
        turn_evidences=(UserProfileTurnEvidence(1, "turn1", "w1", _time(15), ("我改喝热茶了。",)),),
    )


def _time(day: int) -> datetime:
    return datetime(2026, 4, day, 12, 0, tzinfo=timezone.utc)


class _DummyWriter(MemoryWriter):
    async def write(self, messages):
        raise AssertionError("publish 阶段不得调用模型")


async def _seed_profile_with_snapshot(
    db, *, fact_id: str, category: UserProfileCategory, day: int, statement: str,
) -> UserProfileDocument:
    doc = UserProfileDocument(
        fact_id=fact_id,
        character_id="char",
        category=category,
        name=f"画像-{fact_id}",
        statement=statement,
        acquired_at=_time(day),
        usage_scenarios=(f"场景-{fact_id}",),
        evidence_turn_ids=(f"old-turn-{day}",),
        evidence_quotes=(f"旧原话-{fact_id}",),
    )
    async with db.transaction() as session:
        session.add(UserProfileFactRow(
            fact_id=fact_id,
            character_id="char",
            category=category.value,
            name=doc.name,
            status=UserProfileStatus.ACTIVE.value,
            current_revision=1,
            content_hash=doc.content_hash(),
            first_seen_at=doc.acquired_at,
            acquired_at=doc.acquired_at,
            created_at=doc.acquired_at,
            updated_at=doc.acquired_at,
        ))
        session.add(MemoryDocumentVersionRow(
            document_id=fact_id,
            revision=1,
            kind="profile",
            parent_revision=None,
            content_hash=doc.content_hash(),
            document_json=doc.to_json(),
            format_version=1,
            created_at=doc.acquired_at,
        ))
        await SnapshotUpdating(session).run(
            "char",
            (MemorySnapshotChange(SnapshotMemoryType.PROFILE, fact_id, 1, updated_at=doc.acquired_at),),
            now=doc.acquired_at,
        )
    return doc


async def _prepare_publish_job(
    db, store: SQLiteMemoryStore, *, window_ids: tuple[str, ...], draft: UserProfileExtraction, review_result: UserProfileReviewResult,
):
    """登记窗口任务并将队尾任务推进到 publish 阶段。"""
    builder = UserProfileTaskBuilder()
    for idx, window_id in enumerate(window_ids, start=1):
        facts = SealedWindowFacts(
            window_id=window_id,
            conversation_id="conv-1",
            character_id="char",
            predecessor_window_id=window_ids[idx - 2] if idx > 1 else None,
            sealed_at=_time(10 + idx),
            through_turn_seq=2,
            turn_total=2,
            complete_count=2,
            attribution_dates=(date(2026, 4, 10 + idx),),
        )
        await store.register_window_tasks(builder.registration_for(facts), builder.build_tasks(facts))

    # 让最后一个窗口任务领取（若有多窗，把前面的模拟成退避中让后窗接管）
    if len(window_ids) > 1:
        async with db.transaction() as session:
            rows = (await session.scalars(select(MemoryJobRow))).all()
            for r in rows:
                if r.window_id != window_ids[-1]:
                    r.available_at = BackendTime.now() + timedelta(hours=1)

    kinds = frozenset({MemoryTaskKind.EXTRACT_PROFILE})
    candidate = (await store.scan_memory_jobs(kinds, limit=5))[0]
    claimed = await store.claim_memory_job(candidate.job_id, kinds)
    assert claimed is not None

    source = UserProfileReviewSource(
        source_window_ids=window_ids,
        character_id="char",
        user_appellation="主人",
        payload={},
        turn_evidences=(
            UserProfileTurnEvidence(1, "turn1", window_ids[0], _time(15), ("我改喝热茶了。",)),
            UserProfileTurnEvidence(2, "turn2", window_ids[-1], _time(16), ("忘掉以前熬夜那条。",)),
        ),
    )
    gen_progress = UserProfileJobProgress(review_source=source, drafts=(draft,))
    assert await store.complete_memory_stage(claimed.job_id, claimed.attempt, gen_progress) is StageCommitResult.COMMITTED

    rev_progress = replace(gen_progress, review_result=review_result)
    assert await store.complete_memory_stage(claimed.job_id, claimed.attempt, rev_progress) is StageCommitResult.COMMITTED
    return replace(claimed, stage="publish", progress=rev_progress)


async def test_publish_all_four_operations_advances_snapshot_and_marks_all_windows(tmp_path):
    async with open_sqlite(tmp_path / "profile_pub_4ops.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        snapshot_service = MemorySnapshotService(store)

        pf_rev = await _seed_profile_with_snapshot(
            db, fact_id="pf-rev", category=UserProfileCategory.INTERESTS_TASTES, day=1, statement="喜欢冰美式。",
        )
        pf_arc = await _seed_profile_with_snapshot(
            db, fact_id="pf-arc", category=UserProfileCategory.HABITS_ROUTINES, day=2, statement="经常熬夜。",
        )
        pf_m1 = await _seed_profile_with_snapshot(
            db, fact_id="pf-m1", category=UserProfileCategory.INTERESTS_TASTES, day=3, statement="喜欢绿茶。",
        )
        pf_m2 = await _seed_profile_with_snapshot(
            db, fact_id="pf-m2", category=UserProfileCategory.INTERESTS_TASTES, day=4, statement="喜欢乌龙茶。",
        )
        version_before = (await snapshot_service.get_snapshot_version("char")).current_version

        draft = profile_draft(_source_for_draft(),
            {"category": "interests_tastes", "related_categories": ["habits_routines"], "name": "喝茶", "statement": "改喝热茶。"},
        )
        active = {"pf-rev": pf_rev, "pf-arc": pf_arc, "pf-m1": pf_m1, "pf-m2": pf_m2}
        base = UserProfileReviewBase.from_revisions({fid: 1 for fid in active})
        source = UserProfileReviewSource(
            source_window_ids=("w1", "w2"),
            character_id="char",
            user_appellation="主人",
            payload={},
            turn_evidences=(
                UserProfileTurnEvidence(1, "turn1", "w1", _time(15), ("我改喝热茶了。",)),
                UserProfileTurnEvidence(2, "turn2", "w2", _time(16), ("忘掉以前熬夜那条。",)),
            ),
        )
        changes = (
            UserProfileChange(
                operation=UserProfileOperation.ADD,
                source_turn_ids=("turn1",),
                category=UserProfileCategory.INTERESTS_TASTES,
                name="偏好热饮",
                statement="主人现在偏好喝热饮。",
                usage_scenarios=("聊饮品时",),
            ),
            UserProfileChange(
                operation=UserProfileOperation.REVISE,
                target_id="pf-rev",
                source_turn_ids=("turn1",),
                change_reason="改喝热茶",
                category=UserProfileCategory.INTERESTS_TASTES,
                name="改喝热茶",
                statement="主人改喝热茶，不再喝冰美式。",
                usage_scenarios=("聊饮品时",),
            ),
            UserProfileChange(
                operation=UserProfileOperation.ARCHIVE,
                target_id="pf-arc",
                source_turn_ids=("turn2",),
                change_reason="用户明确要求忘掉熬夜记录",
            ),
            UserProfileChange(
                operation=UserProfileOperation.MERGE,
                target_id="pf-m1",
                merge_ids=("pf-m2",),
                source_turn_ids=(),
                change_reason="合并茶叶偏好",
                category=UserProfileCategory.INTERESTS_TASTES,
                name="喜欢绿茶和乌龙茶",
                statement="主人长期喜欢绿茶与乌龙茶。",
                usage_scenarios=("聊茶叶时",),
            ),
        )
        review_result = UserProfileReviewResult.build(base, active, source, changes)
        publish_job = await _prepare_publish_job(
            db, store, window_ids=("w1", "w2"), draft=draft, review_result=review_result,
        )

        # 通过 UserProfileGenerator.publish() + complete_memory_stage() 原子发布
        processor = UserProfileInputProcessor(store, None, None, None)  # type: ignore[arg-type]
        generator = UserProfileGenerator(
            processor, UserProfileOutputParser(),
            writer=_DummyWriter(), append_usage=store.append_memory_usage,
        )
        out_progress = await generator.publish(MemoryJobExecutionContext(job=publish_job))
        commit = await store.complete_memory_stage(publish_job.job_id, publish_job.attempt, out_progress)
        assert commit is StageCommitResult.COMMITTED

        # 1. 快照版本号原子递增 1，且在线快照立刻反映 4 种操作结果
        version_after = (await snapshot_service.get_snapshot_version("char")).current_version
        assert version_after == version_before + 1

        active_page = await snapshot_service.list_snapshot_user_profiles(UserProfileListRequest("char", version_after))
        active_ids = {item.document_id for item in active_page.items}
        added_id = next(doc.fact_id for doc in review_result.documents if doc.operation is UserProfileOperation.ADD)
        assert active_ids == {added_id, "pf-rev", "pf-m1"}
        assert "pf-arc" not in active_ids
        assert "pf-m2" not in active_ids

        # 旧快照依然能看到归档前的 pf-arc（MVCC 隔离完好）
        old_arc = await snapshot_service.get_snapshot_user_profile("char", version_before, "pf-arc")
        assert old_arc.revision == 1
        with pytest.raises(NotFoundError):
            await snapshot_service.get_snapshot_user_profile("char", version_after, "pf-arc")

        # 2. 两窗均打上 completed_by，当前任务变为 done
        async with db.db_session() as session:
            jobs = (await session.scalars(select(MemoryJobRow).order_by(MemoryJobRow.window_id))).all()
            assert [j.completed_by for j in jobs] == [publish_job.job_id, publish_job.job_id]
            current_row = await session.get(MemoryJobRow, publish_job.job_id)
            assert current_row is not None and current_row.state == "done"


async def test_publish_noop_does_not_bump_snapshot_and_other_memory_does_not_trigger_rereview(tmp_path):
    async with open_sqlite(tmp_path / "profile_pub_noop.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        snapshot_service = MemorySnapshotService(store)

        pf_1 = await _seed_profile_with_snapshot(
            db, fact_id="pf-1", category=UserProfileCategory.INTERESTS_TASTES, day=1, statement="喜欢热茶。",
        )
        version_before = (await snapshot_service.get_snapshot_version("char")).current_version

        draft = profile_draft(_source_for_draft(),
            {"category": "interests_tastes", "name": "喜欢热茶", "statement": "喜欢热茶。"},
        )
        source = UserProfileReviewSource(
            source_window_ids=("w1",), character_id="char", user_appellation="主人", payload={},
            turn_evidences=(UserProfileTurnEvidence(1, "turn1", "w1", _time(15), ("喜欢热茶。",)),),
        )
        noop_result = UserProfileReviewResult.build(
            UserProfileReviewBase.from_revisions({"pf-1": 1}), {"pf-1": pf_1}, source, (),
        )
        publish_job = await _prepare_publish_job(
            db, store, window_ids=("w1",), draft=draft, review_result=noop_result,
        )

        # 在发布前，同角色发布了一篇日记（推进了全局 snapshot_version）→ 不影响画像底稿，不触发重审！
        async with db.transaction() as session:
            session.add(MemoryDailyRow(
                document_id="daily-1", character_id="char", memory_date=date(2026, 4, 15),
                title="晴天", current_revision=1, content_hash="h-d1",
                published_at=_time(15), created_at=_time(15), updated_at=_time(15),
            ))
            session.add(MemoryDocumentVersionRow(
                document_id="daily-1", revision=1, kind="daily", parent_revision=None,
                content_hash="h-d1", document_json={"title": "晴天"}, format_version=1,
                created_at=_time(15),
            ))
            await SnapshotUpdating(session).run(
                "char",
                (MemorySnapshotChange(SnapshotMemoryType.DAILY, "daily-1", 1, memory_date=date(2026, 4, 15), updated_at=_time(15)),),
                now=_time(15),
            )
        version_after_daily = (await snapshot_service.get_snapshot_version("char")).current_version
        assert version_after_daily == version_before + 1

        commit = await store.complete_memory_stage(publish_job.job_id, publish_job.attempt, publish_job.progress)
        assert commit is StageCommitResult.COMMITTED
        # 空操作没有再次推进 snapshot_version
        assert (await snapshot_service.get_snapshot_version("char")).current_version == version_after_daily
        async with db.db_session() as session:
            row = await session.get(MemoryJobRow, publish_job.job_id)
            assert row is not None and row.state == "done" and row.completed_by == publish_job.job_id


async def test_publish_concurrent_conflict_resets_to_review_and_rollback_on_error(tmp_path):
    async with open_sqlite(tmp_path / "profile_pub_conflict.db") as db:
        await migrate(db)
        store = SQLiteMemoryStore(db)
        pf_1 = await _seed_profile_with_snapshot(
            db, fact_id="pf-1", category=UserProfileCategory.INTERESTS_TASTES, day=1, statement="喜欢绿茶。",
        )
        draft = profile_draft(_source_for_draft(),
            {"category": "interests_tastes", "name": "改喝红茶", "statement": "改喝红茶。"},
        )
        source = UserProfileReviewSource(
            source_window_ids=("w1",), character_id="char", user_appellation="主人", payload={},
            turn_evidences=(UserProfileTurnEvidence(1, "turn1", "w1", _time(15), ("我改喝红茶。",)),),
        )
        change = UserProfileChange(
            operation=UserProfileOperation.REVISE, target_id="pf-1", source_turn_ids=("turn1",),
            change_reason="改喝红茶", category=UserProfileCategory.INTERESTS_TASTES,
            name="改喝红茶", statement="主人改喝红茶。", usage_scenarios=("聊饮品时",),
        )
        review_result = UserProfileReviewResult.build(
            UserProfileReviewBase.from_revisions({"pf-1": 1}), {"pf-1": pf_1}, source, (change,),
        )
        publish_job = await _prepare_publish_job(
            db, store, window_ids=("w1",), draft=draft, review_result=review_result,
        )

        # 模拟并发：pf-1 在 publish 前已升到 rev=2
        pf_1_v2 = replace(pf_1, statement="并发改写版本。", acquired_at=_time(14))
        async with db.transaction() as session:
            row = await session.get(UserProfileFactRow, "pf-1")
            assert row is not None
            row.current_revision = 2
            row.content_hash = pf_1_v2.content_hash()
            session.add(MemoryDocumentVersionRow(
                document_id="pf-1", revision=2, kind="profile", parent_revision=1,
                content_hash=pf_1_v2.content_hash(), document_json=pf_1_v2.to_json(),
                format_version=1, created_at=_time(14),
            ))

        commit = await store.complete_memory_stage(publish_job.job_id, publish_job.attempt, publish_job.progress)
        assert commit is StageCommitResult.SOURCE_CHANGED
        async with db.db_session() as session:
            # 并发写入的 rev=2 未被覆盖
            fact_row = await session.get(UserProfileFactRow, "pf-1")
            assert fact_row is not None and fact_row.current_revision == 2
            # 任务仅退回 review 重审，未退回 generate
            job_row = await session.get(MemoryJobRow, publish_job.job_id)
            assert job_row is not None and job_row.stage == "review" and job_row.state == "ready"
            # 没有残留的 rev=3
            versions = (await session.scalars(
                select(MemoryDocumentVersionRow.revision).where(MemoryDocumentVersionRow.document_id == "pf-1")
            )).all()
            assert sorted(versions) == [1, 2]

        # 验证原子回滚：若待发布文档角色归属异常，整笔事务回滚（已写入的 add 也不落库）
        bad_doc = replace(pf_1, fact_id="pf-bad", character_id="wrong-char")
        bad_result = UserProfileReviewResult(
            base=UserProfileReviewBase.from_revisions({"pf-1": 2}),
            documents=(
                UserProfileDocument(
                    fact_id="pf-good-add", character_id="char",
                    category=UserProfileCategory.INTERESTS_TASTES, name="应回滚",
                    statement="这条新增必须随异常一起回滚。", acquired_at=_time(15),
                ),
                bad_doc,
            ),
        )
        # 重新领取并推进到 publish 测回滚
        kinds = frozenset({MemoryTaskKind.EXTRACT_PROFILE})
        reclaimed = await store.claim_memory_job(publish_job.job_id, kinds)
        assert reclaimed is not None
        rev_p = replace(reclaimed.user_profile_progress, review_result=bad_result)
        assert await store.complete_memory_stage(reclaimed.job_id, reclaimed.attempt, rev_p) is StageCommitResult.COMMITTED
        with pytest.raises(StoredPayloadError):
            await store.complete_memory_stage(reclaimed.job_id, reclaimed.attempt, rev_p)
        async with db.db_session() as session:
            assert await session.get(UserProfileFactRow, "pf-good-add") is None
            snaps = (await session.scalars(
                select(MemorySnapshotRow).where(MemorySnapshotRow.document_id == "pf-good-add")
            )).all()
            assert snaps == []
