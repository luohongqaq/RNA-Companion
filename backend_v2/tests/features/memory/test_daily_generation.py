"""验证日记素材包、编号回填、输出解析与模型适配器。"""

import json
from types import SimpleNamespace
from datetime import date, datetime, timezone

import pytest

from contracts.character import CharacterProfile
from contracts.conversation import InheritedSource, SourceMessage, TurnSource
from features.memory.domain.daily.document import PublishedDaily
from features.memory.domain.memory_source import PredecessorSummary, TurnRange
from features.memory.domain.daily.generation import DailyInput
from features.memory.domain.generation_input import WindowContext
from features.memory.production.daily.input_processor import DailyInputProcessor
from features.memory.config import MemoryConfig
from features.memory.production.daily.output_parser import DailyOutputParser
from features.memory.domain.daily.document import DailyDocument, DailyOutputError
from features.memory.domain.daily.generation import DailyWindowMeta, MaterialNumbering
from features.memory.domain.llm import MemoryLlmConfig
from features.memory.llm_writer import LlmMemoryWriter
from shared.llm import LlmMessage, LlmResponse, LlmUsage
from shared.errors import TemporaryFailure
from infrastructure.llm import LlmChatClient
from infrastructure.llm.providers import ZhipuAdapter


def message(turn_id: str, role: str, content: str, day: int = 3) -> SourceMessage:
    """造一条消息。"""
    return SourceMessage(
        message_id=f"{turn_id}-{role}",
        turn_id=turn_id,
        message_seq=1,
        role=role,
        content=content,
        visual=None,
        created_at=datetime(2026, 1, day, 9, tzinfo=timezone.utc),
        local_date=date(2026, 1, day),
    )


def turn(turn_id: str, *, day: int = 3) -> TurnSource:
    """造一个完整轮。"""
    return TurnSource(
        turn_id=turn_id,
        window_id="w1",
        turn_seq=int(turn_id[-1]) if turn_id[-1].isdigit() else 1,
        input_version=1,
        user_messages=(message(turn_id, "user", f"{turn_id} 的用户消息", day),),
        accepted_reply=message(turn_id, "character", f"{turn_id} 的回复", day),
    )


def window_meta() -> DailyWindowMeta:
    """造本窗元信息。"""
    return DailyWindowMeta(
        window_id="w1",
        conversation_id="conv1",
        character_id="c1",
        memory_date=date(2026, 1, 3),
        timezone="Asia/Shanghai",
    )


def request(
    turns=(turn("t1"), turn("t2")), *, earlier_date_turns=(), inherited=None,
    continuation_summary=None, base_daily=None,
):
    """按默认材料造一次生成请求。"""
    summary = (
        PredecessorSummary("s1", continuation_summary, TurnRange(1, 6), ())
        if continuation_summary else None
    )
    return DailyInputProcessor.build_daily_request(DailyInput(
        window=window_meta(),
        profile=CharacterProfile("阿凛", "阿凛", "角色卡", "回复格式"),
        window_context=WindowContext(turns, earlier_date_turns, inherited, summary),
        base=PublishedDaily("d1", 1, "hash", base_daily) if base_daily else None,
    ))


def test_daily_prompt_example_round_trips_through_parser():
    generation = request(tuple(turn(f"t{i}") for i in range(1, 5)))
    example = generation.system_prompt[generation.system_prompt.index("{"):]
    document = DailyOutputParser.parse_daily(example, generation)
    assert document.collect_source_turn_ids() == {"t1", "t2", "t3", "t4"}
    assert document.profile_facts[0].text == "他喜欢在清晨练琴。"


def output(**sections) -> str:
    """造一份模型输出。"""
    body = {
        "title": "雨停的那天",
        "memorable_moments": [
            {"kind": "milestone", "text": "一起看了海。", "source_turn_ids": [1]},
        ],
        "reflections": [{"text": "今天过得很慢。", "source_turn_ids": [2]}],
    }
    body.update(sections)
    return json.dumps(body, ensure_ascii=False)


def base_daily() -> DailyDocument:
    """造一份同日底稿，来源是上一窗的回合。"""
    return DailyDocument.from_output(
        {"title": "早些时候", "reflections": [{"text": "旧想法。", "source_turn_ids": ["t0"]}]},
        memory_date=date(2026, 1, 3), source_window_ids=("w0",),
    )


def test_the_numbering_is_one_based_and_deduped():
    numbering = MaterialNumbering.build(turn_ids=("t1", "t2", "t1"))

    assert numbering.turn_ids == ("t1", "t2")
    assert numbering.turn_number("t2") == 2
    assert numbering.turn_id(1) == "t1"
    assert numbering.allowed_turn_numbers() == [1, 2]


