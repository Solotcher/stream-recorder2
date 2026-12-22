"""
디스크 게이트 — trigger_recording 공통 진입의 5GB 미만 차단 테스트 (티켓 ①).

프로젝트 실데이터·네트워크 접근 없음: shutil.disk_usage와 스케줄러 협력자만 모킹한다.
"""

import logging
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.scheduler import trigger_recording
from app.services.session_manager import SessionManager
from app.services.storage_manager import StorageManager, _low_disk_warn_gate

LOW_FREE_GB = 3.0


def _disk_usage(free_gb: float, total_gb: float = 100.0):
    usage = MagicMock()
    usage.free = int(free_gb * 1024**3)
    usage.total = int(total_gb * 1024**3)
    usage.used = int((total_gb - free_gb) * 1024**3)
    return usage


def _gate_patch(free_gb: float):
    return patch(
        "app.services.storage_manager.shutil.disk_usage",
        return_value=_disk_usage(free_gb),
    )


class FakeRecorder:
    """trigger_recording 계약에 맞는 최소 레코더 이중."""

    def __init__(self):
        self.is_recording = False
        self.mark_count = 0

    def try_mark_recording(self) -> bool:
        if self.is_recording:
            return False
        self.is_recording = True
        self.mark_count += 1
        return True

    def release_recording_flag(self) -> None:
        self.is_recording = False

    # 게이트 통과 경로에서 spawn 인자 평가용 no-op 기동 메서드
    def start_record(self, *args, **kwargs):
        return MagicMock()

    def start_record_with_fallback(self, *args, **kwargs):
        return MagicMock()


class FakeExtractor:
    async def is_live(self) -> bool:
        return True

    async def get_metadata(self) -> dict:
        return {"channel_name": "스트리머"}


@pytest.fixture(autouse=True)
def _isolate():
    _low_disk_warn_gate.clear()
    SessionManager._sessions.clear()
    yield
    _low_disk_warn_gate.clear()
    SessionManager._sessions.clear()


# ─── 게이트 차단: 플래그·세션·스폰 누수 없음 ───────────────────────────────


async def test_blocked_under_5gb_no_flag_no_session_no_spawn():
    recorder = FakeRecorder()
    with _gate_patch(LOW_FREE_GB), patch("app.services.scheduler.spawn_background_task") as spawn:
        result = await trigger_recording(
            "ch1", "twitch", "스트리머", object(), recorder, {}, record_type="manual"
        )
    assert result is False
    assert recorder.mark_count == 0  # 플래그 선점 자체 없음 → 누수 원천 차단
    assert SessionManager._sessions == {}  # 세션 생성 없음
    spawn.assert_not_called()  # 녹화·워치독 기동 없음


async def test_blocked_soop_dispatch_not_called():
    recorder = FakeRecorder()
    with (
        _gate_patch(LOW_FREE_GB),
        patch("app.services.scheduler._try_dispatch_soop", new=AsyncMock()) as dispatch,
    ):
        result = await trigger_recording(
            "ch1", "soop", "스트리머", object(), recorder, {}, record_type="scheduled"
        )
    assert result is False
    dispatch.assert_not_awaited()  # SOOP 워커 발행 전에 차단


# ─── 저용량 경고 반복 억제 (기존 FailureStreakGate 패턴) ───────────────────


def test_warning_boundary_allows_recording_and_does_not_mask_block():
    with patch("app.services.storage_manager.logger.warning") as warn:
        for free in [5, 9, 9.9]:
            with _gate_patch(free):
                assert StorageManager.check_disk_before_recording()
        assert warn.call_count == 1
        with _gate_patch(4.9):
            assert not StorageManager.check_disk_before_recording()
        assert warn.call_count == 2
        with _gate_patch(10):
            assert StorageManager.check_disk_before_recording()
        assert warn.call_count == 2


async def test_warning_suppressed_within_episode(caplog):
    recorder = FakeRecorder()
    args = ("ch1", "twitch", "스트리머", object(), recorder, {})
    with _gate_patch(LOW_FREE_GB), caplog.at_level(logging.WARNING):
        await trigger_recording(*args)
        first = [r for r in caplog.records if "디스크 여유 공간 부족" in r.getMessage()]
        await trigger_recording(*args)
        second = [r for r in caplog.records if "디스크 여유 공간 부족" in r.getMessage()]
    assert len(first) == 1  # 에피소드 첫 차단만 WARNING
    assert len(second) == 1  # 반복 차단 구간에서는 경고 추가 없음


