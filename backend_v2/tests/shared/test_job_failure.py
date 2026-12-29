"""验证任务异常分类、失败记录往返和历史格式兼容。"""

import json

import pytest

from shared.errors import (
    BusinessError, JobExecutionError, PermanentFailure, StoredPayloadError, TemporaryFailure,
)
from shared.jobs import FailureType, JobFailure


def test_temporary_failure_keeps_diagnostics_out_of_public_message():
    error = TemporaryFailure(
        "服务限流", error_type="RateLimitError", status_code=429,
        model="test-model", provider_code="limit",
    )
    error.__cause__ = RuntimeError("secret")
    assert str(error) == "服务限流"
    assert isinstance(error, BusinessError)
    failure = JobFailure.from_exception(error, kind="create_daily", stage="review", attempt=2)
    assert not failure.is_permanent
    assert failure.failure_type == FailureType.TEMPORARY
    raw = json.dumps(failure.to_json())
    assert "secret" not in raw
    data = json.loads(raw)
    assert data == {
        "schema_version": 1, "failure_type": "temporary", "error": "RateLimitError",
        "kind": "create_daily", "stage": "review", "attempt": 2, "detail": "服务限流",
        "occurred_at": failure.occurred_at.isoformat(), "model": "test-model",
        "status_code": 429, "provider_code": "limit",
    }
    assert JobFailure.from_json(data) == failure


def test_existing_permanent_subclass_keeps_error_code_and_name():
    error = StoredPayloadError("历史快照损坏")
    assert error.code == "stored_payload_error"
    assert isinstance(error, PermanentFailure)
    failure = JobFailure.from_exception(error)
    assert failure.error == "StoredPayloadError"
    assert JobFailure.from_json(failure.to_json()).is_permanent


def test_unclassified_error_cannot_silently_become_retryable():
    with pytest.raises(TypeError):
        JobFailure.from_exception(JobExecutionError("未分类"))


@pytest.mark.parametrize("record", [
    {"error": "boom"},
    {"error": "ReplyOutputError", "detail": "输出无效"},
    {"kind": "extract_events", "stage": "generate", "error": "RuntimeError", "detail": "超时"},
])
def test_legacy_records_preserve_known_fields_without_guessing(record):
    failure = JobFailure.from_json(record)
    assert failure.failure_type is None and failure.occurred_at is None
    assert failure.to_json() == record
    with pytest.raises(StoredPayloadError):
        _ = failure.is_permanent


@pytest.mark.parametrize("patch", [
    {"schema_version": True}, {"schema_version": 2}, {"failure_type": "other"},
    {"occurred_at": "2026-12-01"}, {"attempt": True}, {"status_code": 900},
    {"unknown": {}}, {"error": []}, {"detail": None},
])
def test_reject_unsupported_or_corrupt_record(patch):
    record = JobFailure.from_exception(TemporaryFailure("超时")).to_json()
    with pytest.raises(StoredPayloadError):
        JobFailure.from_json({**record, **patch})
