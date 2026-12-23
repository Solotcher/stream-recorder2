"""
디스크 사용량 모니터링 및 오래된 녹화 파일 자동 정리 서비스.
"""

import os
import shutil
from datetime import datetime, timedelta

from app.core.config import settings
from app.core.logger import logger
from app.utils.alert_suppressor import FailureStreakGate
from scripts.media_integrity import basic_trial

# 보호 대상 파일 확장자/패턴 (절대 삭제하지 않음)
_PROTECTED_FILES = {".key", ".env", ".db", ".db-wal", ".db-shm"}
_MIN_CLEANUP_AGE_HOURS = 1  # 최소 1시간 미만 파일은 절대 삭제하지 않음

# 저용량 차단 경고 억제 — streak 게이트 패턴.
# 같은 채널의 저용량 에피소드당 첫 1회만 WARNING, 공간 회복 시 리셋.
_low_disk_warn_gate = FailureStreakGate()


class StorageManager:
    """디스크 상태를 확인하고 TTL 기반 자동 정리를 수행하는 서비스."""

    @staticmethod
    def get_disk_usage() -> dict:
        """OUTPUT_DIR 디스크 사용량을 반환한다."""
        try:
            usage = shutil.disk_usage(settings.OUTPUT_DIR)
            total_gb = usage.total / (1024**3)
            used_gb = usage.used / (1024**3)
            free_gb = usage.free / (1024**3)
            percent_used = (usage.used / usage.total) * 100
            return {
                "total_gb": round(total_gb, 2),
                "used_gb": round(used_gb, 2),
                "free_gb": round(free_gb, 2),
                "percent_used": round(percent_used, 2),
            }
        except Exception as e:
            logger.error(f"디스크 사용량 조회 실패: {e}")
            return {"error": str(e)}

    @staticmethod
    def is_disk_critical(threshold: float = 95.0) -> bool:
        """디스크 사용률이 임계치를 초과했는지 확인한다."""
        usage = StorageManager.get_disk_usage()
        percent = usage.get("percent_used", 0)
        return percent > threshold

    @staticmethod
    def _is_protected(file_path: str) -> bool:
        """data/ 디렉토리 내 보호 대상 파일인지 확인한다."""
        ext = os.path.splitext(file_path)[1].lower()
        if ext in _PROTECTED_FILES:
            return True
        dirname = os.path.dirname(os.path.normpath(file_path))
        data_dir = os.path.normpath(settings.DATA_DIR)
        return os.path.commonpath([dirname, data_dir]) == data_dir

    @staticmethod
    def _get_candidate_files(base_dir: str, retention_days: int) -> list[str]:
        """삭제 후보 파일 목록을 수집한다 (retention_days 초과, 보호 대상 제외)."""
        candidates = []
        threshold = datetime.now() - timedelta(days=retention_days)
        min_age = datetime.now() - timedelta(hours=_MIN_CLEANUP_AGE_HOURS)

        try:
            for root, _dirs, files in os.walk(base_dir):
                _dirs[:] = [d for d in _dirs if d != ".integrity"]
                for f in files:
                    file_path = os.path.join(root, f)
                    if StorageManager._is_protected(file_path):
                        continue
                    try:
                        mtime = datetime.fromtimestamp(os.path.getmtime(file_path))
                    except (OSError, ValueError):
                        continue
                    if mtime > min_age:
                        continue
                    if mtime < threshold:
                        candidates.append(file_path)
        except Exception as e:
            logger.error(f"디렉토리 탐색 중 오류: {e}")

        return candidates

    @staticmethod
    def cleanup_old_files(retention_days: int = None) -> dict:
        retention = (
            retention_days
            if retention_days is not None
            else getattr(settings, "STORAGE_RETENTION_DAYS", 30)
        )
        logger.info(f"디스크 정리 시작 (retention={retention}일, target={settings.OUTPUT_DIR})")

        candidates = StorageManager._get_candidate_files(settings.OUTPUT_DIR, retention)
        if not candidates:
            logger.info("정리 대상 파일 없음")
            return {"deleted_count": 0, "freed_bytes": 0}

        deleted_count, freed_bytes, errors = StorageManager._delete_candidate_files(candidates)
        result = StorageManager._build_cleanup_result(deleted_count, freed_bytes, errors)

        usage = StorageManager.get_disk_usage()
        logger.info(f"디스크 정리 완료: {deleted_count}개 파일, {result['freed_mb']}MB 확보")
        logger.info(f"정리 후 디스크 사용률: {usage.get('percent_used', '?')}%")
        return result

    @staticmethod
    def _delete_candidate_files(candidates: list[str]) -> tuple[int, int, list[str]]:
        from scripts.media_integrity import remove_verified

        deleted_count = 0
        freed_bytes = 0
        errors = []
        for file_path in candidates:
            try:
                size = os.path.getsize(file_path)
                if not remove_verified(settings.OUTPUT_DIR, file_path):
                    continue
                deleted_count += 1
                freed_bytes += size
                logger.info(f"정리 완료: {file_path} ({size // (1024 * 1024)}MB)")
            except Exception as e:
                errors.append(str(e))
                logger.warning(f"파일 삭제 실패: {file_path} - {e}")
        return deleted_count, freed_bytes, errors

    @staticmethod
    def _build_cleanup_result(deleted_count: int, freed_bytes: int, errors: list[str]) -> dict:
        return {
            "deleted_count": deleted_count,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 1),
            "errors": errors[:5] if errors else [],
        }

    @staticmethod
    def check_disk_before_recording(min_free_gb: float = 5.0, channel_name: str = "") -> bool:
        """녹화 시작 전 디스크 여유 공간 확인.
        min_free_gb 미만이면 False 반환(녹화 차단), True면 진행 가능.
        확인 실패 시 기존 정책대로 True(허용). 차단 경고는 에피소드당 1회만.
        """
        try:
            usage = shutil.disk_usage(settings.OUTPUT_DIR)
            free_gb = usage.free / (1024**3)
        except Exception as e:
            logger.error(f"디스크 사용량 확인 실패: {e}")
            return True  # 확인 불가면 일단 진행 허용

        channel_tag = f" [{channel_name}]" if channel_name else ""
        gate_key = f"block:{channel_name}"
        caution_key = f"warn:{channel_name}"
        if free_gb < min_free_gb:
            if _low_disk_warn_gate.should_alert(gate_key):
                logger.warning(
                    f"디스크 여유 공간 부족{channel_tag}: "
                    f"{free_gb:.1f}GB 남음 (최소 필요: {min_free_gb:.1f}GB). "
                    f"녹화를 시작하지 않습니다."
                )
            else:
                logger.debug(
                    f"디스크 여유 공간 부족{channel_tag}: {free_gb:.1f}GB — "
                    f"녹화 차단 유지 (경고 억제)"
                )
            return False

        _low_disk_warn_gate.reset(gate_key)  # 회복 — 다음 저용량 에피소드에서 경고 재발
        if free_gb >= min_free_gb * 2:
            _low_disk_warn_gate.reset(caution_key)
        elif _low_disk_warn_gate.should_alert(caution_key):
            logger.warning(
                f"디스크 여유 공간 주의{channel_tag}: "
                f"{free_gb:.1f}GB 남음 (임계치: {min_free_gb:.1f}GB)"
            )
        return True

    @staticmethod
    def auto_cleanup_if_needed(threshold: float = 95.0, retention_days: int = 30) -> dict:
        """디스크 사용률이 threshold 초과 시 자동 정리를 실행한다."""
        usage = StorageManager.get_disk_usage()
        percent = usage.get("percent_used", 0)
        if percent < threshold or basic_trial():
            return {"triggered": False, "percent_used": percent}
        logger.warning(f"디스크 사용률 {percent:.1f}% > {threshold}% — 자동 정리 트리거")
        cleanup_result = StorageManager.cleanup_old_files(retention_days)
        cleanup_result["triggered"] = True
        cleanup_result["percent_used_before"] = percent
        return cleanup_result
