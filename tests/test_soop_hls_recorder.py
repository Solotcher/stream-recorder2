"""soop_hls_recorder 순수 파싱/선택 로직 회귀 테스트 (네트워크 불필요)."""

import pytest

from scripts.soop_hls_recorder import parse_master_levels, pick_best_level

# 2026-12-11 tor 발급 실측에서 받은 실제 마스터 형식(original 1440p 방송)
FULL_MASTER = """#EXTM3U
#EXT-X-STREAM-INF:NAME=original,BANDWIDTH=16000000,RESOLUTION=2560x1440
2560x1440/299228811-common-original-hls.m3u8
#EXT-X-STREAM-INF:NAME=hd8k,BANDWIDTH=3110400,RESOLUTION=1920x1080
1920x1080/299228811-common-hd8k-hls.m3u8
#EXT-X-STREAM-INF:NAME=hd4k,BANDWIDTH=1382400,RESOLUTION=1280x720
1280x720/299228811-common-hd4k-hls.m3u8
#EXT-X-STREAM-INF:NAME=hd,BANDWIDTH=777600,RESOLUTION=960x540
960x540/299228811-common-hd-hls.m3u8
#EXT-X-STREAM-INF:NAME=sd,BANDWIDTH=345600,RESOLUTION=640x360
640x360/299228811-common-sd-hls.m3u8
"""

# 한국 IP 직접 발급 실측 형식(hd/sd만 내려옴)
KR_MASTER = """#EXTM3U
#EXT-X-STREAM-INF:NAME=hd,BANDWIDTH=777600,RESOLUTION=960x540
auth_playlist.m3u8?aid=token-a
#EXT-X-STREAM-INF:NAME=sd,BANDWIDTH=345600,RESOLUTION=640x360
auth_playlist.m3u8?aid=token-b
"""


def test_parse_master_levels_all_levels():
    levels = parse_master_levels(FULL_MASTER)
    assert [level["name"] for level in levels] == ["original", "hd8k", "hd4k", "hd", "sd"]
    assert levels[0]["width"] == 2560
    assert levels[0]["height"] == 1440
    assert levels[0]["url"] == "2560x1440/299228811-common-original-hls.m3u8"


def test_parse_master_levels_preserves_aid_query_in_level_url():
    levels = parse_master_levels(KR_MASTER)
    assert levels[0]["url"] == "auth_playlist.m3u8?aid=token-a"


def test_pick_best_level_prefers_original():
    assert pick_best_level(parse_master_levels(FULL_MASTER))["name"] == "original"


def test_pick_best_level_returns_hd_only_broadcast():
    best = pick_best_level(parse_master_levels(KR_MASTER))
    assert best["name"] == "hd"
    assert best["height"] == 540
    assert best["height"] < 1080  # 프록시 재발급 트리거 조건


def test_parse_master_levels_empty():
    assert parse_master_levels("") == []
    assert pick_best_level([]) is None


# ── 티켓 D — 공개 결과 서명 URL 비노출·화질/기준 URL 쌍·취소 정리 ────────────


def test_cli_does_not_print_signed_url():
    """CLI 공개 출력에는 서명(aid 토큰) URL이 노출되지 않는다.

    한국 IP 발급 마스터는 레벨 URL 자체에 aid 토큰이 붙는다(KR_MASTER) —
    공개 경계에서 토큰을 제거한 기준 URL과 채택 화질의 쌍만 남긴다.
    """
    from scripts.soop_hls_recorder import public_stream_result

    signed = {
        "bno": "299228811",
        "name": "hd",
        "width": 960,
        "height": 540,
        "url": "https://cdn.example/live/auth_playlist.m3u8?aid=token-a",
        "issued_via": "direct-fallback",
        "output_path": "/app/output/x.ts",
        "bytes": 1234,
    }
    import json as jsonlib

    printed = jsonlib.dumps(public_stream_result(signed), ensure_ascii=False)
    assert "token-a" not in printed, "서명 토큰이 공개 출력에 노출된다"
    assert "aid=" not in printed, "서명 파라미터가 공개 출력에 노출된다"
    public = jsonlib.loads(printed)
    assert public["name"] == "hd" and public["height"] == 540
    # 채택 화질과 기준 URL은 한 쌍으로 유지된다
    assert public["base_url"] == "https://cdn.example/live/auth_playlist.m3u8"


