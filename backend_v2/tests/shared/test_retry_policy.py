"""验证失败次数与等待时间的一一对应。"""

from datetime import timedelta

import pytest

from shared.jobs import RetryPolicy


def test_delay_starts_at_first_failure_and_never_wraps():
    policy = RetryPolicy((2, 5))
    assert policy.retry_delay(1) == timedelta(seconds=2)
    assert policy.retry_delay(2) == timedelta(seconds=5)
    for count in (-1, 0, 3, True, 1.5):
        assert not policy.should_retry(count)
        with pytest.raises(ValueError):
            policy.retry_delay(count)
    assert not RetryPolicy(()).should_retry(1)


@pytest.mark.parametrize("delays", [[1], (0,), (-1,), (True,), (1.5,)])
def test_invalid_intervals_are_rejected(delays):
    with pytest.raises(ValueError):
        RetryPolicy(delays)
