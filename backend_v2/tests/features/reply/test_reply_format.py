"""与模型的约定：消息怎么排，返回怎么读，坏输出怎么兜。"""

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from features.reply.domain.llm import ReplyOutputError, ReplyTruncatedError
from features.reply.domain.reply_input import ChatMessage, HistoryMessage
from shared.errors import InvalidStateError
from shared.time import BackendTime
from features.reply.prompts import REPLY_ANCHOR
from features.reply.input_processor import ReplyInputProcessor
from features.reply.output_parser import ReplyOutputParser
from tests.support.reply_inputs import character_material


def parse(content: str):
    """按默认材料读一条回复。

    Args:
        content: 模型返回的原文。

    Returns:
        候选回复。
    """

    return ReplyOutputParser.read_reply(
        content, character_material(), finish_reason="stop",
    )


def test_system_message_holds_prompt_and_card():
    messages = ReplyInputProcessor.build_messages(character_material(), (), ())

    # 一条 system（提示词 + 角色卡 + 输出要求 + 上下文规则）加一条锚点。
    assert len(messages) == 2
    assert messages[0].role == "system"
    # 三段按固定顺序拼：说明（末尾接着输出契约）→ 角色卡 → 上下文规则。
    assert messages[0].content.startswith("y" * 10)
    assert "【角色卡】\n" + "x" * 10 in messages[0].content
    assert "这次想起的只是部分记忆" in messages[0].content
    assert "只说自己记得的范围" in messages[0].content
    assert messages[0].content.index("y" * 10) < messages[0].content.index("【角色卡】")
    assert messages[0].content.endswith("回复策略。")
    assert messages[1].content == REPLY_ANCHOR


def test_history_uses_assistant_for_character_messages():
    messages = ReplyInputProcessor.build_messages(
        character_material(),
        [HistoryMessage("user", "一"), HistoryMessage("character", "二")],
        [HistoryMessage("user", "三")],
    )

    assert [(message.role, message.content) for message in messages[1:3]] == [
        ("user", "一"),
        ("assistant", "二"),
    ]
    assert messages[-1] == ChatMessage("user", "三")


def test_history_messages_carry_their_recorded_time():
    created_at = datetime(2026, 12, 10, 16, 25, tzinfo=timezone.utc)
    messages = ReplyInputProcessor.build_messages(
        character_material(),
        [HistoryMessage("user", "一", created_at)],
        [HistoryMessage("user", "二")],
    )

    stamped = next(message for message in messages if message.content.endswith("一"))
    assert stamped.content == f"[{BackendTime.local(created_at):%Y-%m-%d %H:%M}] 一"
    # 当前回合不加时间戳：就在眼前的东西不需要标注。
    assert messages[-1].content == "二"


def test_history_without_a_time_is_sent_as_is():
    messages = ReplyInputProcessor.build_messages(
        character_material(), [HistoryMessage("user", "一")], (),
    )

    assert next(message for message in messages if message.content.endswith("一")).content == "一"


def test_inherited_summary_sits_between_the_card_and_the_history():
    messages = ReplyInputProcessor.build_messages(
        character_material(),
        [HistoryMessage("user", "一")],
        [HistoryMessage("user", "二")],
        inherited_summary='{"历史":"以前聊过的事"}',
    )

    summary = [index for index, message in enumerate(messages) if "【上一段对话】" in message.content]
    history = [index for index, message in enumerate(messages) if message.content == "一"]
    assert len(summary) == 1
    assert messages[summary[0]].role == "system"
    assert "以前聊过的事" in messages[summary[0]].content
    assert summary[0] < history[0]


def test_without_a_summary_no_reference_message_is_added():
    messages = ReplyInputProcessor.build_messages(character_material(), (), ())

    assert all("【上一段对话】" not in message.content for message in messages)
    assert messages[-1].content == REPLY_ANCHOR


