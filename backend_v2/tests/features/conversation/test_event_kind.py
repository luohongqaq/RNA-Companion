"""事件类型是同一个清单的两份表达：代码里的枚举与库里的 CHECK。"""

import pytest

from contracts.conversation import ConversationEventKind


def test_known_kinds_round_trip():
    # 枚举值就是落库、也就是 SSE 的 event 名。
    assert ConversationEventKind("reply_completed") is ConversationEventKind.REPLY_COMPLETED
    assert ConversationEventKind.REPLY_FAILED.value == "reply_failed"
    assert ConversationEventKind.REPLY_CANCELLED.value == "reply_cancelled"


def test_unknown_kind_is_rejected_at_construction():
    # 写错类型要在构造时报错，而不是等前端收到不认识的事件名。
    with pytest.raises(ValueError):
        ConversationEventKind("reply_something")
