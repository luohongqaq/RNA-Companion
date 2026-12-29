"""后台摘要：什么时候登记、生成结果怎么验收。"""

import json
from datetime import date, datetime, timezone

import pytest

from contracts.character import CharacterProfile
from contracts.context_compaction import CompactionState
from features.context_compaction import ContextCompactionService
from features.context_compaction.domain.policy import HandoffPolicy
from features.context_compaction.domain.summary import GeneratedSummary, SummaryOutputError
from features.context_compaction.input_processor import CompactionInputProcessor
from contracts.conversation import (
    WindowUsage, SourceMessage, WindowSource, TurnSource,
)
from shared.errors import PermanentFailure


REF = {"turn_id": "turn-1", "revision": 1, "window_id": "window-1"}


def turn(content="主人这两天在准备搬家，先出清旧物，已经列好清单。",
         reply="我记下了，搬家那天我提醒你。"):
    """造一个完整回合：一条用户消息，一条被采用的回复。"""
    created = datetime(2026, 12, 10, tzinfo=timezone.utc)
    local = date(2026, 12, 10)
    return TurnSource(
        turn_id="turn-1",
        window_id="window-1",
        turn_seq=1,
        input_version=1,
        user_messages=(
            SourceMessage(
                message_id="m1", turn_id="turn-1", message_seq=1, role="user",
                content=content, visual=None, created_at=created, local_date=local,
            ),
        ),
        accepted_reply=SourceMessage(
            message_id="m2", turn_id="turn-1", message_seq=2, role="character",
            content=reply, visual={"pose_name": "默认", "expression_name": "平静"},
            created_at=created, local_date=local,
        ),
    )


class FakeCounter:
    """一个字符算一个 token，够用。"""

    version = "fake"

    def count(self, text):
        return len(text)

    def count_messages(self, messages):
        return sum(len(content) for _, content in messages)


class FakeWriter:
    """按脚本返回正文，并记下收到的输入。"""

    def __init__(self, output):
        self.output = output
        self.calls = []

    async def write(self, system_prompt, payload):
        self.calls.append((system_prompt, payload))
        if isinstance(self.output, Exception):
            raise self.output
        return self.output


def output(**overrides):
    """造一份模型会返回的 JSON。"""
    data = {"summary": "主人在准备搬家。", "source_refs": [REF], "keywords": ["搬家"]}
    data.update(overrides)
    return data


def material():
    """角色材料。"""
    return CharacterProfile(
        name="角色", user_appellation="主人", card="卡", system_prompt="提示",
    )


async def load(_conversation_id):
    return material()


class FakeStore:
    """记下登记请求，并按预置返回摘要状态。"""

    def __init__(self, state: tuple[int | None, str] = (None, "pending")) -> None:
        """保存要返回的状态。"""
        self.registered: list[tuple[str, int]] = []
        self._state = state

    async def register_compaction_job(self, window_id: str, through_turn_seq: int) -> str:
        """记下请求并返回任务标识。"""
        self.registered.append((window_id, through_turn_seq))
        return "job-1"

    async def read_compaction_state(self, _window_id: str) -> CompactionState:
        """返回预先定好的状态。"""
        return CompactionState(*self._state)

    async def read_inherited_snapshot(self, _predecessor_id: str):
        """这个假仓储里没有前驱摘要。"""
        return None


def build(writer, *, store=None):
    """装配一个带假仓储的服务。"""
    return ContextCompactionService(
        writer, load, FakeCounter(), HandoffPolicy(), store=store or FakeStore(),
    )


async def test_request_compaction_registers_the_frozen_prefix():
    store = FakeStore()
    service = build(None, store=store)

    await service.request_compaction("window-1", WindowUsage(6_600, 60))

    assert store.registered == [("window-1", 56)]


async def test_request_compaction_registers_the_whole_window_at_the_hard_line():
    store = FakeStore()
    service = build(None, store=store)

    # 到硬线却一份任务都没有：补一份整窗摘要，冻结点取最后一轮。
    await service.request_compaction("window-1", WindowUsage(8_000, 60))

    assert store.registered == [("window-1", 60)]


async def test_request_compaction_does_nothing_when_a_summary_already_covers_the_window():
    store = FakeStore((56, "pending"))
    service = build(None, store=store)

    await service.request_compaction("window-1", WindowUsage(8_000, 60))

    assert store.registered == []


async def test_request_compaction_does_nothing_below_the_prepare_line():
    store = FakeStore()
    service = build(None, store=store)

    await service.request_compaction("window-1", WindowUsage(1_000, 10))

    assert store.registered == []