def test_blank_card_is_skipped():
    material = character_material()
    blank = type(material)(
        character_name=material.character_name,
        user_appellation=material.user_appellation,
        card="   ",
        system_prompt=material.system_prompt,
        poses=(),
        expressions=(),
        default_pose="",
        default_expression="",
    )

    messages = ReplyInputProcessor.build_messages(blank, (), ())

    assert "y" * 10 in messages[0].content
    assert "【角色卡】" not in messages[0].content


def card_with_examples(reply_json: str = '{"response_zh":"在。","visual":{"pose_name":"正面自然站姿","expression_name":"平静"}}'):
    """造一张带固定示例的角色卡。"""

    card = (
        "## 身份\n\n鲸鱼娘。\n\n"
        "## 固定示例\n示例只示范怎么说。\n"
        "### 示例1：被夸时害羞\n\n"
        "｛｛user｝｝： 你今天挺可爱的。\n"
        f"{character_material().character_name}： {reply_json}\n"
    )
    return replace(character_material(), card=card)


def test_fixed_examples_become_user_and_assistant_messages():
    messages = ReplyInputProcessor.build_messages(card_with_examples(), (), ())

    # 示例原文从角色卡里抽走，换成一句说明。
    assert "## 固定示例" in messages[0].content
    assert "你今天挺可爱的" not in messages[0].content
    assert "突" not in messages[0].content
    # 示例本身是一问一答，回复原样保留。
    assert [(m.role, m.content) for m in messages[1:3]] == [
        ("system", "【独立固定示例】\n示例1：被夸时害羞\n以下仅为表达示范，不属于真实历史，也不与其他示例构成连续经历。"),
        ("user", "你今天挺可爱的。"),
    ]
    assert messages[3].role == "assistant"
    assert messages[3].content.startswith('{"response_zh"')


def test_examples_come_before_history_and_are_closed_by_a_marker():
    messages = ReplyInputProcessor.build_messages(
        card_with_examples(), [HistoryMessage("user", "旧")], [HistoryMessage("user", "新")],
    )

    closing = next(i for i, m in enumerate(messages) if m.content.startswith("【固定示例结束】"))
    assert messages[closing + 1] == ChatMessage("user", "旧")
    assert messages[-1] == ChatMessage("user", "新")


def test_card_without_examples_is_left_alone():
    messages = ReplyInputProcessor.build_messages(character_material(), (), ())

    assert "【角色卡】\n" + "x" * 10 in messages[0].content
    assert "固定示例" not in messages[0].content


def test_broken_example_reply_is_rejected():
    with pytest.raises(InvalidStateError, match="完整"):
        ReplyInputProcessor.build_messages(card_with_examples("不是 JSON"), (), ())


def test_current_input_is_last():
    messages = ReplyInputProcessor.build_messages(
        character_material(),
        [HistoryMessage("user", "旧")],
        [HistoryMessage("user", "新")],
    )

    assert messages[-1] == ChatMessage("user", "新")


def test_time_is_its_own_message_right_before_the_current_input():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    history, current = [HistoryMessage("user", "旧")], [HistoryMessage("user", "新")]

    plain = ReplyInputProcessor.build_messages(character_material(), history, current)
    timed = ReplyInputProcessor.build_messages(character_material(), history, current, now=now)

    # 稳定前缀一字不变：时间只多出来一条，并且紧贴当前输入。
    assert timed[: len(plain) - 1] == plain[: len(plain) - 1]
    assert timed[-3].content == REPLY_ANCHOR
    assert timed[-2].role == "system" and "现在是" in timed[-2].content
    assert timed[-1] == ChatMessage("user", "新")
    assert sum("现在是" in message.content for message in timed) == 1