@pytest.mark.parametrize("number", [0, 3, "1", True, None])
def test_an_unknown_turn_number_is_rejected(number):
    numbering = MaterialNumbering.build(turn_ids=("t1", "t2"))

    with pytest.raises(ValueError):
        numbering.turn_id(number)


def test_a_meta_needs_identifiers_and_a_date():
    with pytest.raises(ValueError):
        DailyWindowMeta("w1", "c1", "c1", date(2026, 1, 3), "  ")
    with pytest.raises(ValueError):
        DailyWindowMeta("w1", "c1", "c1", "2026-01-03", "Asia/Shanghai")


def test_the_payload_carries_every_daily_material_without_raw_ids():
    payload = request().payload

    assert payload["CHARACTER_CONTEXT"] == {
        "name": "阿凛", "user_appellation": "阿凛", "card": "角色卡",
    }
    assert payload["WINDOW_META"] == {"memory_date": "2026-01-03", "timezone": "Asia/Shanghai"}
    assert [item["turn"] for item in payload["WINDOW_TURNS"]] == [1, 2]
    for item in payload["WINDOW_TURNS"]:
        for message in (*item["user_messages"], item["accepted_reply"]):
            assert set(message) == {"role", "content", "created_at", "local_date"}
    assert payload["WINDOW_TURNS"][0]["user_messages"][0]["local_date"] == "2026-01-03"
    assert payload["WINDOW_TURNS"][0]["accepted_reply"]["role"] == "character"
    assert payload["BASE_DAILY"] is None
    assert payload["EARLIER_DATE_TURNS"] == []
    assert payload["INHERITED_CONTEXT"] is None
    assert payload["ALLOWED_SOURCE_TURN_IDS"] == [1, 2]
    flat = json.dumps(payload, ensure_ascii=False)
    assert "t1-user" not in flat and "w1" not in flat


def test_earlier_date_and_inherited_turns_join_the_numbering():
    request_ = request(
        turns=(turn("t2"),),
        earlier_date_turns=(turn("t1"),),
        inherited=InheritedSource(
            predecessor_window_id="w0", through_seq=9, complete_turns=(turn("t0"),),
        ),
        continuation_summary="上一窗聊了搬家。",
    )

    assert request_.numbering.turn_ids == ("t2", "t1", "t0")
    assert request_.payload["ALLOWED_SOURCE_TURN_IDS"] == [1, 2, 3]
    assert request_.payload["INHERITED_CONTEXT"]["complete_turns"][0]["turn"] == 3
    assert "predecessor_window_id" not in request_.payload["INHERITED_CONTEXT"]
    assert request_.payload["CONTINUATION_EPISODE_SUMMARY"] == "上一窗聊了搬家。"
    assert '"message":' not in json.dumps(request_.payload)

    # 模拟旧任务保存的两套编号。恢复时只去掉消息编号，不能改动原始快照。
    source = request_.review_source()
    legacy = json.loads(json.dumps(source.to_json()))
    material = legacy["payload"]
    material["CONTEXT_ONLY_TURNS"] = material.pop("EARLIER_DATE_TURNS")
    assert type(source).from_json(legacy) == source
    assert "EARLIER_DATE_TURNS" not in material
    legacy["message_ids"] = []
    for group in (
        material["WINDOW_TURNS"], material["CONTEXT_ONLY_TURNS"],
        material["INHERITED_CONTEXT"]["complete_turns"],
    ):
        for item in group:
            for message in (*item["user_messages"], item["accepted_reply"]):
                message["message"] = len(legacy["message_ids"]) + 1
                legacy["message_ids"].append(f"m{message['message']}")
    assert type(source).from_json(legacy) == source
    assert material["WINDOW_TURNS"][0]["user_messages"][0]["message"] == 1


def test_a_base_daily_extends_the_windows_and_numbering():
    base = base_daily()

    request_ = request(base_daily=base)

    assert request_.source_window_ids == ("w0", "w1")
    assert request_.numbering.turn_ids == ("t1", "t2", "t0")
    assert request_.payload["ALLOWED_SOURCE_TURN_IDS"] == [1, 2, 3]
    assert request_.payload["BASE_DAILY"]["title"] == "早些时候"
    assert request_.payload["BASE_DAILY"]["reflections"][0]["source_turn_ids"] == [3]
    assert "source_window_ids" not in request_.payload["BASE_DAILY"]


def test_the_system_prompt_replaces_the_appellation():
    assert "{{ user_name }}" not in request().system_prompt
    assert "阿凛" in request().system_prompt


def test_numbers_are_backfilled_into_real_turn_ids():
    document = DailyOutputParser.parse_daily(output(), request())

    assert document.memorable_moments[0].source_turn_ids == ("t1",)
    assert document.reflections[0].source_turn_ids == ("t2",)
    assert document.source_window_ids == ("w1",)
    assert document.memory_date == date(2026, 1, 3)


