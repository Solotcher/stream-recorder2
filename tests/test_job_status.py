"""
작업 하트비트(start_job_heartbeat) 단위 테스트.

장시간 변환/리먹싱 구간에서 running 키(TTL 60초)가 만료되어 대시보드에서
작업이 사라지는 문제를 막는 하트비트의 동작을 검증합니다.
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    """조건이 충족될까지 짧은 간격으로 폴링한다 (타임아웃 시 False)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_integrity_sample_and_terminal_reset():
    import json

    from app.services import job_status

    client = MagicMock()
    with patch.object(job_status, "_get_sync_redis", return_value=client):
        sample = dict(track="video", progress_known=True, percent=33.5, sampled_at=42)
        job_status.report_job(
            "integrity", "test.mp4", "running", phase="checking_output", sample=sample
        )
        assert json.loads(client.set.call_args.args[1])["percent"] == 33.5
        job_status.report_job("integrity", "test.mp4", "completed", 100)
        terminal = json.loads(client.set.call_args.args[1])
        assert terminal["state"] == "completed" and "track" not in terminal


class TestJobHeartbeat:
    """start_job_heartbeat — 주기 재기록, 정지/멱등, 예외 흡수."""

    def test_heartbeat_rewrites_running_payload_periodically(self):
        from app.services import job_status

        with patch.object(job_status, "_touch_running") as mock_touch:
            stop = job_status.start_job_heartbeat("conversion", "C:/out/a.webm", interval=0.01)
            try:
                assert _wait_until(lambda: mock_touch.call_count >= 2)
            finally:
                stop()

            assert mock_touch.call_args.args == ("conversion", "C:/out/a.webm")

    def test_stop_stops_beats_and_is_idempotent(self):
        from app.services import job_status

        with patch.object(job_status, "report_job") as mock_report:
            stop = job_status.start_job_heartbeat("remux", "C:/out/b.ts", interval=0.01)
            stop()
            count_after_stop = mock_report.call_count
            time.sleep(0.05)
            assert mock_report.call_count == count_after_stop
            stop()  # 두 번 호출해도 예외 없어야 함 (멱등)

    def test_heartbeat_survives_report_errors(self):
        from app.services import job_status

        calls = {"n": 0}

        def flaky_touch(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")

        with patch.object(job_status, "_touch_running", side_effect=flaky_touch):
            stop = job_status.start_job_heartbeat("conversion", "C:/out/c.webm", interval=0.01)
            try:
                assert _wait_until(lambda: calls["n"] >= 3)  # 첫 예외 후에도 루프 생존
            finally:
                stop()


class TestTouchRunning:
    """_touch_running — 하트비트가 percent를 보존하고 키를 되살리지 않는지 검증."""

    def test_touch_running_preserves_existing_percent(self):
        import hashlib
        import json

        from app.services import job_status

        redis = MagicMock()
        path = "C:/out/a.webm"
        redis.get.return_value = json.dumps(
            {
                "kind": "conversion",
                "path": path,
                "state": "running",
                "percent": 42.0,
                "detail": "step2",
                "updated_at": 1.0,
            }
        )
        with patch.object(job_status, "_get_sync_redis", return_value=redis):
            job_status._touch_running("conversion", path)

        key, value = redis.set.call_args.args
        assert key == f"remux_job:{hashlib.md5(path.encode()).hexdigest()}"
        assert redis.set.call_args.kwargs["ex"] == 60
        payload = json.loads(value)
        assert payload["percent"] == 42.0  # 하트비트가 0.0으로 덮어쓰지 않는다
        assert payload["detail"] == "step2"
        assert payload["state"] == "running"

    def test_touch_running_skips_missing_key(self):
        from app.services import job_status

        redis = MagicMock()
        redis.get.return_value = None
        with patch.object(job_status, "_get_sync_redis", return_value=redis):
            job_status._touch_running("conversion", "C:/out/gone.webm")

        redis.set.assert_not_called()  # 소멸/터미널 키를 running으로 되살리지 않는다

    def test_touch_running_skips_terminal_state(self):
        import json

        from app.services import job_status

        redis = MagicMock()
        redis.get.return_value = json.dumps(
            {"kind": "remux", "path": "C:/out/b.ts", "state": "failed", "percent": 0.0}
        )
        with patch.object(job_status, "_get_sync_redis", return_value=redis):
            job_status._touch_running("remux", "C:/out/b.ts")

        redis.set.assert_not_called()


class TestHeartbeatWiring:
    @pytest.fixture(autouse=True)
    def verified(self, monkeypatch):
        monkeypatch.setattr("scripts.media_integrity.has_space", lambda *args: True)
        monkeypatch.setattr("scripts.media_integrity.verify", lambda *args: {"state": "ok"})

    """하트비트가 실행 윈도우에 감겨 있고 터미널 기록 전에 정지되는지 검증."""

    def test_converter_stops_heartbeat_before_terminal_report(self):
        from app.services import webm_converter

        events = []
        stop_mock = MagicMock(side_effect=lambda: events.append("stop"))

        def report(kind, path, state, percent=0.0, detail=""):
            events.append(state)

        with (
            patch.object(
                webm_converter, "start_job_heartbeat", return_value=stop_mock
            ) as mock_start,
            patch.object(webm_converter, "report_job", side_effect=report),
            patch.object(
                webm_converter,
                "_run_ffmpeg_async",
                new=AsyncMock(side_effect=RuntimeError("clash")),
            ),
        ):
            assert webm_converter.convert_webm_to_mp4("C:/out/a.webm") is None

        mock_start.assert_called_once_with("conversion", "C:/out/a.webm")
        assert events == ["running", "stop", "failed"]

    def test_remuxing_stops_heartbeat_before_terminal_report(self, tmp_path):
        from app.services import merger

        events = []
        stop_mock = MagicMock(side_effect=lambda: events.append("stop"))

        def report(kind, path, state, percent=0.0, detail=""):
            events.append(state)

        ts_file = tmp_path / "a.ts"
        ts_file.write_bytes(b"x")

        with (
            patch.object(merger, "start_job_heartbeat", return_value=stop_mock) as mock_start,
            patch.object(merger, "report_job", side_effect=report),
            patch.object(merger, "_run_ffmpeg_async", new=AsyncMock(return_value=(0, ""))),
            patch.object(merger, "_verify_output_or_revert", new=AsyncMock(return_value=1024)),
            patch.object(merger, "send_telegram_message", new=AsyncMock()),
            patch.object(merger, "spawn_background_task", side_effect=lambda coro: coro.close()),
        ):
            asyncio.run(merger.process_remuxing(str(ts_file), "chan"))

        mock_start.assert_called_once_with("remux", str(ts_file))
        # 마지막 'stop'은 finally 안전망의 멱등 호출 — 터미널 기록 앞의 stop만 순서 보장 대상
        assert events[:3] == ["running", "stop", "completed"]

    def test_remuxing_failure_branch_stops_heartbeat_before_failed_report(self, tmp_path):
        from app.services import merger

        events = []
        stop_mock = MagicMock(side_effect=lambda: events.append("stop"))

        def report(kind, path, state, percent=0.0, detail=""):
            events.append(state)

        ts_file = tmp_path / "b.ts"
        ts_file.write_bytes(b"x")

        with (
            patch.object(merger, "start_job_heartbeat", return_value=stop_mock),
            patch.object(merger, "report_job", side_effect=report),
            patch.object(merger, "_run_ffmpeg_async", new=AsyncMock(return_value=(1, "err"))),
            patch.object(merger, "_handle_ffmpeg_error", new=AsyncMock()),
        ):
            asyncio.run(merger.process_remuxing(str(ts_file), "chan"))

        # 마지막 'stop'은 finally 안전망의 멱등 호출 — 터미널 기록 앞의 stop만 순서 보장 대상
        assert events[:3] == ["running", "stop", "failed"]