def test_anchor_comes_before_the_clock_so_the_prefix_stays_cached():
    first = ReplyInputProcessor.build_messages(
        character_material(), [HistoryMessage("user", "旧")], [HistoryMessage("user", "新")],
        now=datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
    )
    second = ReplyInputProcessor.build_messages(
        character_material(), [HistoryMessage("user", "旧")], [HistoryMessage("user", "新")],
        now=datetime(2026, 12, 4, 13, 0, tzinfo=timezone.utc),
    )

    # 锚点及之前的消息一字不变，只有时间和当前输入换。
    assert first[:-2] == second[:-2]
    assert first[-3].content == REPLY_ANCHOR
    assert first[-2].content != second[-2].content


def test_time_text_uses_local_date_weekday_and_period():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    local = now.astimezone()

    text = ReplyInputProcessor.render_current_time(now)

    assert text == (
        f"现在是{local.year}年{local.month}月{local.day}日 "
        f"星期{'一二三四五六日'[local.weekday()]} "
        f"{ReplyInputProcessor.time_of_day(local.hour)} "
        f"{local.hour:02d}:{local.minute:02d}。"
        "这是你此刻自然知道的时间，对方没问就不必提起。"
    )


def test_time_of_day_covers_the_whole_day():
    hours = (0, 6, 10, 12, 15, 18, 21, 23)

    assert [ReplyInputProcessor.time_of_day(hour) for hour in hours] == [
        "凌晨", "早上", "上午", "中午", "下午", "傍晚", "晚上", "深夜",
    ]


def test_time_without_timezone_is_rejected():
    with pytest.raises(ValueError, match="时区"):
        ReplyInputProcessor.render_current_time(datetime(2026, 12, 4, 12, 0))


def test_reads_content_and_visual():
    draft = parse(
        '{"response_zh": " 我在。 ", "visual": {"pose_name": "正面自然站姿", "expression_name": "平静"}}'
    )

    assert draft.content == "我在。"
    assert draft.pose_name == "正面自然站姿"
    assert draft.expression_name == "平静"


def test_unknown_visual_names_fall_back_to_defaults():
    draft = parse('{"response_zh": "在。", "visual": {"pose_name": "倒立", "expression_name": "大笑"}}')

    assert draft.pose_name == "正面自然站姿"
    assert draft.expression_name == "平静"


def test_missing_visual_falls_back_to_defaults():
    draft = parse('{"response_zh": "在。"}')

    assert draft.pose_name == "正面自然站姿"
    assert draft.expression_name == "平静"


def test_code_fence_is_stripped():
    wrapped = (
        "```json\n"
        '{"response_zh": "在。", "visual": {"pose_name": "正面自然站姿", "expression_name": "平静"}}\n'
        "```"
    )

    assert parse(wrapped).content == "在。"


@pytest.mark.parametrize("content", ["不是 JSON", "[]", '{"visual": {}}', '{"response_zh": "   "}'])
def test_bad_output_raises(content):
    with pytest.raises(ReplyOutputError):
        parse(content)


def test_duplicate_keys_are_rejected():
    with pytest.raises(ReplyOutputError, match="合法 JSON"):
        parse('{"response_zh": "一", "response_zh": "二"}')


def test_output_cut_by_max_tokens_is_truncation():
    with pytest.raises(ReplyTruncatedError):
        ReplyOutputParser.read_reply('{"response_zh": "我在。"}', character_material(), finish_reason="length")


def test_half_sentence_is_not_judged():
    # 台词有没有"说完"不在这里猜：猜错会把一条正常的回复丢掉，代价比漏掉一次截断大。
    assert parse('{"response_zh": "我今天想跟你说的是"}').content == "我今天想跟你说的是"


@pytest.mark.parametrize("content", ["你说得对", "我在", "我一直都在"])
def test_short_complete_reply_is_accepted(content):
    assert parse('{"response_zh": "%s"}' % content).content == content


def test_unexpected_finish_reason_is_an_output_error():
    with pytest.raises(ReplyOutputError):
        ReplyOutputParser.read_reply('{"response_zh": "我在。"}', character_material(), finish_reason="content_filter")
