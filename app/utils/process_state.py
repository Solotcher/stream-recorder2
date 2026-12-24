import json
import os
from pathlib import Path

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


def register_process(channel_id: str, pid: int, metadata: dict) -> float | None:
    data = _load_pids()
    data[channel_id] = {"pid": pid, "metadata": metadata}
    try:
        data[channel_id]["created"] = psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        logger.warning(f"[{channel_id}] PID={pid} 시작 시간 확인 불가")
    _save_pids(data)
    logger.info(f"프로세스 상태 저장됨: [{channel_id}] PID={pid}")
    return data[channel_id].get("created")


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


def _recording_command(cmd: list[str], output: str) -> bool:
    """실행 파일 또는 Python 진입점과 등록된 출력 경로를 대조한다."""
    if not cmd:
        return False
    name = Path(cmd[0]).stem.lower()
    if name.startswith("python") and len(cmd) > 1:
        name = cmd[2] if cmd[1] == "-m" and len(cmd) > 2 else Path(cmd[1]).stem
    if name not in {"streamlink", "ffmpeg", "yt-dlp", "yt_dlp"}:
        return False
    if not output:
        return True
    if name == "ffmpeg":
        return cmd[-1] == output
    return any(
        arg in {"-o", "--output"} and value == output
        for arg, value in zip(cmd, cmd[1:], strict=False)
    )


def verified_process(info: dict) -> psutil.Process | None:
    """PID 재사용과 출력 경로를 대조한다. 권한 거부는 호출자가 보류한다."""
    pid = info.get("pid")
    if not isinstance(pid, int) or pid <= 0 or not psutil.pid_exists(pid):
        return None
    try:
        proc = psutil.Process(pid)
        if info.get("created") is not None and proc.create_time() != info["created"]:
            return None
        output = info.get("metadata", {}).get("output_path", "")
        return proc if _recording_command(proc.cmdline(), output) else None
    except psutil.NoSuchProcess:
        return None


def _partition_processes(data: dict) -> tuple[dict, list]:
    active = {}
    dead = []
    for ch_id, info in data.items():
        try:
            proc = verified_process(info)
        except psutil.AccessDenied:
            logger.warning(f"[{ch_id}] 프로세스 접근 거부 — 재연결 보류")
            active[ch_id] = {**info, "process": None}
            continue
        if proc is None:
            dead.append(ch_id)
        else:
            active[ch_id] = {**info, "process": proc}
    return active, dead


def _cleanup_dead_channels(data: dict, dead_channels: list) -> None:
    for ch in dead_channels:
        del data[ch]
    _save_pids(data)
    logger.info(f"시스템에 없는 과거 프로세스 청소 완료: {dead_channels}")
