"""SOOP Redis 디스패치 계약 검증 (Task 6 — 앱 → 브라우저 워커 통합 계층).

핵심 계약 (Controller Ruling 1/5):
    - 발행 메시지는 T5 워커의 parse_request와 실제 파서로 상호검증한다 (a).
    - 큐 이름은 워커 모듈 상수를 임포트해 재사용한다 (문자열 중복 금지).
    - dispatch 실패 → False 반환 (호출부가 기존 streamlink 폴백 기회를 얻는다).
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

from app.utils.soop_dispatcher import (
    await_soop_completion,
    dispatch_soop_recording,
    get_soop_recording_status,
)
from scripts.soop_browser_worker import REQUEST_QUEUE, RESULT_QUEUE, parse_request

# ═══════════════════════════════════════════════════════════════════════════════
# dispatch_soop_recording — 원본 Step 1 테스트 (그대로 사용)
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_returns_true_on_enqueue(monkeypatch):
    """Redis에 성공적으로 발행되면 True 반환."""
    monkeypatch.setattr("app.utils.soop_dispatcher._publish", AsyncMock(return_value=True))
    result = await dispatch_soop_recording("test_bj", "/app/output", 3600)
    assert result is True


@pytest.mark.asyncio
async def test_dispatch_returns_false_on_redis_down(monkeypatch):
    """Redis가 죽었으면 False 반환 (yt-dlp 폴백 기회 제공)."""
    monkeypatch.setattr(
        "app.utils.soop_dispatcher._publish", AsyncMock(side_effect=Exception("redis down"))
    )
    result = await dispatch_soop_recording("test_bj", "/app/output", 3600)
    assert result is False


# ═══════════════════════════════════════════════════════════════════════════════
# (a) 발행 메시지 ↔ T5 parse_request 실제 상호검증 (Ruling 5a)
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_message_parses_with_worker_parser(monkeypatch):
    """(a) 발행 dict → 직렬화 → 실제 워커 파서 → 필드 일치 (마커 비교 금지)."""
    published: list[tuple[str, dict]] = []

    async def fake_publish(queue: str, payload: dict) -> bool:
        published.append((queue, payload))
        return True

    monkeypatch.setattr("app.utils.soop_dispatcher._publish", fake_publish)
    assert await dispatch_soop_recording("test_bj", "/app/output/BJ", 1800) is True

    assert len(published) == 1
    queue, payload = published[0]
    # 요청 큐는 T5 워커 상수 그대로 (Ruling 1 — 문자열 중복 금지)
    assert queue == REQUEST_QUEUE
    # 메시지 스키마: {platform, id, output_dir, duration_seconds} (Ruling 1)
    assert payload["platform"] == "soop"
    assert payload["id"] == "test_bj"
    assert payload["output_dir"] == "/app/output/BJ"
    assert payload["duration_seconds"] == 1800
    # split_size_mb는 발행하지 않는다 — 워커 compose env이 진실 (Ruling 1)
    assert "split_size_mb" not in payload

    # 실제 워커 파서로 직렬화→파싱 전 경로 검증: 파싱 실패(None)면 계약 붕괴
    raw = json.dumps(payload, ensure_ascii=False)
    parsed = parse_request(raw)
    assert parsed is not None, "발행 메시지가 T5 parse_request에서 버려지면 안 된다"
    assert parsed["bj_id"] == "test_bj"
    assert parsed["output_dir"] == "/app/output/BJ"
    assert parsed["duration_seconds"] == 1800
    assert parsed["split_size_mb"] is None


@pytest.mark.asyncio
async def test_dispatch_message_bytes_form_parses_with_worker_parser(monkeypatch):
    """(a) Redis는 bytes로 수신한다 — bytes 직렬화 형태도 워커 파서 통과."""
    published: list[tuple[str, dict]] = []

    async def fake_publish(queue: str, payload: dict) -> bool:
        published.append((queue, payload))
        return True

    monkeypatch.setattr("app.utils.soop_dispatcher._publish", fake_publish)
    assert await dispatch_soop_recording("test_bj", "/app/output", 7200) is True

    raw = json.dumps(published[0][1], ensure_ascii=False).encode("utf-8")
    parsed = parse_request(raw)
    assert parsed is not None
    assert parsed["bj_id"] == "test_bj"
    assert parsed["duration_seconds"] == 7200


# ═══════════════════════════════════════════════════════════════════════════════
# get_soop_recording_status — 결과 회수 (가짜 redis 클라이언트)
# ═══════════════════════════════════════════════════════════════════════════════


class _FakeRedisClient:
    """테스트용 redis 클라이언트 — lpop/rpush/aclose 호출을 기록한다."""

    def __init__(self, lpop_values: list | None = None, lpop_error: Exception | None = None):
        self._lpop_values = list(lpop_values or [])
        self._lpop_error = lpop_error
        self.operations: list[tuple] = []

    async def lpop(self, queue: str):
        self.operations.append(("lpop", queue))
        if self._lpop_error is not None:
            raise self._lpop_error
        return self._lpop_values.pop(0) if self._lpop_values else None

    async def rpush(self, queue: str, value):
        self.operations.append(("rpush", queue, value))

    async def aclose(self):
        self.operations.append(("aclose",))


def _patch_redis(client: _FakeRedisClient):
    """dispatcher의 지연 임포트(redis.asyncio.from_url)를 가짜 클라이언트로 교체."""
    return patch("redis.asyncio.from_url", return_value=client)


class TestGetSoopRecordingStatus:
    @pytest.mark.asyncio
    async def test_returns_matching_result(self):
        """이 채널의 결과면 파싱해 반환한다."""
        raw = json.dumps(
            {
                "status": "completed",
                "bj_id": "test_bj",
                "parts": ["/app/output/BJ/soop_test_bj_x_part1.webm"],
            }
        ).encode("utf-8")
        client = _FakeRedisClient(lpop_values=[raw])

        with _patch_redis(client):
            result = await get_soop_recording_status("test_bj")

        assert result == {
            "status": "completed",
            "bj_id": "test_bj",
            "parts": ["/app/output/BJ/soop_test_bj_x_part1.webm"],
        }
        # 결과 큐는 T5 워커 상수 그대로
        assert client.operations[0] == ("lpop", RESULT_QUEUE)
        # 다른 채널 결과를 되돌리지 않았다
        assert not any(op[0] == "rpush" for op in client.operations)

    @pytest.mark.asyncio
    async def test_requeues_other_channel_result(self):
        """다른 채널의 결과면 큐 끝으로 되돌리고 None 반환 (메시지 소실 금지)."""
        raw = json.dumps({"status": "completed", "bj_id": "other_bj", "parts": []}).encode("utf-8")
        client = _FakeRedisClient(lpop_values=[raw])

        with _patch_redis(client):
            result = await get_soop_recording_status("test_bj")

        assert result is None
        # 꺼낸 원본 bytes를 그대로 되돌렸다
        requeues = [op for op in client.operations if op[0] == "rpush"]
        assert len(requeues) == 1
        assert requeues[0] == ("rpush", RESULT_QUEUE, raw)

    @pytest.mark.asyncio
    async def test_empty_queue_returns_none(self):
        """큐가 비었으면 None (호출부가 폴링한다)."""
        client = _FakeRedisClient()

        with _patch_redis(client):
            assert await get_soop_recording_status("test_bj") is None

    @pytest.mark.asyncio
    async def test_redis_down_returns_none(self):
        """Redis 장애 시 예외 전파 없이 None (폴링 루프가 다음 기회를 얻는다)."""
        client = _FakeRedisClient(lpop_error=ConnectionError("redis down"))

        with _patch_redis(client):
            assert await get_soop_recording_status("test_bj") is None

    @pytest.mark.asyncio
    async def test_malformed_result_returns_none(self):
        """불량 결과 메시지는 조용히 버린다 (워커 발행 계약 밖 페이로드)."""
        client = _FakeRedisClient(lpop_values=["{잘못된 json".encode()])

        with _patch_redis(client):
            assert await get_soop_recording_status("test_bj") is None
        # 불량 메시지는 되돌리지 않는다 — 다시 꺼내는 무한 반복 방지
        assert not any(op[0] == "rpush" for op in client.operations)


# ═══════════════════════════════════════════════════════════════════════════════
# await_soop_completion — 결과 폴링 루프
# ═══════════════════════════════════════════════════════════════════════════════


class TestAwaitSoopCompletion:
    @pytest.mark.asyncio
    async def test_returns_result_when_available(self, monkeypatch):
        """결과 큐 회수 성공 시 결과 dict를 그대로 반환한다."""
        completed = {
            "status": "completed",
            "bj_id": "test_bj",
            "parts": ["/app/output/BJ/soop_test_bj_x_part1.webm"],
        }
        monkeypatch.setattr(
            "app.utils.soop_dispatcher.get_soop_recording_status",
            AsyncMock(return_value=completed),
        )
        result = await await_soop_completion("test_bj", poll_seconds=0.01, max_wait_seconds=5)
        assert result == completed

    @pytest.mark.asyncio
    async def test_polls_until_result_arrives(self, monkeypatch):
        """결과가 늦게 도착하면 폴링을 반복한다 (None → None → completed)."""
        completed = {"status": "completed", "bj_id": "test_bj", "parts": []}
        status_mock = AsyncMock(side_effect=[None, None, completed])
        monkeypatch.setattr("app.utils.soop_dispatcher.get_soop_recording_status", status_mock)
        result = await await_soop_completion("test_bj", poll_seconds=0.001, max_wait_seconds=5)
        assert result == completed
        assert status_mock.await_count == 3

    @pytest.mark.asyncio
    async def test_returns_none_on_timeout(self, monkeypatch):
        """최대 대기 도달 시 None (타임아웃 — 세션 회수는 호출부 책임)."""
        monkeypatch.setattr(
            "app.utils.soop_dispatcher.get_soop_recording_status",
            AsyncMock(return_value=None),
        )
        result = await await_soop_completion("test_bj", poll_seconds=0.001, max_wait_seconds=0.005)
        assert result is None

    @pytest.mark.asyncio
    async def test_zero_max_wait_polls_once_then_none(self, monkeypatch):
        """max_wait=0이어도 1회는 폴링한다 — 즉시 타임아웃보다 회수 기회 우선."""
        status_mock = AsyncMock(return_value=None)
        monkeypatch.setattr("app.utils.soop_dispatcher.get_soop_recording_status", status_mock)
        result = await await_soop_completion("test_bj", poll_seconds=0.001, max_wait_seconds=0)
        assert result is None
        assert status_mock.await_count == 1


# ═══════════════════════════════════════════════════════════════════════════════
# dispatch_soop_stop — 정지 제어 메시지 발행 (P2 — 앱→워커 정지 프로토콜)
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_dispatch_soop_stop_publishes_control_message(monkeypatch):
    """정지 발행: {platform, action:"stop", id} → 요청 큐 — 실 워커 파서로 상호검증."""
    publish = AsyncMock(return_value=True)
    monkeypatch.setattr("app.utils.soop_dispatcher._publish", publish)
    from app.utils.soop_dispatcher import dispatch_soop_stop

    result = await dispatch_soop_stop("bj_stop")

    assert result is True
    queue, payload = publish.call_args.args
    assert queue == REQUEST_QUEUE
    assert payload["platform"] == "soop"
    assert payload["action"] == "stop"
    assert payload["id"] == "bj_stop"
    # 실제 워커 파서 상호검증 — 발행한 그대로 파싱돼야 stop 지시로 인식된다
    parsed = parse_request(json.dumps(payload))
    assert parsed == {"action": "stop", "bj_id": "bj_stop"}


@pytest.mark.asyncio
async def test_dispatch_soop_stop_false_on_redis_down(monkeypatch):
    """Redis 장애 시 False — 세션은 기존 타임아웃(duration+300s)이 회수한다."""
    monkeypatch.setattr(
        "app.utils.soop_dispatcher._publish",
        AsyncMock(side_effect=Exception("redis down")),
    )
    from app.utils.soop_dispatcher import dispatch_soop_stop

    result = await dispatch_soop_stop("bj_stop")
    assert result is False


# ── 쿠키 주입 (2026-11-17 — 19+ 성인 인증 방송 녹화 지원) ──────────────────


@pytest.mark.asyncio
async def test_dispatch_includes_playwright_cookies(monkeypatch):
    """디스패치 메시지에 Playwright 형식 쿠키가 포함되고 parse_request 계약을 통과한다."""
    import json as jsonlib

    from scripts.soop_browser_worker import parse_request

    captured = {}

    async def fake_publish(queue, payload):
        captured["message"] = payload
        return True

    monkeypatch.setattr("app.utils.soop_dispatcher._publish", fake_publish)
    monkeypatch.setattr(
        "app.utils.soop_dispatcher.get_platform_cookies",
        lambda platform: {"AuthTicket": "v1", "AdultCheckedPass": "v2"},
    )
    result = await dispatch_soop_recording("test_bj", "/app/output", 3600)
    assert result is True
    msg = captured["message"]
    names = [c["name"] for c in msg["cookies"]]
    # 빌더는 쿠키별로 양 도메인(.sooplive.co.kr/.sooplive.com)을 쌍으로 생성한다
    assert names == ["AuthTicket", "AuthTicket", "AdultCheckedPass", "AdultCheckedPass"]
    domains = {c["domain"] for c in msg["cookies"]}
    assert domains == {".sooplive.co.kr", ".sooplive.com"}
    parsed = parse_request(jsonlib.dumps(msg))
    assert parsed is not None
    assert parsed["cookies"] == msg["cookies"]


@pytest.mark.asyncio
async def test_dispatch_without_cookies_omits_field(monkeypatch):
    """쿠키 저장소가 비면 cookies 필드를 생략한다(기존 메시지 호환)."""
    captured = {}

    async def fake_publish(queue, payload):
        captured["message"] = payload
        return True

    monkeypatch.setattr("app.utils.soop_dispatcher._publish", fake_publish)
    monkeypatch.setattr("app.utils.soop_dispatcher.get_platform_cookies", lambda platform: {})
    result = await dispatch_soop_recording("test_bj", "/app/output", 3600)
    assert result is True
    assert "cookies" not in captured["message"]
