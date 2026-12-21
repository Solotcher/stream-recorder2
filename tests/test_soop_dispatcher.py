"""SOOP Redis 디스패치 계약 검증 (Task 6 — 앱 → 브라우저 워커 통합 계층).

핵심 계약 (Controller Ruling 1/5):
    - 발행 메시지는 T5 워커의 parse_request와 실제 파서로 상호검증한다 (a).
    - 큐 이름은 워커 모듈 상수를 임포트해 재사용한다 (문자열 중복 금지).
    - dispatch 실패 → False 반환 (호출부가 기존 streamlink 폴백 기회를 얻는다).
"""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from app.utils.soop_dispatcher import (
    await_soop_acceptance,
    await_soop_completion,
    declare_soop_request_pending,
    dispatch_soop_recording,
    get_soop_recording_status,
    get_soop_request_status,
    try_cancel_soop_request,
)
from app.utils.soop_request_state import try_accept_request, try_cancel_request
from scripts.soop_browser_worker import (
    REQUEST_QUEUE,
    RESULT_QUEUE,
    SOOP_STATE_KEY_PREFIX,
    SoopBrowserWorker,
    parse_request,
)

# ═══════════════════════════════════════════════════════════════════════════════
# 티켓 B1 — 녹화 ID 매칭: 이전 녹화의 늦은 결과/정지가 새 녹화를 건드리지 않는다
# ═══════════════════════════════════════════════════════════════════════════════


def _worker_result(bj_id: str, recording_id: str, status: str = "completed") -> str:
    """워커 결과 큐에 실제로 발행되는 JSON 형태의 결과를 만든다."""
    payload = {"status": status, "bj_id": bj_id, "recording_id": recording_id}
    if status == "completed":
        payload["parts"] = [f"soop_{bj_id}_part1.webm"]
    else:
        payload["reason"] = "timeout"
    return json.dumps(payload, ensure_ascii=False)


@pytest.mark.asyncio
async def test_old_result_cannot_complete_new_recording(monkeypatch):
    """같은 채널의 이전 요청 결과는 새 요청의 회수자가 소비하지 않는다.

    큐에 이전(A)·새(B) 결과가 순서대로 있을 때 B의 회수자는 A를 되돌리고
    다음 폴링에서 B만 가져간다 — 원자적 회전이므로 결과는
    소실되지 않고 순서가 보존된다.
    """
    client = _FakeRedisClient(
        lpop_values=[
            _worker_result("test_bj", "rec-A").encode("utf-8"),
            _worker_result("test_bj", "rec-B").encode("utf-8"),
        ]
    )
    with _patch_redis(client):
        first = await get_soop_recording_status("test_bj", recording_id="rec-B")
        # A는 큐 끝으로 되돌려져 소실되지 않는다
        assert b"rec-A" in client._lpop_values[-1]
        # 다음 폴링에서 B를 회수한다
        second = await get_soop_recording_status("test_bj", recording_id="rec-B")
    assert first is None
    assert second is not None
    assert second["recording_id"] == "rec-B"


@pytest.mark.asyncio
async def test_mismatched_result_is_returned_not_discarded(monkeypatch):
    """recording_id가 다른 결과는 버리지 않고 큐 끝으로 되돌린다(기존 bj_id 계약 유지)."""
    client = _FakeRedisClient(
        lpop_values=[_worker_result("test_bj", "rec-A", "error").encode("utf-8")]
    )
    with _patch_redis(client):
        result = await get_soop_recording_status("test_bj", recording_id="rec-B")
    assert result is None
    assert b"rec-A" in client._lpop_values[0]


@pytest.mark.asyncio
async def test_result_without_recording_id_is_returned_when_matching_required(monkeypatch):
    """recording_id 없는 구형 결과는 요청 ID 매칭 시 소비하지 않는다(앞서가기 방지)."""
    client = _FakeRedisClient(
        lpop_values=[
            json.dumps({"status": "completed", "bj_id": "test_bj", "parts": ["p.webm"]}).encode(
                "utf-8"
            )
        ]
    )
    with _patch_redis(client):
        result = await get_soop_recording_status("test_bj", recording_id="rec-B")
    assert result is None
    assert len(client._lpop_values) == 1


@pytest.mark.asyncio
async def test_dispatch_carries_recording_id_and_parses(monkeypatch):
    """발행 메시지에 recording_id가 실리고 워커 파서로 유효하다."""
    captured: dict = {}

    async def fake_publish(queue: str, payload: dict) -> bool:
        captured["message"] = payload
        return True

    monkeypatch.setattr("app.utils.soop_dispatcher._publish", fake_publish)
    ok = await dispatch_soop_recording("test_bj", "/app/output", 1800, recording_id="rec-123")
    assert ok is True
    payload = captured["message"]
    assert payload["recording_id"] == "rec-123"
    parsed = parse_request(json.dumps(payload, ensure_ascii=False))
    assert parsed is not None
    assert parsed["recording_id"] == "rec-123"
    assert parsed["keyed_result"] is True


