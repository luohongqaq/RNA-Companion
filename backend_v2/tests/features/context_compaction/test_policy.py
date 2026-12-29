"""窗口交接的判定：比例水位与摘要上限。"""

import pytest

from features.context_compaction.domain.policy import HandoffAction, HandoffPolicy


def test_below_the_prepare_line_does_nothing():
    policy = HandoffPolicy()

    assert policy.decide(6_553) is HandoffAction.NONE


def test_reaching_the_prepare_line_prepares():
    policy = HandoffPolicy()

    assert policy.decide(6_554) is HandoffAction.PREPARE


def test_reaching_the_hard_line_hands_off_even_if_prepare_is_due():
    policy = HandoffPolicy()

    assert policy.decide(7_783) is HandoffAction.HANDOFF


def test_hard_line_is_the_window_times_the_hard_ratio():
    assert HandoffPolicy().hard_line_tokens == 7_782


def test_summary_limit_follows_the_window_with_a_floor():
    assert HandoffPolicy(window_tokens=8192).summary_limit_tokens == 1638
    assert HandoffPolicy(window_tokens=3000).summary_limit_tokens == 1000


@pytest.mark.parametrize(
    "kwargs",
    [
        {"window_tokens": 0},
        {"prepare_ratio": 0.96},
        {"hard_ratio": 1.2},
        {"retain_turns": -1},
        {"summary_ratio": 0},
    ],
)
def test_bad_policies_are_rejected(kwargs):
    with pytest.raises(ValueError):
        HandoffPolicy(**kwargs)