# ─── 차단 후 회복: 게이트 리셋 + 녹화 재시작 가능 ──────────────────────────


async def test_recovery_resets_gate_and_allows_recording(caplog):
    recorder = FakeRecorder()
    with _gate_patch(LOW_FREE_GB), caplog.at_level(logging.WARNING):
        assert await trigger_recording("ch1", "twitch", "스트리머", object(), recorder, {}) is False
        with (
            _gate_patch(20.0),
            patch("app.services.scheduler.SessionManager"),
            patch(
                "app.services.scheduler._build_recording_cmd",
                new=AsyncMock(return_value=(["cmd"], "out.ts")),
            ),
            patch("app.services.scheduler.spawn_background_task") as spawn,
        ):
            result = await trigger_recording("ch1", "twitch", "스트리머", object(), recorder, {})
        assert result is True
        assert recorder.mark_count == 1  # 회복 → 플래그 획득 정상
        spawn.assert_called_once()
        with _gate_patch(LOW_FREE_GB):  # 재저용량 → 새 에피소드, 경고 재발
            assert (
                await trigger_recording("ch1", "twitch", "스트리머", object(), recorder, {})
                is False
            )
    warnings = [r for r in caplog.records if "디스크 여유 공간 부족" in r.getMessage()]
    assert len(warnings) == 2  # 에피소드별 1회씩 총 2회


# ─── 확인 실패 시 기존 정책대로 허용 ──────────────────────────────────────


async def test_check_failure_allows_recording():
    recorder = FakeRecorder()
    with (
        patch("app.services.storage_manager.shutil.disk_usage", side_effect=OSError("boom")),
        patch("app.services.scheduler.SessionManager"),
        patch(
            "app.services.scheduler._build_recording_cmd",
            new=AsyncMock(return_value=(["cmd"], "out.ts")),
        ),
        patch("app.services.scheduler.spawn_background_task"),
    ):
        result = await trigger_recording("ch1", "twitch", "스트리머", object(), recorder, {})
    assert result is True  # 확인 불가 → 진행 허용 (기존 check_disk_before_recording 정책)
    assert recorder.mark_count == 1


# ─── 사용처 False 의미: 예약 대시보드 상태 ────────────────────────────────


async def test_scheduled_state_reports_error_when_blocked():
    from app.services import scheduler as sched

    class FakeExtractorClass:
        def __init__(self, channel_id: str, cookies=None):
            pass

        async def is_live(self) -> bool:
            return True

        async def get_metadata(self) -> dict:
            return {"channel_name": "스트리머"}

    with (
        _gate_patch(LOW_FREE_GB),
        patch.dict(sched.EXTRACTOR_MAP, {"twitch": FakeExtractorClass}),
        patch("app.utils.cookie_manager.get_platform_cookies", return_value=None),
    ):
        await sched._run_scheduled_check({"platform": "twitch", "id": "ch1", "name": "스트리머"})
    state = sched.scheduled_check_state()["ch1"]
    assert state["result"] == "error"  # 미시작을 live로 표기하지 않는다


# ─── 수동 경로: False를 성공으로 포장하지 않는다 ──────────────────────────


async def test_manual_start_reports_failure_when_blocked():
    from fastapi import HTTPException

    from app.api.recordings import _execute_recording

    with _gate_patch(LOW_FREE_GB), pytest.raises(HTTPException) as ei:
        await _execute_recording(
            "ch1", "twitch", "스트리머", "best", "manual", FakeExtractor(), FakeRecorder()
        )
    assert ei.value.status_code == 400
    assert "디스크" in ei.value.detail


async def test_manual_start_success_message_and_broadcast():
    from app.api.recordings import _execute_recording

    recorder = FakeRecorder()
    with (
        _gate_patch(20.0),
        patch("app.services.scheduler.SessionManager"),
        patch(
            "app.services.scheduler._build_recording_cmd",
            new=AsyncMock(return_value=(["cmd"], "out.ts")),
        ),
        patch("app.services.scheduler.spawn_background_task"),
        patch("app.api.recordings.broadcast_event", new=AsyncMock()) as be,
    ):
        result = await _execute_recording(
            "ch1", "twitch", "스트리머", "best", "manual", FakeExtractor(), recorder
        )
    assert result["code"] == "started"
    assert "수동" in result["message"]
    be.assert_awaited_once()