@pytest.mark.asyncio
async def test_worker_error_result_keeps_recording_id(monkeypatch):
    """오류 결과에도 recording_id가 실려 회수자가 소유를 판별할 수 있다."""
    client = _FakeRedisClient(
        lpop_values=[_worker_result("test_bj", "rec-A", "error").encode("utf-8")]
    )
    with _patch_redis(client):
        result = await get_soop_recording_status("test_bj", recording_id="rec-A")
    assert result is not None
    assert result["status"] == "error"
    assert result["recording_id"] == "rec-A"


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
    """녹화별 결과와 구형 공용 큐를 함께 모의한다."""

    def __init__(self, lpop_values: list | None = None, lpop_error: Exception | None = None):
        self._lpop_values = list(lpop_values or [])
        self._lpop_error = lpop_error
        self.operations: list[tuple] = []
        self.keys = {}

    async def set(self, key, value, *, ex, nx):
        assert ex > 0 and nx
        self.keys.setdefault(key, value)

    async def getdel(self, key):
        return self.keys.pop(key, None)

    async def lmove(self, src, dst, start, end):
        assert src == dst == RESULT_QUEUE and (start, end) == ("LEFT", "RIGHT")
        raw = await self.lpop(src)
        if raw is not None:
            self._lpop_values.append(raw)
        return raw

    async def lrem(self, queue, count, value):
        assert count == 1 and queue == RESULT_QUEUE
        if value not in self._lpop_values:
            return 0
        self._lpop_values.remove(value)
        return 1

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


