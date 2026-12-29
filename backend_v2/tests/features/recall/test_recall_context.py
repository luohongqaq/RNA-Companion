"""验证 10.5b 召回公共执行上下文模型与 RecallContextInputProcessor。"""

from datetime import datetime, timedelta, timezone

import pytest

from contracts.character import CharacterProfile
from contracts.conversation import ContextMessage, ConversationContext
from features.recall.domain.context import RecallChatMessage, RecallExecutionContext
from features.recall.domain.progress import RecallRunStatus, RecallStage, TurnRecallProgress
from features.recall.input_processors import RecallContextFormatter, RecallContextInputProcessor


@pytest.mark.asyncio
async def test_prepare_context_projects_character_conversation_and_predecessor():
    base_time = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
    progress = TurnRecallProgress(
        recall_id="recall_1",
        character_id="char_1",
        conversation_id="conv_1",
        turn_id="turn_2",
        input_version=1,
        job_id="job_1",
        retry_count=0,
        execution_epoch=2,
        run_status=RecallRunStatus.RUNNING,
        stage=RecallStage.INITIALIZING,
        snapshot_version=5,
        search_deadline_at=base_time + timedelta(seconds=15),
    )

    async def get_turn_context(conversation_id: str, turn_id: str) -> ConversationContext:
        assert conversation_id == "conv_1"
        assert turn_id == "turn_2"
        return ConversationContext(
            history=(
                ContextMessage(role="user", content="之前聊过论文修改", created_at=base_time - timedelta(minutes=5)),
                ContextMessage(role="character", content="记得，你当时准备下周改", created_at=base_time - timedelta(minutes=4)),
            ),
            current_input=(
                ContextMessage(role="user", content="那篇论文后来怎么样了？", created_at=base_time),
                ContextMessage(role="user", content="国奖也一起说说", created_at=base_time),
            ),
            predecessor_window_id="win_prev",
        )

    async def read_profile(character_id: str) -> CharacterProfile:
        assert character_id == "char_1"
        return CharacterProfile("小雨", "阿风", "温柔但直接的伙伴", "自然对话")

    async def read_predecessor_summary(window_id: str) -> str | None:
        assert window_id == "win_prev"
        return "上一窗口聊到了论文初稿和奖学金申报。"

    processor = RecallContextInputProcessor(
        get_turn_context=get_turn_context,
        read_profile=read_profile,
        read_predecessor_summary=read_predecessor_summary,
    )

    context = await processor.prepare_context(progress, snapshot_version=5)

    assert context.recall_id == "recall_1"
    assert context.execution_epoch == 2
    assert context.character_id == "char_1"
    assert context.snapshot_version == 5
    assert context.user_appellation == "阿风"
    assert context.character_background["name"] == "小雨"
    assert context.character_background["user_appellation"] == "阿风"
    assert context.predecessor_summary == "上一窗口聊到了论文初稿和奖学金申报。"
    assert len(context.history) == 2
    assert isinstance(context.history[0], RecallChatMessage)
    assert context.format_current_input() == "那篇论文后来怎么样了？\n国奖也一起说说"
    assert context.render_user_name("陪{{ user_name }}聊聊天") == "陪阿风聊聊天"
    assert context.remaining_search_seconds(base_time + timedelta(seconds=6)) == 9.0
    assert context.remaining_search_seconds(base_time + timedelta(seconds=20)) == 0.0

    chat_entries = context.format_chat_context()
    assert chat_entries[0] == {"role": "summary", "content": "上一窗口聊到了论文初稿和奖学金申报。"}
    assert chat_entries[1]["role"] == "user"
    assert chat_entries[1]["content"] == "之前聊过论文修改"
    assert "time" in chat_entries[1]
    assert RecallContextFormatter.format_chat_context(
        context.history, predecessor_summary=context.predecessor_summary,
    ) == chat_entries


def test_execution_context_normalizes_blank_appellation():
    deadline = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
    context = RecallExecutionContext(
        recall_id="recall_2",
        execution_epoch=1,
        character_id="char_1",
        conversation_id="conv_1",
        turn_id="turn_1",
        input_version=1,
        snapshot_version=0,
        search_deadline_at=deadline,
        character_background={"name": "测试角色"},
        user_appellation="   ",
    )
    assert context.user_appellation == "对方"
    assert context.render_user_name("{{ user_name }}你好") == "对方你好"
