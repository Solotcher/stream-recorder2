"""
StorageManager 단위 테스트 (Priority B4)
"""

import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.config import settings
from app.services.storage_manager import StorageManager


def _release(path):
    from scripts import media_integrity as mi

    with patch.object(mi, "_inspect", return_value={"state": "ok", "audio": True}):
        assert mi.finish(settings.OUTPUT_DIR, [], path)


def _setup_test_env():
    """테스트용 격리된 OUTPUT_DIR + DATA_DIR 생성"""
    tmpdir = tempfile.mkdtemp(prefix="test_storage_")
    old_output = settings.OUTPUT_DIR
    old_data = settings.DATA_DIR
    settings.OUTPUT_DIR = os.path.join(tmpdir, "output")
    settings.DATA_DIR = os.path.join(tmpdir, "data")
    os.makedirs(settings.OUTPUT_DIR, exist_ok=True)
    os.makedirs(settings.DATA_DIR, exist_ok=True)
    return tmpdir, old_output, old_data


def _teardown(tmpdir, old_output, old_data):
    shutil.rmtree(tmpdir, ignore_errors=True)
    settings.OUTPUT_DIR = old_output
    settings.DATA_DIR = old_data


def test_get_disk_usage_returns_dict():
    """get_disk_usage()가 구조화된 dict를 반환하는지 검증"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        result = StorageManager.get_disk_usage()
        assert isinstance(result, dict)
        assert "total_gb" in result
        assert "used_gb" in result
        assert "free_gb" in result
        assert "percent_used" in result
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_is_disk_critical_false_by_default():
    """정상 디스크 상황에서는 critical=False"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        assert StorageManager.is_disk_critical(threshold=99.9) is False
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_cleanup_old_files_deletes_expired():
    """30일 초과 파일을 삭제하는지 검증"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        old_file = os.path.join(settings.OUTPUT_DIR, "old_recording.ts")
        new_file = os.path.join(settings.OUTPUT_DIR, "new_recording.ts")

        # 새 파일 생성
        with open(new_file, "w") as f:
            f.write("x" * 1024)

        # 오래된 파일 생성 (수정시간을 31일 전으로 조작)
        with open(old_file, "w") as f:
            f.write("x" * 2048)
        old_mtime = (datetime.now() - timedelta(days=31)).timestamp()
        os.utime(old_file, (old_mtime, old_mtime))

        _release(old_file)
        result = StorageManager.cleanup_old_files(retention_days=30)

        assert os.path.exists(new_file), "30일 이하 파일은 보존되어야 함"
        assert not os.path.exists(old_file), "30일 초과 파일은 삭제되어야 함"
        assert result["deleted_count"] >= 1
        assert result["freed_bytes"] >= 2048
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_cleanup_protects_data_dir():
    """data/ 디렉토리 내 .key/.env/.db 파일은 삭제되지 않아야 함"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        protected_files = [
            os.path.join(settings.DATA_DIR, "test.key"),
            os.path.join(settings.DATA_DIR, "test.env"),
            os.path.join(settings.DATA_DIR, "test.db"),
        ]
        for pf in protected_files:
            with open(pf, "w") as f:
                f.write("x" * 512)
            old_mtime = (datetime.now() - timedelta(days=31)).timestamp()
            os.utime(pf, (old_mtime, old_mtime))

        StorageManager.cleanup_old_files(retention_days=30)

        for pf in protected_files:
            assert os.path.exists(pf), f"보호 파일이 삭제됨: {pf}"
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_auto_cleanup_if_needed_below_threshold():
    """임계치 미만에서는 트리거되지 않음"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        result = StorageManager.auto_cleanup_if_needed(threshold=99.9)
        assert result.get("triggered") is False
    finally:
        _teardown(tmpdir, old_out, old_data)


# ═══════════════════════════════════════════════════════════════════════════════
# 추가 커버리지: I/O 오류 경로, _is_protected, _get_candidate_files, check_disk 등
# ═══════════════════════════════════════════════════════════════════════════════


def test_get_disk_usage_returns_error_on_invalid_path():
    """존재하지 않는 경로에서 get_disk_usage는 error dict 반환"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        invalid = os.path.join(tmpdir, "nonexistent")
        settings.OUTPUT_DIR = invalid
        result = StorageManager.get_disk_usage()
        assert "error" in result
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_is_disk_critical_above_threshold():
    """임계치 초과 시 critical=True"""
    with (
        patch(
            "app.services.storage_manager.StorageManager.get_disk_usage",
            return_value={"percent_used": 96.0},
        ),
    ):
        assert StorageManager.is_disk_critical(threshold=95.0) is True


