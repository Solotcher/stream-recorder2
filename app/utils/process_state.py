import json
import os

import psutil

from app.core.config import settings
from app.core.logger import logger

_PID_FILENAME = "active_pids.json"


def _pid_file() -> str:
    """DATA_DIR을 호출 시점에 조회해 테스트의 monkeypatch가 반영되게 한다."""
    return os.path.join(settings.DATA_DIR, _PID_FILENAME)


def _load_pids() -> dict:
    pid_file = _pid_file()
    if not os.path.exists(pid_file):
        return {}
    try:
        with open(pid_file, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"PID 파일 로드 실패: {e}")
        return {}


def _save_pids(data: dict) -> None:
    try:
        pid_file = _pid_file()
        os.makedirs(os.path.dirname(pid_file), exist_ok=True)
        with open(pid_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"PID 파일 저장 실패: {e}")


def register_process(channel_id: str, pid: int, metadata: dict) -> None:
    data = _load_pids()
    data[channel_id] = {"pid": pid, "metadata": metadata}
    _save_pids(data)
    logger.info(f"프로세스 상태 저장됨: [{channel_id}] PID={pid}")


def unregister_process(channel_id: str) -> None:
    data = _load_pids()
    if channel_id in data:
        del data[channel_id]
        _save_pids(data)


def cleanup_and_get_active_processes() -> dict:
    data = _load_pids()
    active_processes, dead_channels = _partition_processes(data)
    if dead_channels:
        _cleanup_dead_channels(data, dead_channels)
    return active_processes


def _partition_processes(data: dict) -> tuple[dict, list]:
    active = {}
    dead = []
    for ch_id, info in data.items():
        pid = info.get("pid")
        if pid and psutil.pid_exists(pid):
            try:
                proc = psutil.Process(pid)
                cmdline = proc.cmdline()
                if "streamlink" in str(cmdline) or "ffmpeg" in str(cmdline):
                    active[ch_id] = info
                else:
                    dead.append(ch_id)
            except psutil.NoSuchProcess:
                dead.append(ch_id)
        else:
            dead.append(ch_id)
    return active, dead


def _cleanup_dead_channels(data: dict, dead_channels: list) -> None:
    for ch in dead_channels:
        del data[ch]
    _save_pids(data)
    logger.info(f"시스템에 없는 과거 프로세스 청소 완료: {dead_channels}")
