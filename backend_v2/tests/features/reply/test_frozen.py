"""冻结输入：写出去再读回来必须一字不差，版本和字段对不上要当场拒绝。"""

import json
from dataclasses import fields

import pytest

from shared.errors import PermanentFailure, StoredPayloadError

from features.reply import ReplyService
from features.reply.domain.reply_input import ChatMessage, HistoryMessage, ReplyBudget, ReplyInput
from contracts.reply import ReplyDraft, ReplyRequest
from features.reply.stub_writer import StubReplyWriter
from tests.support.reply_inputs import build_input_processor, character_material


def reply_input() -> ReplyInput:
    """造一份内容完整的输入。"""

    return ReplyInput(
        conversation_id="c1",
        turn_id="t1",
        input_version=2,
        material=character_material(),
        history=(HistoryMessage("user", "一"), HistoryMessage("character", "二")),
        current_input=(HistoryMessage("user", "三"),),
        messages=(ChatMessage("system", "设定"), ChatMessage("user", "三")),
        estimated_tokens=42,
        token_counter_version="deepseek-v4:abcd",
    )


async def test_public_request_survives_freezing_and_draft_replay():
    service = ReplyService(build_input_processor(), StubReplyWriter("在呢"))
    request = ReplyRequest(conversation_id="c1", turn_id="t1", input_version=3)
    prompt = await service.compose_prompt(request)
    frozen = ReplyInput.from_frozen_json(prompt)
    assert (frozen.conversation_id, frozen.turn_id, frozen.input_version) == ("c1", "t1", 3)
    draft = await service.produce_reply(prompt)
    assert isinstance(draft, ReplyDraft)
    assert draft.content == "在呢"
    assert draft.raw_output is not None
    assert (draft.pose_name, draft.expression_name) == (None, None)
    replayed = service.parse_reply(prompt, draft.raw_output)
    assert isinstance(replayed, ReplyDraft)
    assert (replayed.content, replayed.raw_output) == (draft.content, draft.raw_output)
    assert replayed.pose_name == frozen.material.default_pose
    assert replayed.expression_name == frozen.material.default_expression


async def test_generation_and_replay_use_legacy_frozen_input_without_reassembly():
    data = json.loads(reply_input().to_frozen_json())
    del data["section_tokens"]
    prompt = json.dumps(data)

    async def fail_on_reload(_conversation_id):
        raise AssertionError("重放时不应重新读取角色资料")

    assembler = build_input_processor(material=fail_on_reload)
    service = ReplyService(assembler, StubReplyWriter("重试"))
    draft = await service.produce_reply(prompt)
    assert service.parse_reply(prompt, draft.raw_output).content == "重试"


def test_parse_reply_returns_public_draft():
    service = ReplyService(build_input_processor(), StubReplyWriter())
    raw = json.dumps({"response_zh": "在呢"})
    draft = service.parse_reply(reply_input().to_frozen_json(), raw)
    assert isinstance(draft, ReplyDraft)
    assert draft.content == "在呢"
    assert draft.raw_output == raw


def test_round_trip_is_lossless():
    original = reply_input()

    assert ReplyInput.from_frozen_json(original.to_frozen_json()) == original


def test_text_is_stable():
    assert reply_input().to_frozen_json() == reply_input().to_frozen_json()


def test_payload_covers_every_field():
    """存档的键要和 ReplyInput 的字段一一对上：加字段忘了编码，这里会红。"""

    payload = json.loads(reply_input().to_frozen_json())

    assert set(payload) - {"schema"} == {field.name for field in fields(ReplyInput)}


def test_unknown_schema_is_rejected():
    data = json.loads(reply_input().to_frozen_json())
    data["schema"] = 99

    with pytest.raises(StoredPayloadError, match="版本"):
        ReplyInput.from_frozen_json(json.dumps(data))


def test_missing_field_is_rejected():
    data = json.loads(reply_input().to_frozen_json())
    del data["messages"]

    with pytest.raises(StoredPayloadError, match="缺少字段"):
        ReplyInput.from_frozen_json(json.dumps(data))


def test_an_older_payload_without_section_tokens_still_loads():
    # 分节计数是后加的字段，格式没升版：旧任务手里的冻结输入按 0 读，照样能重试。
    data = json.loads(reply_input().to_frozen_json())
    del data["section_tokens"]

    restored = ReplyInput.from_frozen_json(json.dumps(data))

    assert restored.section_tokens == ReplyBudget()


def test_broken_json_is_rejected():
    with pytest.raises(StoredPayloadError, match="JSON"):
        ReplyInput.from_frozen_json("不是 JSON")


def test_corrupt_input_is_a_permanent_failure():
    # 读不懂的冻结内容重试也一样读不懂：任务层据此直接收尾，不再排队。
    assert issubclass(StoredPayloadError, PermanentFailure)


@pytest.mark.parametrize(
    "field, value", [("input_version", "1"), ("estimated_tokens", -5), ("turn_id", 7)],
)
def test_wrong_field_type_is_rejected(field, value):
    # 字段都在、类型不对：坏数据不该等到发给模型时才炸。
    data = json.loads(reply_input().to_frozen_json())
    data[field] = value

    with pytest.raises(StoredPayloadError, match="格式不对"):
        ReplyInput.from_frozen_json(json.dumps(data))
