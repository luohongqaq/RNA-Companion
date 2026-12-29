"""压缩任务的转移表：每条真实路径都得有定义。"""

from features.context_compaction.domain.job import (
    COMPACTION_TRANSITIONS, SUMMARIZE, next_state,
)
from shared.jobs import JobEvent, Phase


def test_a_ready_job_is_claimed_and_a_running_job_finishes():
    assert next_state(Phase.READY, JobEvent.CLAIMED) == "running"
    assert next_state(Phase.RUNNING, JobEvent.DONE) == "done"


def test_failures_go_back_to_ready_or_stop_at_failed():
    assert next_state(Phase.RUNNING, JobEvent.FAILED) == "ready"
    assert next_state(Phase.RUNNING, JobEvent.PERMANENT) == "failed"


def test_expired_and_superseded_leave_the_running_state():
    assert next_state(Phase.RUNNING, JobEvent.EXPIRED) == "ready"
    assert next_state(Phase.READY, JobEvent.SUPERSEDED) == "obsolete"
    assert next_state(Phase.RUNNING, JobEvent.SUPERSEDED) == "obsolete"


def test_a_superseded_or_failed_job_can_be_reopened():
    assert next_state(Phase.OBSOLETE, JobEvent.REOPENED) == "ready"
    assert next_state(Phase.FAILED, JobEvent.REOPENED) == "ready"


def test_every_transition_belongs_to_the_single_stage():
    assert {key[0] for key in COMPACTION_TRANSITIONS} == {SUMMARIZE}
    assert {target[0] for target in COMPACTION_TRANSITIONS.values()} == {SUMMARIZE}