"""验证应用入口的 HTTP 成功响应和异常契约。"""

import logging

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app, asgi_app
from shared.errors import IdempotencyConflictError


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))

    @app.get("/_test/message/{message_id}", status_code=202)
    async def message(message_id: int):
        return {"message_id": message_id, "save_state": "committed"}

    @app.get("/_test/conflict")
    async def conflict():
        raise IdempotencyConflictError("同一请求 ID 的内容不一致。")

    @app.get("/_test/auth")
    async def auth():
        raise HTTPException(
            status_code=401,
            detail={"reason": "credentials_required"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.get("/_test/not-modified")
    async def not_modified():
        raise HTTPException(status_code=304, headers={"ETag": '"v2"'})

    @app.get("/_test/internal-error")
    async def internal_error():
        raise ValueError("inspect internal details")

    return TestClient(asgi_app, raise_server_exceptions=False)


def test_success_payload_stays_at_top_level(client):
    response = client.get("/_test/message/1")

    assert response.status_code == 202
    assert response.json() == {"message_id": 1, "save_state": "committed"}


def test_business_error_uses_real_status_code(client):
    response = client.get("/_test/conflict")

    assert response.status_code == 409
    assert response.json() == {
        "code": "idempotency_conflict",
        "detail": "同一请求 ID 的内容不一致。",
    }


def test_validation_reports_field_without_echoing_input(client):
    response = client.get("/_test/message/private-input")

    assert response.status_code == 422
    assert response.json() == {
        "code": "request_validation_error",
        "detail": "请求参数校验失败。",
        "errors": [{"loc": ["path", "message_id"], "type": "int_parsing"}],
    }


def test_framework_404_uses_error_response(client):
    response = client.get("/_test/missing")

    assert response.status_code == 404
    assert response.json() == {"code": "http_error", "detail": "Not Found"}


def test_http_exception_preserves_detail_and_header(client):
    response = client.get("/_test/auth")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {
        "code": "http_error",
        "detail": {"reason": "credentials_required"},
    }


def test_status_with_no_body_preserves_header(client):
    response = client.get("/_test/not-modified")

    assert response.status_code == 304
    assert response.content == b""
    assert response.headers["etag"] == '"v2"'


def test_internal_value_error_returns_public_500_with_cors(client):
    response = client.get(
        "/_test/internal-error",
        headers={"Origin": "http://localhost:5173"},
    )

    assert response.status_code == 500
    assert response.json() == {"code": "internal_error", "detail": "服务器内部异常。"}
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-credentials" not in response.headers


def test_internal_error_does_not_grant_cors_to_unknown_origin(client):
    response = client.get("/_test/internal-error", headers={"Origin": "https://untrusted.invalid"})

    assert response.status_code == 500
    assert "access-control-allow-origin" not in response.headers
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize(
    ("path", "status_code", "route"),
    [
        ("/_test/message/103491", 202, "/_test/message/{message_id}"),
        ("/_test/private-unmatched", 404, "-"),
        ("/_test/internal-error", 500, "/_test/internal-error"),
    ],
)
def test_request_log_correlates_response_without_logging_raw_url(
    client, caplog, path, status_code, route
):
    with caplog.at_level(logging.INFO, logger="rna_companion.http"):
        response = client.get(
            path,
            params={"query": "private-query"},
            headers={"Origin": "http://localhost:5173", "X-Request-ID": "client-id"},
        )

    assert response.status_code == status_code
    request_id = response.headers["x-request-id"]
    assert request_id != "client-id"
    assert "x-request-id" in response.headers["access-control-expose-headers"].lower()

    records = [record for record in caplog.records if record.name == "rna_companion.http"]
    assert len(records) == 1
    record = records[0]
    assert (record.method, record.route, record.status_code, record.http_request_id) == (
        "GET", route, status_code, request_id
    )
    assert record.duration_ms >= 0
    assert f"http_request_id={request_id}" in record.getMessage()
    assert "private-query" not in record.getMessage()


def test_internal_error_is_logged_with_its_cause(client, caplog):
    with caplog.at_level(logging.ERROR, logger="rna_companion.error"):
        response = client.get("/_test/internal-error")

    assert response.status_code == 500
    request_id = response.headers["x-request-id"]
    record = next(record for record in caplog.records if record.name == "rna_companion.error")
    # 日志库里那行要能说明"是什么异常、属于哪次请求"，否则和 404 分不出来。
    assert record.error_type == "ValueError"
    assert record.http_request_id == request_id
    assert "inspect internal details" in record.getMessage()


@pytest.mark.usefixtures("client")
def test_request_logging_allows_unexpected_exception_to_propagate():
    with pytest.raises(ValueError, match="inspect internal details"):
        TestClient(asgi_app).get("/_test/internal-error")