async def test_keyed_worker_results_isolated_one_shot(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    worker = SoopBrowserWorker(max_tabs=2)
    client = _FakeRedisClient()
    monkeypatch.setattr(worker, "start_recording", AsyncMock(return_value=["part.webm"]))
    for rid in ("old", "new"):
        await worker._handle_request(
            client,
            {
                "bj_id": "bj",
                "output_dir": str(tmp_path),
                "duration_seconds": 60,
                "recording_id": rid,
                "keyed_result": True,
            },
        )
    assert len(client.keys) == 2
    with _patch_redis(client):
        assert await get_soop_recording_status("other", "new") is None
        assert (await get_soop_recording_status("bj", "new"))["recording_id"] == "new"
        assert await get_soop_recording_status("bj", "new") is None
        assert (await get_soop_recording_status("bj", "old"))["recording_id"] == "old"
    assert not client.keys


async def test_legacy_claim_failure_leaves_message_in_queue(monkeypatch):
    from unittest.mock import AsyncMock

    raw = _worker_result("bj", "id").encode()
    client = _FakeRedisClient([raw])
    monkeypatch.setattr(client, "lrem", AsyncMock(side_effect=ConnectionError()))
    with _patch_redis(client):
        assert await get_soop_recording_status("bj", "id") is None
    assert client._lpop_values == [raw]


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
        assert client._lpop_values == [raw]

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

    result = await dispatch_soop_stop("bj_stop", recording_id="rec-A")

    assert result is True
    queue, payload = publish.call_args.args
    assert queue == REQUEST_QUEUE
    assert payload["recording_id"] == "rec-A"
    # 실제 워커 파서 호환성 — 직렬화 그대로 파싱해 stop 의견 플래그 인식
    parsed = parse_request(json.dumps(payload, ensure_ascii=False))
    assert parsed == {
        "action": "stop",
        "bj_id": "bj_stop",
        "recording_id": "rec-A",
    }
    assert payload["platform"] == "soop"
    assert payload["action"] == "stop"
    assert payload["id"] == "bj_stop"
    # 실제 워커 파서 상호검증 — 발행한 그대로 파싱돼야 stop 지시로 인식된다
    parsed = parse_request(json.dumps(payload))
    assert parsed == {
        "action": "stop",
        "bj_id": "bj_stop",
        "recording_id": "rec-A",
    }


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


# ═══════════════════════════════════════════════════════════════════════════════
# 티켓 B2 — 요청 상태(pending → accepted/cancelled) 전이와 수락 확인
# ═══════════════════════════════════════════════════════════════════════════════


class _FakeStateRedisClient:
    """요청 상태 키 저장소를 흉내 내는 가짜 redis 클라이언트.

    eval은 Lua를 해석하지 않고 app/utils/soop_request_state.py의 순수 전이
    함수에 위임한다 — 판정 로직의 단일 진실을 재구현하지 않기 위함이다.
    fail_eval=True면 eval이 연결 오류를 일으켜 '응답 유실'을 흉내 낸다.
    """

    def __init__(self) -> None:
        self.store: dict[str, dict] = {}
        self.fail_eval = False
        self.operations: list[tuple] = []

    async def get(self, key):
        self.operations.append(("get", key))
        state = self.store.get(key)
        return json.dumps(state).encode("utf-8") if state is not None else None

    async def set(self, key, value, ex=None):
        self.operations.append(("set", key))
        self.store[key] = json.loads(value)

    async def eval(self, script, numkeys, key, recording_id, target):
        self.operations.append(("eval", key, target))
        if self.fail_eval:
            raise ConnectionError("redis 응답 유실")
        state = self.store.get(key)
        if state is None:
            return "missing"
        transition = try_accept_request if target == "accepted" else try_cancel_request
        return target if transition(state, recording_id) else state["status"]

    async def aclose(self):
        self.operations.append(("aclose",))


def _state_key(recording_id: str) -> str:
    return f"{SOOP_STATE_KEY_PREFIX}{recording_id}"


@pytest.mark.asyncio
async def test_declare_creates_pending_state_with_recording_id(monkeypatch):
    """상태 선점은 recording_id가 담긴 pending 키를 TTL과 함께 만든다."""
    client = _FakeStateRedisClient()
    with _patch_redis(client):
        assert await declare_soop_request_pending("bj_decl", "rec-D") is True
    state = client.store[_state_key("rec-D")]
    assert state["status"] == "pending"
    assert state["recording_id"] == "rec-D"
    assert state["bj_id"] == "bj_decl"


@pytest.mark.asyncio
async def test_declare_failure_on_redis_down(monkeypatch):
    """Redis 장애 시 상태 선점은 False — 호출부는 발행 자체를 하지 않아야 한다."""
    client = _FakeStateRedisClient()

    async def failing_set(*args, **kwargs):
        raise ConnectionError("redis down")

    client.set = failing_set
    with _patch_redis(client):
        assert await declare_soop_request_pending("bj_decl", "rec-E") is False
    assert client.store.get(_state_key("rec-E")) is None  # 상태 키가 남지 않는다


@pytest.mark.asyncio
async def test_acceptance_returns_accepted_when_worker_accepts(monkeypatch):
    """워커가 제한 내에 인수하면 'accepted' — 위임 대기를 유지한다."""
    fake = _FakeStateRedisClient()
    with _patch_redis(fake):
        await declare_soop_request_pending("bj_live", "rec-B")
        worker = SoopBrowserWorker(max_tabs=4)
        assert await worker._try_accept_request(fake, "bj_live", "rec-B") == "accepted"
        outcome = await await_soop_acceptance(
            "bj_live", "rec-B", accept_limit_seconds=1, poll_seconds=0.01
        )
    assert outcome == "accepted"


@pytest.mark.asyncio
async def test_acceptance_limit_expires_and_cancels_verified(monkeypatch):
    """수락 제한 경과 — pending을 원자 취소해 'cancelled'를 반환한다(확정 취소 → 폴백)."""
    fake = _FakeStateRedisClient()
    with _patch_redis(fake):
        await declare_soop_request_pending("bj_absent", "rec-A")
        outcome = await await_soop_acceptance(
            "bj_absent", "rec-A", accept_limit_seconds=0.05, poll_seconds=0.01
        )
    assert outcome == "cancelled"
    assert fake.store[_state_key("rec-A")]["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recheck_status,expected",
    [
        ("accepted", "accepted"),
        ("cancelled", "cancelled"),
        (None, "uncertain"),
    ],
)
async def test_cancel_uncertainty_rechecks_state(monkeypatch, recheck_status, expected):
    """취소 원자 시도가 불확실하면 상태를 재확인한다 — accepted면 위임,
    cancelled면 폴백, 끝내 불명확하면 'uncertain'(두 번째 녹화 금지)."""
    fake = _FakeStateRedisClient()
    fake.fail_eval = True  # 취소 원자 시도 자체가 오류 — 소유권 확정 불가
    with _patch_redis(fake):
        await declare_soop_request_pending("bj_u", "rec-U")
        if recheck_status is None:
            del fake.store[_state_key("rec-U")]
        else:
            fake.store[_state_key("rec-U")]["status"] = recheck_status
        outcome = await await_soop_acceptance(
            "bj_u", "rec-U", accept_limit_seconds=0.05, poll_seconds=0.01
        )
    assert outcome == expected


@pytest.mark.asyncio
async def test_accept_and_cancel_race_has_one_winner(monkeypatch):
    """같은 녹화 ID의 인수·취소 경합에서 정확히 한 전이만 성공한다.

    가짜 eval은 soop_request_state 순수 함수에 위임되므로 이벤트 루프의
    직렬 실행이 Redis의 단일 스레드 원자성을 그대로 흉내 낸다. 실 격리
    Redis에서의 동시 확인은 스테이징 검증에서 더미 요청으로 수행한다.
    """
    fake = _FakeStateRedisClient()
    with _patch_redis(fake):
        await declare_soop_request_pending("bj_race", "rec-R")
        worker = SoopBrowserWorker(max_tabs=4)
        cancel_outcome, accept_outcome = await asyncio.gather(
            try_cancel_soop_request("bj_race", "rec-R"),
            worker._try_accept_request(fake, "bj_race", "rec-R"),
        )
        final_status = await get_soop_request_status("bj_race", "rec-R")
    assert final_status in {"accepted", "cancelled"}
    # 정확히 한쪽만 승자 — 승자의 반환값이 최종 상태와 일치하고 패자는 실패한다
    assert (cancel_outcome == "cancelled") != (accept_outcome == "accepted")
