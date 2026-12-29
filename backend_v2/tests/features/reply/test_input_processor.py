"""组装输入：历史不裁剪，token 上限默认不设。"""

from datetime import datetime, timezone

import pytest

from contracts.conversation import ContextMessage, ConversationContext
from contracts.reply import ReplyRequest
from features.reply import ReplyInputProcessor
from features.reply.domain.reply_input import (
    CharacterMaterial,
    HistoryMessage,
    ReplyContext,
    ReplyContextTooLarge,
)


async def test_context_loader_resolves_predecessor_and_preserves_messages():
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)

    async def context(cid, tid):
        assert (cid, tid) == ("c", "t")
        return ConversationContext(
            history=(ContextMessage("character", "上一轮", now),),
            current_input=(ContextMessage("user", "继续"),),
            predecessor_window_id="previous",
        )

    async def summary(window_id):
        assert window_id == "previous"
        return "前驱摘要"

    result = await ReplyInputProcessor.build_context_loader(context, summary)("c", "t")
    assert result.history == (HistoryMessage("character", "上一轮", now),)
    assert result.current_input == (HistoryMessage("user", "继续"),)
    assert result.inherited_summary == "前驱摘要"
    assert (await ReplyInputProcessor.build_context_loader(context, None)("c", "t")).inherited_summary is None


class FakeCounter:
    """每个字符算一个 token，版本固定。"""

    @property
    def version(self) -> str:
        return "fake-v1"

    def count(self, text: str) -> int:
        return len(text)

    def count_messages(self, messages) -> int:
        """角色、正文和每条消息的协议开销各算一点。"""

        return sum(len(role) + len(content) + 3 for role, content in messages)


def material() -> CharacterMaterial:
    """固定的角色材料：卡和提示词各 10 个字。"""

    return CharacterMaterial(
        character_name="测试角色",
        user_appellation="你",
        card="x" * 10,
        system_prompt="y" * 10,
        poses=("正面自然站姿",),
        expressions=("平静",),
        default_pose="正面自然站姿",
        default_expression="平静",
    )


FIXED_NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def build(history, current, limit_tokens=None):
    """按给定上下文组装一次输入，时间固定。"""

    async def load_material(_conversation_id):
        return material()

    async def load_context(_conversation_id, _turn_id):
        return ReplyContext(history=tuple(history), current_input=tuple(current))

    input_processor = ReplyInputProcessor(
        load_material=load_material,
        load_context=load_context,
        counter=FakeCounter(),
        limit_tokens=limit_tokens,
        now=lambda: FIXED_NOW,
    )
    return input_processor.build(ReplyRequest(conversation_id="c1", turn_id="t1", input_version=1))


async def test_history_is_kept_whole():
    history = [HistoryMessage("user", "一"), HistoryMessage("character", "二")]

    result = await build(history, [HistoryMessage("user", "三")])

    # 这一层不裁历史：长度由窗口交接控制。
    assert [message.content for message in result.history] == ["一", "二"]
    assert [message.content for message in result.current_input] == ["三"]
    # system（提示词 + 角色卡）→ 历史 → 锚点 → 当前时间 → 当前输入。
    assert [message.role for message in result.messages] == [
        "system", "user", "assistant", "system", "system", "user",
    ]
    assert result.messages[-1].content == "三"
    assert result.messages[-2].content.startswith("现在是")
    assert "【本轮生成锚点】" in result.messages[-3].content
    # token 数就是这串消息按计数器算出来的值。
    assert result.estimated_tokens == FakeCounter().count_messages(
        [(message.role, message.content) for message in result.messages]
    )
    assert result.token_counter_version == "fake-v1"


async def test_no_limit_means_no_check():
    history = [HistoryMessage("user", "长" * 100000)]

    result = await build(history, [HistoryMessage("user", "现在")])

    assert len(result.history) == 1
    assert result.estimated_tokens > 100000


async def test_limit_rejects_input_instead_of_trimming_it():
    history = [HistoryMessage("user", "长" * 100)]

    with pytest.raises(ReplyContextTooLarge, match="超过"):
        await build(history, [HistoryMessage("user", "现在")], limit_tokens=50)


async def test_limit_allows_input_within_the_limit():
    history, current = [HistoryMessage("user", "一")], [HistoryMessage("user", "二")]
    baseline = await build(history, current)

    # 正好等于上限时放行；少一个 token 就拦下。
    result = await build(history, current, limit_tokens=baseline.estimated_tokens)

    assert result.estimated_tokens == baseline.estimated_tokens
    with pytest.raises(ReplyContextTooLarge):
        await build(history, current, limit_tokens=baseline.estimated_tokens - 1)



