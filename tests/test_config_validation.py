"""POST /api/config 기록 가능 값에 대한 경로 탐색/주입 방지 검증(보안검수 P2-T6)."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def disable_api_key():
    """로컬 data/.env의 실제 키와 무관하게 인증 비활성 상태로 검증한다."""
    with patch("app.core.config.settings.API_KEY", ""):
        yield


@pytest.fixture
def blocked_env_write():
    """검증 통과 시에도 실제 data/.env가 오염되지 않도록 쓰기를 차단한다.

    config_routes는 핸들러 내부에서 env_manager.update_env_file을 lazy import하므로
    소스 모듈 쪽을 패치해야 한다.
    """
    with patch("app.utils.env_manager.update_env_file") as mock_update:
        yield mock_update


@pytest.mark.parametrize(
    "payload",
    [
        {"RCLONE_PATH": "../evil/run.sh"},
        {"RCLONE_PATH": "C:\\Windows\\System32\\cmd.exe"},
        {"FILENAME_PATTERN": "../../{date}"},
        {"FILENAME_PATTERN": "subdir/{date}_{title}"},
        {"OUTPUT_DIR": "../../etc"},
    ],
)
def test_malicious_config_values_rejected(payload, blocked_env_write):
    """구분자/상위경로 포함 설정은 422로 거부되며 .env에 기록되지 않는다."""
    resp = client.post("/api/config", json=payload)
    assert resp.status_code == 422
    blocked_env_write.assert_not_called()


def test_safe_filename_pattern_accepted(blocked_env_write):
    """정상 패턴은 200이고 env 기록 함수로 전달된다."""
    resp = client.post("/api/config", json={"FILENAME_PATTERN": "{date}_{streamer}_{title}"})
    assert resp.status_code == 200
    blocked_env_write.assert_called_once()


def test_absolute_output_dir_without_traversal_accepted(blocked_env_write):
    """절대경로 OUTPUT_DIR은 '..'만 없으면 허용된다(정당한 외장 디스크 사용)."""
    resp = client.post("/api/config", json={"OUTPUT_DIR": "D:\\Recordings"})
    assert resp.status_code == 200
