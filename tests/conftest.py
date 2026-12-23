"""테스트 전역 픽스처: 모든 테스트가 프로덕션 DB 대신 격리된 SQLite를 쓰게 한다.

회귀 배경(2026-09-24): test_channel_db/test_scheduled_channels가 프로덕션
data/stream_record.db를 delete-all로 정리하며, 세션 중 실사용 채널 등록이
삭제되는 사고가 발생했다. 이 conftest는 app 임포트 전에 격리 스위치를
설정해 그런 사고를 구조적으로 차단한다.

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