def test_selected_variant_uses_its_own_base_url():
    """채택 레벨의 URL은 그 레벨 자신의 기준 경로로 해석된다(타 레벨 혼용 금지)."""
    from scripts.soop_hls_recorder import compose_variant_url

    view_url = "https://cdn.example/live/299228811-common-master-hls.m3u8"
    levels = parse_master_levels(FULL_MASTER)
    best = pick_best_level(levels)
    resolved = compose_variant_url(view_url, best["url"])
    assert resolved == ("https://cdn.example/live/2560x1440/299228811-common-original-hls.m3u8")
    # original 레벨의 고유 경로를 정확히 가리킨다 — hd(960x540) 경로 아님
    assert "2560x1440/299228811-common-original-hls" in resolved
    assert "960x540" not in resolved


@pytest.mark.asyncio
async def test_cancel_preserves_partial_source(tmp_path, monkeypatch):
    """취소 시 자식 ffmpeg를 정리하고 부분 파일을 보존한다."""
    import asyncio

    from scripts.soop_hls_recorder import record_hls

    output_path = str(tmp_path / "partial.ts")
    with open(output_path, "wb") as f:
        f.write(b"partial-ts-bytes")  # 취소 시점까지 기록된 부분 데이터

    info = {
        "bno": "1",
        "name": "hd",
        "width": 960,
        "height": 540,
        "url": "https://cdn.example/live/auth_playlist.m3u8?aid=token-a",
        "issued_via": "direct",
    }

    class _FakeProcess:
        def __init__(self):
            self.killed = False
            self.returncode = None

        async def communicate(self):
            await asyncio.Event().wait()  # 취소될 때까지 대기

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            return self.returncode

    fake = _FakeProcess()

    async def fake_exec(*args, **kwargs):
        return fake

    monkeypatch.setattr("scripts.soop_hls_recorder.resolve_recording_stream", _async_return(info))
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    task = asyncio.get_event_loop().create_task(record_hls("bj_d", output_path, 3600.0))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake.killed, "취소 시 자식 프로세스가 정리되어야 한다"
    with open(output_path, "rb") as f:
        assert f.read() == b"partial-ts-bytes", "부분 파일이 보존되어야 한다"


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value

    return _inner


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [True, False])
async def test_short_hls_session_budget(tmp_path, monkeypatch, change):
    from pathlib import Path

    from scripts import soop_hls_recorder as h

    delays, paths = [], []

    async def resolve(*args):
        return {"bno": "2" if change and paths else "1", "url": "https://example.invalid/live"}

    async def capture(info, path, seconds):
        assert path not in paths
        paths.append(path)
        Path(path).write_bytes(b"clip")
        return 0, b""

    async def pause(delay):
        delays.append(delay)

    monkeypatch.setattr(h, "resolve_recording_stream", resolve)
    monkeypatch.setattr(h, "_capture", capture)
    monkeypatch.setattr(h, "_duration", lambda path: 3.0)
    monkeypatch.setattr(h, "_ended", _async_return(False))
    monkeypatch.setattr(h.asyncio, "sleep", pause)
    output = tmp_path / "live.ts"
    output.write_bytes(b"original")
    result = await h.record_hls("test", str(output), 36)
    assert output.read_bytes() == b"original"
    assert delays == ([1] if change else [1, 2, 4])
    assert len(paths) == (1 if change else 4)
    assert result["status"] == "partial" and result["parts"] == paths


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,status", [(b"HTTP error 403", "partial"), (b"#EXT-X-ENDLIST", "ended")]
)
async def test_terminal_signal_no_retry(monkeypatch, tmp_path, error, status):
    monkeypatch.setattr(
        "scripts.media_integrity._inspect", lambda p: {"state": "ok", "audio": True}
    )
    from pathlib import Path

    from scripts import soop_hls_recorder as h

    calls = []

    async def capture(info, path, seconds):
        calls.append(path)
        Path(path).write_bytes(b"part")
        return 0, error

    monkeypatch.setattr(h, "_capture", capture)
    monkeypatch.setattr(h, "_duration", lambda path: 3)
    monkeypatch.setattr(h, "resolve_recording_stream", _async_return({"bno": "1"}))
    result = await h.record_hls("x", str(tmp_path / "test.ts"), 36)
    assert len(calls) == 1 and result["status"] == status
