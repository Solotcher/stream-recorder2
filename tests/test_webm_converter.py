"""WebM → MP4 공용 변환 검증 (원본 절대 자동 삭제 금지 + 안전한 재시도 계약)."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.webm_converter import convert_webm_to_mp4


@pytest.fixture(autouse=True)
def video_probe(monkeypatch, valid_media):
    monkeypatch.setattr("app.services.webm_converter.report_job", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.webm_converter.start_job_heartbeat", lambda *a: lambda: None)
    result = SimpleNamespace(
        returncode=0, stdout='{"streams":[{"duration":"12.3","codec_type":"video"}]}'
    )
    monkeypatch.setattr("app.services.webm_converter.subprocess.run", lambda *a, **k: result)
    monkeypatch.setattr("app.services.webm_converter.resolve_ffmpeg_path", lambda: "ffmpeg")
    return result


@pytest.mark.parametrize(
    "failure",
    [
        "empty",
        "small",
        "corrupt",
        "no-video",
        "zero-duration",
        "timeout",
        "collision",
        "existing",
        "no-link",
    ],
)
def test_reject_unsafe_conversion(tmp_path, monkeypatch, video_probe, failure):
    webm = tmp_path / "sample.webm"
    final = webm.with_suffix(".mp4")
    webm.write_bytes(b"original")
    if failure == "existing":
        final.write_bytes(b"previous")
    if failure == "no-link":

        def unsupported(*args):
            raise OSError("hard links unavailable")

        monkeypatch.setattr(os, "link", unsupported)
    if failure == "corrupt":
        video_probe.returncode = 1
    if failure == "no-video":
        video_probe.stdout = '{"streams":[]}'
    if failure == "zero-duration":
        video_probe.stdout = '{"streams":[{"codec_type":"video","duration":"0"}]}'

    async def run(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"x" * {"empty": 0, "small": 32}.get(failure, 2048))
        if failure == "timeout":
            raise TimeoutError
        if failure == "collision":
            final.write_bytes(b"previous")
        return 0, ""

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", run)
    assert convert_webm_to_mp4(str(webm)) is None
    assert webm.read_bytes() == b"original"
    if failure in ("collision", "existing"):
        assert final.read_bytes() == b"previous"
        assert set(tmp_path.iterdir()) == {webm, final, tmp_path / ".integrity"}
    else:
        assert set(tmp_path.iterdir()) == {webm, tmp_path / ".integrity"}


def test_convert_produces_mp4(tmp_path, monkeypatch):
    """변환 성공 시 .mp4가 생성되고 원본 webm은 유지된다 (기존 자료 자동 삭제 금지)."""
    webm = tmp_path / "sample.webm"
    webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)

    # ffmpeg 실행 경계를 mock: 성공 시 (0, b"") 반환 + mp4 파일 생성
    async def fake_run(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"x" * 2048)
        return 0, b""

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", fake_run)
    result = convert_webm_to_mp4(str(webm))
    assert result is not None
    assert result.endswith(".mp4")
    assert webm.exists(), "성공 시에도 원본 webm은 삭제되지 않아야 함"
    assert webm.read_bytes() == b"\x1a\x45\xdf\xa3" + b"\x00" * 100


def test_convert_failure_preserves_original(tmp_path, monkeypatch):
    """변환 실패 시 원본 WebM을 삭제하지 않는다."""
    webm = tmp_path / "corrupt.webm"
    webm.write_bytes(b"not a real webm")

    async def fake_run(cmd, **kw):
        return 1, b"error"

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", fake_run)
    result = convert_webm_to_mp4(str(webm))
    assert result is None
    assert webm.exists(), "원본 WebM이 보존되어야 함"


def test_retry_after_failure_preserves_original(tmp_path, monkeypatch):
    """재시도 경로: 1차 실패 후 2차 성공해도 원본은 유지된다."""
    webm = tmp_path / "retry.webm"
    webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)

    async def fail_run(cmd, **kw):
        return 1, b"error"

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", fail_run)
    assert convert_webm_to_mp4(str(webm)) is None
    assert webm.exists()

    async def ok_run(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"x" * 2048)
        return 0, b""

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", ok_run)
    result = convert_webm_to_mp4(str(webm))
    assert result is not None and result.endswith(".mp4")
    assert webm.exists(), "재시도 성공 후에도 원본이 유지되어야 함"


# ─── ffmpeg 커맨드 계약 (mock이 받은 cmd로 검증) ─────────────────────────


def test_convert_command_contract(tmp_path, monkeypatch):
    """cmd는 list-form이고 -c:v libx264 / -c:a aac 포함, 입출력 경로가 정확하다."""
    webm = tmp_path / "legacy_recording.webm"
    webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
    captured: dict = {}

    async def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        Path(cmd[-1]).write_bytes(b"x" * 2048)
        return 0, b""

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", fake_run)
    result = convert_webm_to_mp4(str(webm))

    assert result == str(webm).replace(".webm", ".mp4")
    cmd = captured["cmd"]
    # list-form (문자열 join 금지 — Global Constraints)
    assert isinstance(cmd, list)
    assert all(isinstance(token, str) for token in cmd)
    # 트랜스코딩 코덱 계약
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-c:a") + 1] == "aac"
    # 입력/출력 경로 정확
    assert cmd[cmd.index("-i") + 1] == str(webm)
    assert cmd[-1] != result and cmd[-1].endswith(".mp4")
    assert Path(result).stat().st_size == 2048


# ── H.264 copy 리먹스 분기 (2026-11-17 — avc1 코덱 우선 대응) ─────────────


def test_h264_part_uses_copy_remux(tmp_path, monkeypatch):
    """H.264(WebM avc1) 코덱 파일은 재인코딩 없이 -c:v copy 리먹스한다.

    WebM에 H.264가 기록되면 libx264 재인코딩(파일당 최장 1시간) 없이
    즉시 MP4로 전환 가능 — 변환 병목 제거.
    """
    webm = tmp_path / "avc1_recording.webm"
    webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)
    captured = {}

    async def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        Path(cmd[-1]).write_bytes(b"x" * 2048)
        return 0, b""

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", fake_run)
    monkeypatch.setattr("app.services.webm_converter._probe_video_codec", lambda p: "h264")
    result = convert_webm_to_mp4(str(webm))

    assert result is not None
    cmd = captured["cmd"]
    assert "-c:v" in cmd and "copy" in cmd[cmd.index("-c:v") + 1]
    assert "libx264" not in cmd
    assert "-c:a" in cmd and "aac" in cmd[cmd.index("-c:a") + 1]


def test_vp9_part_uses_reencode(tmp_path, monkeypatch):
    """VP9 코덱 파일은 기존 libx264 재인코딩 경로를 유지한다."""
    webm = tmp_path / "vp9_recording.webm"
    webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)
    captured = {}

    async def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        Path(cmd[-1]).write_bytes(b"x" * 2048)
        return 0, b""

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", fake_run)
    monkeypatch.setattr("app.services.webm_converter._probe_video_codec", lambda p: "vp9")
    result = convert_webm_to_mp4(str(webm))

    assert result is not None
    assert "libx264" in captured["cmd"]


def test_probe_failure_falls_back_to_reencode(tmp_path, monkeypatch):
    """코덱 조회 실패 시 안전하게 재인코딩 경로로 폴백한다."""
    webm = tmp_path / "unknown_recording.webm"
    webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)
    captured = {}

    async def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        Path(cmd[-1]).write_bytes(b"x" * 2048)
        return 0, b""

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", fake_run)
    monkeypatch.setattr("app.services.webm_converter._probe_video_codec", lambda p: None)
    result = convert_webm_to_mp4(str(webm))

    assert result is not None
    assert "libx264" in captured["cmd"]