def test_is_protected_by_extension():
    """_PROTECTED_FILES 확장자 파일은 보호"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        assert StorageManager._is_protected(os.path.join(settings.DATA_DIR, "secret.key")) is True
        assert StorageManager._is_protected(os.path.join(settings.DATA_DIR, "config.env")) is True
        assert (
            StorageManager._is_protected(os.path.join(settings.OUTPUT_DIR, "recording.ts")) is False
        )
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_is_protected_in_data_dir():
    """DATA_DIR 내부 일반 파일도 보호"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        assert (
            StorageManager._is_protected(os.path.join(settings.DATA_DIR, "user_settings.json"))
            is True
        )
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_get_candidate_files_excludes_recent():
    """1시간 미만 파일은 후보에서 제외"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        recent = os.path.join(settings.OUTPUT_DIR, "recent.ts")
        with open(recent, "w") as f:
            f.write("x")
        # 방금 생성했으므로 1시간 미만 → 후보에서 제외
        candidates = StorageManager._get_candidate_files(settings.OUTPUT_DIR, retention_days=30)
        assert recent not in candidates
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_cleanup_old_files_no_candidates():
    """정리 대상 파일이 없으면 deleted_count=0"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        result = StorageManager.cleanup_old_files(retention_days=30)
        assert result["deleted_count"] == 0
        assert result["freed_bytes"] == 0
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_cleanup_old_files_uses_default_retention():
    """retention_days=None 시 settings.STORAGE_RETENTION_DAYS 사용"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        with patch.object(settings, "STORAGE_RETENTION_DAYS", 1):
            old_file = os.path.join(settings.OUTPUT_DIR, "old.ts")
            with open(old_file, "w") as f:
                f.write("x" * 1024)
            old_mtime = (datetime.now() - timedelta(days=2)).timestamp()
            os.utime(old_file, (old_mtime, old_mtime))
            _release(old_file)
            result = StorageManager.cleanup_old_files()
        assert result["deleted_count"] >= 1
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_delete_candidate_files_continues_on_error():
    """파일 삭제 중 오류 발생해도 계속 진행"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        valid = os.path.join(settings.OUTPUT_DIR, "valid.ts")
        invalid = os.path.join(settings.OUTPUT_DIR, "nonexistent.ts")
        with open(valid, "w") as f:
            f.write("x" * 512)
        _release(valid)
        deleted, freed, errors = StorageManager._delete_candidate_files([invalid, valid])
        assert deleted == 1
        assert freed >= 512
        assert len(errors) >= 1  # nonexistent.ts 삭제 실패
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_build_cleanup_result_formats_correctly():
    """_build_cleanup_result가 정확한 dict 반환"""
    result = StorageManager._build_cleanup_result(3, 1048576, [])
    assert result["deleted_count"] == 3
    assert result["freed_bytes"] == 1048576
    assert result["freed_mb"] == 1.0
    assert result["errors"] == []


def test_build_cleanup_result_caps_errors():
    """errors가 5개 초과면 5개로 제한"""
    errors_list = [str(i) for i in range(10)]
    result = StorageManager._build_cleanup_result(0, 0, errors_list)
    assert len(result["errors"]) == 5


def test_check_disk_before_recording_sufficient_space():
    """여유 공간 충분 시 True"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        # 기본 tmpdir는 일반적으로 여유가 있음
        assert StorageManager.check_disk_before_recording(min_free_gb=0.001) is True
    finally:
        _teardown(tmpdir, old_out, old_data)


def test_check_disk_before_recording_returns_true_on_error():
    """disk_usage 실패 시 True 반환 (진행 허용)"""
    with (
        patch(
            "app.services.storage_manager.shutil.disk_usage", side_effect=Exception("disk error")
        ),
    ):
        assert StorageManager.check_disk_before_recording() is True


def test_auto_cleanup_if_needed_triggers_cleanup():
    """임계치 초과 시 정리 트리거"""
    tmpdir, old_out, old_data = _setup_test_env()
    try:
        old_file = os.path.join(settings.OUTPUT_DIR, "cleanme.ts")
        with open(old_file, "w") as f:
            f.write("x" * 2048)
        old_mtime = (datetime.now() - timedelta(days=31)).timestamp()
        os.utime(old_file, (old_mtime, old_mtime))

        _release(old_file)
        result = StorageManager.auto_cleanup_if_needed(threshold=-1.0)
        assert result.get("triggered") is True
        assert result.get("deleted_count", 0) >= 1
        assert not os.path.exists(old_file)
    finally:
        _teardown(tmpdir, old_out, old_data)
