"""실서비스 기동 없이 티켓 발급·소비 및 연결 경계를 확인한다."""

import logging

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from app import main

ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main.settings, "API_KEY", "test-only")
    monkeypatch.setattr(main.settings, "ALLOWED_ORIGINS", "")
    return TestClient(main.create_app())


def issue(client):
    response = client.post("/api/ws-ticket", headers={"X-API-Key": "test-only"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()["ticket"]


def test_requires_key_and_consumes_ticket_once(client):
    assert client.post("/api/ws-ticket").status_code == 401
    ticket = issue(client)
    with client.websocket_connect("/ws", headers=ORIGIN) as ws:
        ws.send_text(ticket)
        assert ws.receive_json()["event"] == "ready"
    with client.websocket_connect("/ws", headers=ORIGIN) as ws:
        ws.send_text(ticket)
        with pytest.raises(WebSocketDisconnect) as rejected:
            ws.receive_json()
        assert rejected.value.code == 4401
    with client.websocket_connect("/ws", headers=ORIGIN) as ws:
        ws.send_text(issue(client))
        assert ws.receive_json()["event"] == "ready"


def test_ticket_expires_and_bad_origin_is_rejected(client, monkeypatch):
    monkeypatch.setattr(main, "monotonic", lambda: 10, raising=False)
    ticket = issue(client)
    monkeypatch.setattr(main, "monotonic", lambda: 41)
    with client.websocket_connect("/ws", headers=ORIGIN) as ws:
        ws.send_text(ticket)
        with pytest.raises(WebSocketDisconnect) as rejected:
            ws.receive_json()
        assert rejected.value.code == 4401
    for headers in ({}, {"Origin": "https://other.invalid"}):
        with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws", headers=headers):
            pytest.fail("인증 전 출처 검증 필요")


def test_proxy_public_origin_requires_explicit_allowlist(client, monkeypatch):
    headers = {"Origin": "https://recorder.example", "X-Forwarded-Proto": "https"}
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws", headers=headers):
        pytest.fail("공개 출처가 등록되지 않음")
    monkeypatch.setattr(main.settings, "ALLOWED_ORIGINS", "https://recorder.example")
    ticket = issue(client)
    with client.websocket_connect("/ws", headers=headers) as ws:
        ws.send_text(ticket)
        assert ws.receive_json()["event"] == "ready"


def test_access_formatter_keeps_request_without_secret():
    from uvicorn.logging import AccessFormatter

    args = ("localhost", "GET", "/ws?ticket=secret", "1.1", 200)
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 1, '%s - "%s %s HTTP/%s" %d', args, None
    )
    logging.getLogger("uvicorn.access").filter(record)
    line = AccessFormatter("%(request_line)s %(status_code)s", use_colors=False).format(record)
    assert "GET /ws" in line and "200" in line and "secret" not in line


def test_websocket_query_secrets_redacted():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 1, "%s", ("/ws?api_key=demo&ticket=secret",), None
    )
    logging.getLogger("uvicorn.access").filter(record)
    assert "demo" not in record.getMessage() and "secret" not in record.getMessage()
