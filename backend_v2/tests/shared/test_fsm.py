"""阶段转移表：查表与未定义事件。"""

import pytest

from shared.jobs import JobEvent, Phase, TransitionTable


TABLE = TransitionTable({
    ("stage", Phase.READY, JobEvent.CLAIMED): ("stage", Phase.RUNNING),
})


def test_next_returns_the_next_stage_and_phase():
    assert TABLE.next("stage", Phase.READY, JobEvent.CLAIMED) == (
        "stage", Phase.RUNNING,
    )


def test_a_phase_value_is_accepted_as_a_plain_string():
    assert TABLE.next("stage", "ready", "claimed") == ("stage", Phase.RUNNING)


def test_an_undefined_transition_raises():
    with pytest.raises(KeyError, match="未定义的任务转移"):
        TABLE.next("stage", Phase.RUNNING, JobEvent.DONE)
