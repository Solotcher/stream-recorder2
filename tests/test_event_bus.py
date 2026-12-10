"""
ConnectionManager / event_bus tests.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

pytestmark = pytest.mark.asyncio


class FakeWebSocket:
    """Mock WebSocket that tracks calls."""

    def __init__(self):
        self.accepted = False
        self.sent = []
        self.closed = False

    async def accept(self):
        self.accepted = True

    async def send_text(self, text: str):
        self.sent.append(text)

    async def close(self, code: int = 1000):
        self.closed = True


async def test_connect_accepts_and_tracks():
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    ws = FakeWebSocket()
    await mgr.connect(ws)
    assert ws.accepted
    assert ws in mgr._connections
    assert id(ws) in mgr._last_activity


async def test_disconnect_removes():
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    ws = FakeWebSocket()
    await mgr.connect(ws)
    mgr.disconnect(ws)
    assert ws not in mgr._connections
    assert id(ws) not in mgr._last_activity


async def test_broadcast_sends_to_all():
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    ws1 = FakeWebSocket()
    ws2 = FakeWebSocket()
    await mgr.connect(ws1)
    await mgr.connect(ws2)
    await mgr.broadcast("test_event", {"key": "val"})

    assert len(ws1.sent) == 1
    assert '"test_event"' in ws1.sent[0]
    assert '"key": "val"' in ws1.sent[0] or '"key":"val"' in ws1.sent[0]
    assert len(ws2.sent) == 1


async def test_broadcast_no_connections():
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    # should not raise
    await mgr.broadcast("evt", {})


async def test_disconnect_stale():
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    ws = FakeWebSocket()
    await mgr.connect(ws)
    # set last_activity far in the past
    mgr._last_activity[id(ws)] = 0
    await mgr.disconnect_stale(timeout=1)
    assert ws not in mgr._connections


async def test_heartbeat_start_stop():
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    assert mgr._heartbeat_task is None
    await mgr.start_heartbeat(interval=9999)  # long interval so it doesn't fire
    assert mgr._heartbeat_task is not None
    await mgr.stop_heartbeat()
    assert mgr._heartbeat_task is None


async def test_broadcast_event_helper():
    from app.utils.event_bus import broadcast_event, ws_manager

    ws = FakeWebSocket()
    await ws_manager.connect(ws)
    await broadcast_event("helper_test", {"ok": True})
    assert len(ws.sent) == 1


async def test_disconnect_stale_no_stale():
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    ws = FakeWebSocket()
    await mgr.connect(ws)
    await mgr.disconnect_stale(timeout=9999)
    assert ws in mgr._connections


async def test_broadcast_removes_stale():
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()

    class BrokenWS(FakeWebSocket):
        async def send_text(self, text: str):
            raise RuntimeError("broken")

    ws_ok = FakeWebSocket()
    ws_broken = BrokenWS()
    await mgr.connect(ws_ok)
    await mgr.connect(ws_broken)
    await mgr.broadcast("evt", {})
    # broken ws should be removed
    assert ws_broken not in mgr._connections
    assert ws_ok in mgr._connections


# ------------------------------------------------------------------
# 추가 엣지 케이스 (+6)
# ------------------------------------------------------------------


async def test_mark_activity_updates_timestamp():
    """mark_activity가 마지막 활동 시각을 갱신."""
    import time

    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    ws = FakeWebSocket()
    await mgr.connect(ws)
    original_ts = mgr._last_activity[id(ws)]
    time.sleep(0.01)
    mgr.mark_activity(ws)
    updated_ts = mgr._last_activity[id(ws)]
    assert updated_ts > original_ts


async def test_broadcast_with_none_data_defaults_to_empty():
    """broadcast(data=None)가 data={}로 직렬화되어 전송."""
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    ws = FakeWebSocket()
    await mgr.connect(ws)
    await mgr.broadcast("test_none", data=None)
    import json

    payload = json.loads(ws.sent[0])
    assert payload["event"] == "test_none"
    assert payload["data"] == {}


async def test_broadcast_raw_sends_verbatim():
    """_broadcast_raw가 직렬화 없이 원본 문자열을 전송."""
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    ws = FakeWebSocket()
    await mgr.connect(ws)
    raw_msg = '{"custom": "raw_message"}'
    await mgr._broadcast_raw(raw_msg)
    assert ws.sent[0] == raw_msg


async def test_stop_heartbeat_when_not_running():
    """stop_heartbeat가 실행 중이 아닐 때도 안전하게 동작."""
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    assert mgr._heartbeat_task is None
    await mgr.stop_heartbeat()  # should not raise
    assert mgr._heartbeat_task is None


async def test_disconnect_idempotent():
    """동일 WebSocket을 두 번 disconnect해도 에러 없음."""
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()
    ws = FakeWebSocket()
    await mgr.connect(ws)
    mgr.disconnect(ws)
    mgr.disconnect(ws)  # 두 번째 호출은 no-op
    assert ws not in mgr._connections
    assert id(ws) not in mgr._last_activity


async def test_broadcast_raw_removes_stale():
    """_broadcast_raw가 끊어진 연결을 정리."""
    from app.utils.event_bus import ConnectionManager

    mgr = ConnectionManager()

    class BrokenWS(FakeWebSocket):
        async def send_text(self, text: str):
            raise ConnectionError("broken pipe")

    ws_ok = FakeWebSocket()
    ws_broken = BrokenWS()
    await mgr.connect(ws_ok)
    await mgr.connect(ws_broken)
    await mgr._broadcast_raw("test")
    assert ws_broken not in mgr._connections
    assert ws_ok in mgr._connections