def test_a_base_daily_reference_is_cited_by_its_number():
    document = DailyOutputParser.parse_daily(
        output(reflections=[{"text": "旧想法还在。", "source_turn_ids": [3]}]),
        request(base_daily=base_daily()),
    )

    assert document.reflections[0].source_turn_ids == ("t0",)


def test_a_fenced_body_is_accepted():
    document = DailyOutputParser.parse_daily(f"```json\n{output()}\n```", request())

    assert document.title == "雨停的那天"


@pytest.mark.parametrize("content", [
    "不是 JSON",
    json.dumps({"title": "只有标题", "reflections": [{"text": "好。", "source_turn_ids": [9]}]}),
    output(memorable_moments=[
        {"kind": "milestone", "text": "看海。", "source_turn_ids": ["t1"]},
    ]),
])
def test_a_bad_body_is_reported_as_output_error(content):
    with pytest.raises(DailyOutputError):
        DailyOutputParser.parse_daily(content, request())


def test_the_config_reads_the_generation_model(monkeypatch):
    monkeypatch.setenv("RNA_V2_MEMORY_GENERATION_MODEL", "glm-5.3-flash")

    config = MemoryConfig(_env_file=None)
    llm = config.llm_config()

    assert llm.model == "glm-5.3-flash"
    assert llm.timeout_seconds == 300.0
    assert llm.max_output_tokens == 100000
    assert llm.reasoning_effort == "low"


def test_the_llm_config_validates_its_fields():
    with pytest.raises(ValueError):
        MemoryLlmConfig(model="  ")
    with pytest.raises(ValueError):
        MemoryLlmConfig(model="m", timeout_seconds=0)
    with pytest.raises(ValueError):
        MemoryLlmConfig(model="m", max_output_tokens=0)


class FakeCompletions:
    """假的模型客户端：按预置结果返回或抛错。"""

    def __init__(self, content: str | None = None, error: Exception | None = None) -> None:
        self.content = content
        self.error = error
        self.requests: list[dict] = []

    async def create(self, **request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        message = type("Message", (), {"content": self.content})()
        choice = type("Choice", (), {"message": message})()
        usage = type("Usage", (), {"prompt_tokens": 12, "completion_tokens": 34})()
        return type("Response", (), {"choices": [choice], "usage": usage})()


@pytest.mark.parametrize("fields, hit, miss", [
    ({"prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 20}, 0, 20),
    ({"prompt_tokens_details": SimpleNamespace(cached_tokens=15)}, 15, None),
    ({"prompt_tokens_details": {"cached_tokens": 9}}, 9, None),
    ({}, None, None),
])
def test_cache_counts_preserve_zero_and_unknown(fields, hit, miss):
    response = SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=20, **fields))
    usage = ZhipuAdapter().parse_response(response, "m").usage
    assert (usage.cache_hit_tokens, usage.cache_miss_tokens) == (hit, miss)


class FakeSdk:
    """只带 chat.completions.create 的客户端。"""

    def __init__(self, completions: FakeCompletions) -> None:
        self.chat = type("Chat", (), {"completions": completions})()


def fake_chat_client(completions):
    return LlmChatClient(FakeSdk(completions), ZhipuAdapter())


async def test_the_adapter_sends_the_prompt_and_the_payload():
    completions = FakeCompletions(content=output())
    writer = LlmMemoryWriter(fake_chat_client(completions), MemoryLlmConfig(model="glm-5.3-flash"))

    content = await writer.write((
        LlmMessage("system", "系统提示词"),
        LlmMessage("user", json.dumps({"WINDOW_META": {"memory_date": "2026-01-03"}})),
    ))

    assert content == LlmResponse("glm-5.3-flash", output(), usage=LlmUsage(12, 34))
    sent = completions.requests[0]
    assert sent["model"] == "glm-5.3-flash"
    assert sent["messages"][0]["content"] == "系统提示词"
    assert json.loads(sent["messages"][1]["content"])["WINDOW_META"]["memory_date"] == "2026-01-03"
    assert sent["response_format"] == {"type": "json_object"}


async def test_the_adapter_reports_a_failed_call():
    writer = LlmMemoryWriter(
        fake_chat_client(FakeCompletions(error=TimeoutError("boom"))), MemoryLlmConfig(model="m"),
    )

    with pytest.raises(TemporaryFailure):
        await writer.write((LlmMessage("system", "系统提示词"), LlmMessage("user", "{}")))


async def test_the_adapter_reports_an_empty_body():
    writer = LlmMemoryWriter(
        fake_chat_client(FakeCompletions(content="   ")), MemoryLlmConfig(model="m"),
    )

    result = await writer.write((LlmMessage("system", "系统提示词"), LlmMessage("user", "{}")))
    assert result == LlmResponse("m", "   ", usage=LlmUsage(12, 34))