def test_payload_matches_the_summary_input_shape():
    payload = CompactionInputProcessor.build_compaction_payload(
        (turn(),), None, material(), HandoffPolicy(),
    )

    assert payload["owned_turns"][0]["user_messages"][0]["local_date"] == "2026-12-10"
    assert payload["owned_turns"][0]["accepted_reply"]["visual"]["pose_name"] == "默认"
    assert payload["allowed_source_refs"] == [REF]
    assert payload["CHARACTER_CONTEXT"]["name"] == "角色"
    assert payload["inherited_context"] is None
    assert payload["context_only_turns"] == []
    assert payload["summary_target_tokens"] < payload["summary_token_limit"]


def test_inherited_summary_is_carried_into_the_input():
    inherited = {
        "ref": {
            "predecessor_window_id": "window-0",
            "summary_snapshot_ref": {
                "snapshot_id": "snap-1", "content_hash": "h", "covered_through_turn_seq": 3,
            },
            "source_range": {"window_id": "window-0", "from_seq": 4, "through_seq": 5},
            "source_hash": None,
        },
        "snapshot": {
            "ref": {
                "snapshot_id": "snap-1", "content_hash": "h", "covered_through_turn_seq": 3,
            },
            "structured_summary": {
                "summary": "之前聊过搬家。",
                "source_refs": [{"turn_id": "old-1", "revision": 1, "window_id": "window-0"}],
                "keywords": ["搬家"],
            },
            "summary_text": "{\"历史\":\"之前聊过搬家。\"}",
        },
        "complete_turns": [],
        "memory_processing_pending": False,
    }

    payload = CompactionInputProcessor.build_compaction_payload(
        (turn(),), inherited, material(), HandoffPolicy(),
    )

    assert payload["inherited_context"] is inherited
    assert {"turn_id": "old-1", "revision": 1, "window_id": "window-0"} in payload["allowed_source_refs"]


async def test_a_good_summary_returns_its_text_structure_and_hash():
    service = build(FakeWriter(json.dumps(output())))

    summary = await service.compact(WindowSource("conv-1", (turn(),), None))

    assert isinstance(summary, GeneratedSummary)
    assert "搬家" in summary.summary_text
    assert summary.summary_json["summary"] == "主人在准备搬家。"
    assert summary.content_hash


async def test_an_out_of_range_ref_is_retryable():
    bad = output(source_refs=[{"turn_id": "other", "revision": 9, "window_id": "window-1"}])
    with pytest.raises(SummaryOutputError, match="冻结范围外"):
        await build(FakeWriter(json.dumps(bad))).compact(WindowSource("conv-1", (turn(),), None))


async def test_an_empty_source_is_permanent():
    with pytest.raises(PermanentFailure):
        await build(FakeWriter("{}")).compact(WindowSource("conv-1", (), None))


async def test_an_invalid_json_is_retryable():
    with pytest.raises(SummaryOutputError, match="JSON"):
        await build(FakeWriter("不是 JSON")).compact(WindowSource("conv-1", (turn(),), None))


async def test_short_window_can_have_a_longer_handoff_summary():
    turns = (turn(content="短", reply="也短"),)
    summary = await build(FakeWriter(json.dumps(output()))).compact(WindowSource("conv-1", turns, None))
    assert summary.summary_json["summary"] == "主人在准备搬家。"


async def test_short_window_must_still_respect_the_summary_budget():
    turns = (turn(content="短", reply="也短"),)
    data = output(summary="长" * (HandoffPolicy().summary_limit_tokens + 1))
    with pytest.raises(SummaryOutputError, match="超过上限"):
        await build(FakeWriter(json.dumps(data))).compact(WindowSource("conv-1", turns, None))


def test_handoff_is_due_only_at_the_hard_line():
    service = build(None)

    assert service.is_handoff_due(WindowUsage(8_000, 60)) is True
    assert service.is_handoff_due(WindowUsage(6_600, 60)) is False


@pytest.mark.parametrize(("tokens", "turns", "expected"), [
    (6_000, 60, None),
    (6_600, 60, 56),
    (7_000, 3, None),
    (8_000, 60, None),
    # 到硬线却只有 3 轮（整窗都是长消息）：凑不出保留 4 轮，整窗进摘要。
    (8_000, 3, 3),
])
def test_compute_freeze_point(tokens, turns, expected):
    assert build(FakeWriter("{}")).compute_freeze_point(WindowUsage(tokens, turns)) == expected
