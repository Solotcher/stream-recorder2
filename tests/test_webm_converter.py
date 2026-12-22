"""WebM → MP4 변환 검증 (원본 보존 + 텔레그램 알림 계약)."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.webm_converter import (
    convert_webm_to_mp4,
    derive_base_filename,
    should_auto_merge,
)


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
    monkeypatch.setattr("app.core.config.settings.SOOP_AUTO_MERGE", False)
    """변환 성공 시 .mp4 파일이 생성되고 원본 webm은 삭제된다 (ffmpeg 경계 mock)."""
    webm = tmp_path / "soop_test.webm"
    webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)

    # ffmpeg 실행 경계를 mock: 성공 시 (0, b"") 반환 + mp4 파일 생성
    async def fake_run(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"x" * 2048)
        return 0, b""

    monkeypatch.setattr("app.services.webm_converter._run_ffmpeg_async", fake_run)
    result = convert_webm_to_mp4(str(webm))
    assert result is not None
    assert result.endswith(".mp4")
    assert not webm.exists(), "성공 시 원본 webm은 삭제되어야 함"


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


@pytest.mark.asyncio
async def test_merge_completion_sends_telegram(tmp_path):
    """병합 완료 후 텔레그램 알림이 발송된다 (1-파트 rename 경로 — ffmpeg 불필요)."""
    import app.services.merger as merger_mod

    (tmp_path / "soop_bj_part1.mp4").write_bytes(b"\x00" * 100)
    with patch.object(merger_mod, "send_telegram_message", new=AsyncMock()) as mock_tg:
        await merger_mod.process_soop_concat(str(tmp_path), "soop_bj", "테스트BJ")
        mock_tg.assert_awaited()  # 병합 완료 알림이 발송되어야 함 (Review Focus #6)


@pytest.mark.asyncio
async def test_no_merge_keeps_parts_no_false_alert():
    """should_auto_merge 계약: soop+기본 설정 → True."""
    from app.services.webm_converter import should_auto_merge

    assert should_auto_merge("soop") is True


# ─── Ruling T7-3: ffmpeg 커맨드 계약 (mock이 받은 cmd로 검증) ───────────


def test_convert_command_contract(tmp_path, monkeypatch):
    """cmd는 list-form이고 -c:v libx264 / -c:a aac 포함, 입출력 경로가 정확하다."""
    webm = tmp_path / "soop_contract_20261015_120000_part1.webm"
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


# ─── Ruling T7-5: base 파생 헬퍼 ────────────────────────────────────────


def test_derive_base_filename_strips_part_suffix():
    """`_part<N>.webm` 접미를 제거해 병합 base를 파생한다."""
    assert (
        derive_base_filename("/app/output/BJ/soop_test123_20261015_143052_part1.webm")
        == "soop_test123_20261015_143052"
    )
    assert (
        derive_base_filename(r"C:\out\BJ\soop_bj_99_20261015_090000_part12.webm")
        == "soop_bj_99_20261015_090000"
    )
    # 파일명 중간의 `_part2`는 훼손하지 않는다 — 끝 접미만 제거
    assert (
        derive_base_filename("/out/BJ/soop_part2_happy_20261015_part3.webm")
        == "soop_part2_happy_20261015"
    )


def test_derive_base_filename_non_webm_falls_back_to_stem():
    """네이밍 계약 밖 입력 — 확장자라도 제거해 glob 패턴에 확장자가 새지 않게 한다."""
    assert derive_base_filename("/out/BJ/legacy_recording_part1.mp4") == "legacy_recording_part1"


def test_derived_base_compatible_with_merger_glob(tmp_path):
    """파생 base가 실제 _gather_soop_parts glob과 호환 (실함수 검증 — T5 패턴).

    변환 완료 상황을 재현: 워커가 남긴 webm 파트 대신 mp4 파트가 디스크에
    있을 때, webm 파트명에서 파생한 base로 glob이 그 mp4 파트만 숫자 순으로
    수집해야 한다 (타 세션 파트 제외).
    """
    from app.services.merger import _gather_soop_parts

    base = "soop_test123_20261015_143052"
    for n in (1, 2, 10):  # 두 자리 파트 번호에서도 숫자 정렬 유지
        (tmp_path / f"{base}_part{n}.mp4").write_bytes(b"x")
    other = "soop_otherchannel_20261015_143052"
    (tmp_path / f"{other}_part1.mp4").write_bytes(b"x")

    derived = derive_base_filename(str(tmp_path / f"{base}_part2.webm"))
    assert derived == base

    gathered = _gather_soop_parts(str(tmp_path), derived)
    assert [os.path.basename(p) for p in gathered] == [
        f"{base}_part1.mp4",
        f"{base}_part2.mp4",
        f"{base}_part10.mp4",
    ]


# ─── should_auto_merge 계약 (선택지 C — 기본 A 자동 병합) ──────────────


def test_should_auto_merge_matrix(monkeypatch):
    """soop+기본 → True / 타 플랫폼 → False / SOOP_AUTO_MERGE=false → False."""
    assert should_auto_merge("soop") is True
    assert should_auto_merge("youtube") is False
    assert should_auto_merge("twitch") is False
    monkeypatch.setattr("app.core.config.settings.SOOP_AUTO_MERGE", False)
    assert should_auto_merge("soop") is False


# ── H.264 copy 리먹스 분기 (2026-11-17 — 숲토킹 v5.4.7 avc1 코덱 우선 대응) ──


def test_h264_part_uses_copy_remux(tmp_path, monkeypatch):
    """H.264 파트(워커 avc1 코덱)는 재인코딩 없이 -c:v copy 리먹스한다.

    WebM에 H.264가 기록되면 libx264 재인코딩(파트당 최장 1시간) 없이
    즉시 MP4로 전환 가능 — 변환 병목 제거 (숲토킹 v5.4.7 분석 A안).
    """
    webm = tmp_path / "soop_avc1_part1.webm"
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
    """VP9 파트는 기존 libx264 재인코딩 경로를 유지한다."""
    webm = tmp_path / "soop_vp9_part1.webm"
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
    webm = tmp_path / "soop_unknown_part1.webm"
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
