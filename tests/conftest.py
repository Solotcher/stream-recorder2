"""테스트 전역 픽스처: 모든 테스트가 프로덕션 DB 대신 격리된 SQLite를 쓰게 한다.

회귀 배경(2026-09-24): test_channel_db/test_scheduled_channels가 프로덕션
data/stream_record.db를 delete-all로 정리하며, 세션 중 실사용 채널 등록이
삭제되는 사고가 발생했다. 이 conftest는 app 임포트 전에 격리 스위치를
설정해 그런 사고를 구조적으로 차단한다.

추가(Task 6, Ruling T6-6): SOOP 브라우저 워커 Redis 디스패치를 모든 테스트에서
기본 비활성화한다 — 기존 SOOP streamlink 테스트가 폴백 경로를 그대로 검증하며,
실 redis 연결 시도가 테스트 스위트에 스며드는 것을 구조적으로 차단한다.
라우팅 검증 테스트는 자체 mock으로 이 기본값을 덮어쓴다.
"""

import os

import pytest

_TEST_DB_DIR = os.path.join(os.path.dirname(__file__), "_test_db")
os.makedirs(_TEST_DB_DIR, exist_ok=True)
os.environ.setdefault("STREAMREC_DB_DIR", _TEST_DB_DIR)


@pytest.fixture
def valid_media(tmp_path, monkeypatch):
    """합성 바이트를 쓰는 흐름 테스트에서 디코더만 대체한다."""
    monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(
        "scripts.media_integrity._inspect", lambda path: {"state": "ok", "audio": True}
    )


@pytest.fixture(autouse=True)
def _soop_dispatch_off_by_default(monkeypatch):
    """SOOP 워커 디스패치를 항상 실패(False)로 고정 — 기존 경로 폴백 검증 보존.

    conftest 스위치이므로 로컬에 redis 서버가 떠 있어도 어떤 테스트도
    우연히 dispatch에 성공해 위임 러너로 새지 않는다. 라우팅 테스트는
    scheduler의 같은 참조를 자체 mock으로 교체해 이 값을 덮어쓴다.

    추가(P2): 정지 프로토콜 dispatch_soop_stop도 기본 발행 실패로 고정 —
    정지 라우트 테스트가 아닌 이상 어떤 테스트도 redis로 정지 요청을
    발행하지 않게 한다.

    추가(티켓 B2): 요청 상태 등록(declare_soop_request_pending)도 기본 실패로
    고정한다 — 상태 선점 실패 시 디스패처가 발행 자체를 하지 않으므로, 어떤
    테스트도 redis에 상태 키를 쓰거나 수락 확인 폴링에 진입하지 않는다.
    """
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        "app.services.scheduler.dispatch_soop_recording",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "app.services.scheduler.declare_soop_request_pending",
        AsyncMock(return_value=False),
        raising=False,
    )
    monkeypatch.setattr(
        "app.api.recordings.dispatch_soop_stop",
        AsyncMock(return_value=False),
        raising=False,
    )


@pytest.fixture(autouse=True)
def _soop_failure_gate_isolated():
    """P1 실패 streak 게이트(모듈 싱글턴)를 테스트 간 격리한다 (2026-10-16).

    앞 테스트가 남긴 streak이 뒤 테스트의 알림 단언을 조용히 깨는 것을
    구조적으로 차단한다 — T6 dispatch-off fixture와 같은 격리 원칙.
    """
    from app.utils.alert_suppressor import soop_failure_gate

    soop_failure_gate.clear()
    yield
    soop_failure_gate.clear()


@pytest.fixture(autouse=True)
def _rate_limiter_isolated():
    """레이트리미터 슬라이딩 윈도우 버킷을 테스트 간 비운다 (2026-12-10 CI 실측).

    CI 러너는 로컬보다 수 배 빨라 전체 스위트의 API 요청이 60/분 윈도우 안에
    몰리고, 이후 모든 API 테스트가 429로 도미노 실패했다(25건). 테스트 전후로
    버킷을 비워 실행 속도와 무관한 결정론을 보장한다.
    """
    from app.utils import rate_limiter

    rate_limiter._limiter._buckets.clear()
    yield
    rate_limiter._limiter._buckets.clear()
