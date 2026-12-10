"""
VOD 다운로더 및 Worker Monitor 테스트.

app/services/vod_downloader.py, app/worker/worker_monitor.py를 검증합니다.
Run: pytest tests/test_vod_downloader.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestDetectPlatform:
    """URL에서 플랫폼 감지"""

    def test_youtube_dot_com(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://www.youtube.com/watch?v=test") == "youtube"

    def test_youtu_be(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://youtu.be/test123") == "youtube"

    def test_tiktok(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://www.tiktok.com/@user/video/123") == "tiktok"

    def test_kick(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://kick.com/streamer") == "kick"

    def test_soop_new_domain_play_vod(self):
        """SOOP 신규 도메인(play.sooplive.com/{채널}/{영상번호}) → soop (D-6).

        2026-11-17 사용자 보고: 강제 시작에 이 URL을 넣으면 chzzk로
        잘못 라우팅되어 'forbidden characters' 오류가 발생했다.
        """
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://play.sooplive.com/qkrgkdms01/298646381") == "soop"

    def test_soop_new_domain_bare(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://www.sooplive.com/qkrgkdms01") == "soop"

    def test_soop_legacy_domain_still_works(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://vod.sooplive.co.kr/123456") == "soop"
        assert _detect_platform("https://play.sooplive.co.kr/qkrgkdms01") == "soop"

    def test_sooplive(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://www.sooplive.co.kr/vod/123") == "soop"

    def test_afreecatv(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://play.afreecatv.com/user/vod") == "soop"

    def test_unknown_defaults_to_youtube(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://example.com/video") == "youtube"

    def test_empty_url_defaults_to_youtube(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("") == "youtube"


class TestBuildVodCommand:
    """플랫폼별 VOD 다운로드 커맨드 조립"""

    def test_soop_command(self):
        from app.services.vod_downloader import _build_vod_command

        with patch("app.services.vod_downloader.settings.YTDLP_PATH", "yt-dlp"):
            cmd = _build_vod_command(
                "https://www.sooplive.co.kr/vod/123",
                "/output",
                "soop",
            )
        assert cmd[0] == "yt-dlp"
        assert "--no-playlist" in cmd
        assert "--newline" in cmd
        # --newline 추가로 인덱스 1 증가: 경로는 -o 다음 원소
        assert "/output" in str(cmd)

    def test_tiktok_command(self):
        from app.services.vod_downloader import _build_vod_command

        with patch("app.services.vod_downloader.settings.YTDLP_PATH", "yt-dlp"):
            cmd = _build_vod_command(
                "https://www.tiktok.com/@user/video/123",
                "/output",
                "tiktok",
            )
        assert cmd[0] == "yt-dlp"
        assert "--no-playlist" in cmd
        assert "--newline" in cmd
        assert "TikTok" in str(cmd)

    def test_kick_command(self):
        from app.services.vod_downloader import _build_vod_command

        with patch("app.services.vod_downloader.settings.YTDLP_PATH", "yt-dlp"):
            cmd = _build_vod_command(
                "https://kick.com/video/123",
                "/output",
                "kick",
            )
        assert cmd[0] == "yt-dlp"
        assert "--no-playlist" in cmd
        assert "--newline" in cmd
        assert "Kick" in str(cmd)

    def test_youtube_command_contains_format_flags(self):
        from app.services.vod_downloader import _build_vod_command

        with patch("app.services.vod_downloader.settings.YTDLP_PATH", "yt-dlp"):
            cmd = _build_vod_command(
                "https://www.youtube.com/watch?v=test",
                "/output",
                "youtube",
            )
        assert cmd[0] == "yt-dlp"
        assert "--no-playlist" in cmd
        assert "-f" in cmd
        assert any("bestvideo" in arg for arg in cmd)
        assert "--merge-output-format" in cmd
        assert "mp4" in cmd


class TestVodDownloaderTask:
    """download_vod_task 통합"""

    @pytest.mark.asyncio
    async def test_download_vod_success(self):
        """다운로드 성공 — Popen 호출 + 진행률 기록 + 텔레그램 완료 알림."""
        from app.services.vod_downloader import download_vod_task

        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.returncode = 0
        mock_proc.stderr = iter(["[download] 100% of 50.00MiB in 00:40"])
        mock_proc.stdout = iter([])
        mock_proc.poll.return_value = 0
        mock_proc.wait.return_value = 0

        with (
            patch("app.services.vod_downloader._detect_platform", return_value="youtube"),
            patch("app.services.vod_downloader._build_vod_command", return_value=["yt-dlp", "url"]),
            patch(
                "app.services.vod_downloader.subprocess.Popen", return_value=mock_proc
            ) as mock_popen,
            patch("app.services.vod_progress.update_download_progress_sync") as mock_progress,
            patch("app.services.vod_downloader.send_telegram_message", new=AsyncMock()),
        ):
            await download_vod_task("https://youtube.com/watch?v=test")

        mock_popen.assert_called_once()
        # 다운로드 시작 + 완료 최소 2회 진행률 기록
        assert mock_progress.call_count >= 2
        # 마지막 호출은 completed 상태
        last_call = mock_progress.call_args
        assert last_call.kwargs.get("status") == "completed"


# ── 스트리밍 러너 계약 (Task 2, 대시보드 리디자인) ────────────────────────


class _FakeProc:
    """Popen 대역 — 합성 stderr/stdout 라인을 흘려보낸다."""

    def __init__(self, stderr_lines, returncode=0, stdout_lines=None):
        self.stderr = iter(stderr_lines)
        self.stdout = iter(stdout_lines or [])
        self.returncode = returncode

    def wait(self):
        return self.returncode

    def poll(self):
        return self.returncode


_PROGRESS_LINE = "[download]  45.2% of ~100.00MiB at 2.50MiB/s ETA 00:15"
_MERGER_LINE = '[Merger] Merging formats into "x.mp4"'


class _ProgressSpy:
    """진행률 기록 함수 대역 — 기록과 하트비트를 수집한다."""

    def __init__(self):
        self.writes = []
        self.touches = []

    def record(self, **kwargs):
        self.writes.append(kwargs)

    def touch(self, url):
        self.touches.append(url)
        return True


@pytest.fixture
def fake_popen(monkeypatch):
    """subprocess.Popen 대역 — 진행 라인 + [Merger] 라인을 출력하는 가짜 프로세스."""
    proc = _FakeProc([_PROGRESS_LINE, _MERGER_LINE])
    monkeypatch.setattr("app.services.vod_downloader.subprocess.Popen", lambda cmd, **kwargs: proc)
    return proc


@pytest.fixture
def fake_progress(fake_popen, monkeypatch):
    """진행률 기록 함수를 수집 스파이로 대체 (실 Redis 없이 상태 전이 검증)."""
    spy = _ProgressSpy()
    monkeypatch.setattr("app.services.vod_progress.update_download_progress_sync", spy.record)
    monkeypatch.setattr("app.services.vod_progress.touch_download_progress", spy.touch)
    return spy


def test_runner_parses_stdout_progress_lines(monkeypatch):
    """yt-dlp는 [download]/[Merger] 진행 라인을 STDOUT에 쓴다 (D-5 실측).

    stderr가 비어 있어도 stdout 라인만으로 downloading→merging→completed가
    기록되어야 한다 — 2026-11-13 배포 실측에서 stdout 미파싱으로 percent가
    0.0에 머물던 결함의 회귀 감시.
    """
    from app.services.vod_downloader import run_ytdlp_with_progress

    spy = _ProgressSpy()
    monkeypatch.setattr("app.services.vod_progress.update_download_progress_sync", spy.record)
    monkeypatch.setattr("app.services.vod_progress.touch_download_progress", spy.touch)
    proc = _FakeProc([], returncode=0, stdout_lines=[_PROGRESS_LINE, _MERGER_LINE])
    monkeypatch.setattr("app.services.vod_downloader.subprocess.Popen", lambda cmd, **kwargs: proc)
    rc = run_ytdlp_with_progress("u", "/tmp", "youtube")
    assert rc == 0
    states = [w["status"] for w in spy.writes]
    assert states == ["downloading", "downloading", "merging", "completed"]
    assert spy.writes[1]["percent"] == 45.2


@pytest.fixture
def fake_progress_broken(fake_popen, monkeypatch):
    """Redis 기록 함수가 예외를 던지는 대체 — 러너의 예외 흡수를 검증한다."""

    def _boom(**kwargs):
        raise Exception("redis down")

    def _boom_touch(url):
        raise Exception("redis down")

    monkeypatch.setattr("app.services.vod_progress.update_download_progress_sync", _boom)
    monkeypatch.setattr("app.services.vod_progress.touch_download_progress", _boom_touch)


@pytest.fixture
def fake_runner(monkeypatch):
    """run_ytdlp_with_progress 대역 — Celery 태스크의 runner 호출 인자를 수집한다."""

    class _RunnerSpy:
        def __init__(self):
            self.calls = []

        def __call__(self, url, output_dir, platform):
            self.calls.append((url, output_dir, platform))
            return 0

    spy = _RunnerSpy()
    monkeypatch.setattr("app.services.vod_downloader.run_ytdlp_with_progress", spy)
    monkeypatch.setattr("app.worker.tasks._sync_send_telegram", lambda msg: None)
    return spy


def test_runner_records_downloading_merging_completed(fake_progress):
    from app.services.vod_downloader import run_ytdlp_with_progress

    rc = run_ytdlp_with_progress("u", "/tmp", "youtube")
    assert rc == 0
    states = [s["status"] for s in fake_progress.writes]
    assert states == ["downloading", "downloading", "merging", "completed"]


def test_runner_survives_redis_error(fake_progress_broken):
    from app.services.vod_downloader import run_ytdlp_with_progress

    rc = run_ytdlp_with_progress("u", "/tmp", "youtube")
    assert rc == 0  # Redis 예외가 전파되지 않음


def test_celery_task_uses_runner_once(monkeypatch, fake_runner):
    from app.core.config import settings
    from app.worker.tasks import download_vod_celery_task

    download_vod_celery_task("u")
    assert fake_runner.calls == [("u", settings.OUTPUT_DIR, "youtube")]


def test_heartbeat_thread_covers_silent_merge(fake_progress, monkeypatch):
    """[Merger] 이후 라인이 하나도 도착하지 않는 병합 구간에서도 하트비트가 TTL을 연장한다.

    결정적 시계 스텁: threading을 대역으로 바꿔 wait(15) 틱을 스크립트로 통제한다
    (실 스레드/실 대기 없음). 스레드 본문을 동기 구동해 틱마다 touch를 검증한다.
    """
    from types import SimpleNamespace

    from app.services.vod_downloader import run_ytdlp_with_progress

    created_threads = []
    created_events = []

    class _FakeThread:
        def __init__(self, target=None, daemon=False):
            self.target = target
            self.daemon = daemon
            self.started = False
            created_threads.append(self)

        def start(self):
            self.started = True

        def join(self, timeout=None):
            pass

    class _ScriptedEvent:
        """set() 통지를 기록하고, wait(15)는 스크립트대로 tick→tick→정지를 반환."""

        def __init__(self):
            self.set_called = False
            self.script = iter([False, False, True])
            created_events.append(self)

        def set(self):
            self.set_called = True

        def wait(self, timeout=None):
            try:
                return next(self.script)
            except StopIteration:
                return True

    monkeypatch.setattr(
        "app.services.vod_downloader.threading",
        SimpleNamespace(Thread=_FakeThread, Event=_ScriptedEvent),
    )

    rc = run_ytdlp_with_progress("u", "/tmp", "youtube")

    assert rc == 0
    # 데몬 하트비트 스레드가 생성·시작되었다
    beats = [t for t in created_threads if t.daemon and t.target.__name__ == "_heartbeat_loop"]
    assert len(beats) == 1 and beats[0].started
    # [Merger] 이후 라인 0개 — 그럼에도 틱마다 touch가 불린다 (스레드 본문 동기 구동)
    beats[0].target()
    assert fake_progress.touches == ["u", "u"]
    # proc 종료 후 스레드 정지 통지
    assert created_events[0].set_called
    # 라인 기반 즉시 기록은 그대로 유지된다
    states = [w["status"] for w in fake_progress.writes]
    assert states == ["downloading", "downloading", "merging", "completed"]


class TestChzzkVodSupport:
    """치지직 VOD 지원 (2026-11-21 — VOD 다운로드 불가 원인 RC2 수정)."""

    def test_detect_chzzk_video_url(self):
        from app.services.vod_downloader import _detect_platform

        assert _detect_platform("https://chzzk.naver.com/video/abc-123") == "chzzk"

    def test_chzzk_command_uses_wrapper(self):
        """chzzk는 MPD 우회 래퍼로 실행한다(쿠키 주입은 래퍼 내부 처리)."""
        import sys

        from app.services import vod_downloader as vd

        cmd = vd._build_vod_command("https://chzzk.naver.com/video/abc", "/out", "chzzk")

        assert cmd[0] == sys.executable
        # 래퍼 경로는 실제로 존재해야 한다 — 2026-11-21 2편 실패(/app/app/scripts/) 회귀 방지
        assert os.path.isfile(cmd[1]), f"래퍼 파일 부재: {cmd[1]}"
        assert cmd[cmd.index("-o") + 1].startswith(os.path.join("/out", ""))
        assert cmd[-1] == "https://chzzk.naver.com/video/abc"
        assert "--add-headers" not in cmd

    def test_chzzk_command_without_cookies_runs_bare(self):
        """(래퍼 전환 후) 쿠키 헤더 인자는 더 이상 cmd에 없다."""
        from app.services import vod_downloader as vd

        cmd = vd._build_vod_command("https://chzzk.naver.com/video/abc", "/out", "chzzk")

        assert "--add-headers" not in cmd
        assert cmd[-1] == "https://chzzk.naver.com/video/abc"


class TestVodUrlValidation:
    """VOD URL 신뢰경계 검증 (검수 C1 — 옵션 주입 차단)."""

    def test_rejects_option_like_url(self):
        from pydantic import ValidationError

        from app.api.schemas import VodDownloadRequest

        with pytest.raises(ValidationError):
            VodDownloadRequest(url="--exec=calc")

    def test_rejects_non_http_scheme(self):
        from pydantic import ValidationError

        from app.api.schemas import VodDownloadRequest

        with pytest.raises(ValidationError):
            VodDownloadRequest(url="ftp://example.com/x")

    def test_accepts_chzzk_vod_url(self):
        from app.api.schemas import VodDownloadRequest

        assert VodDownloadRequest(url="https://chzzk.naver.com/video/abc-123").url.startswith(
            "https://"
        )


MPD_FIXTURE = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
  <Period>
    <AdaptationSet contentType="video">
      <Representation id="PD_1080P" bandwidth="8175000" width="1920" height="1080"
        mimeType="video/mp4" codecs="avc1.640028,mp4a.40.2">
        <BaseURL>https://vod.example.net/full_1080.mp4?sig=1</BaseURL>
        <SegmentList timescale="48000">
          <Initialization range="0-8314"/>
          <SegmentURL mediaRange="8315-74059"/>
        </SegmentList>
      </Representation>
      <Representation id="PD_720P" bandwidth="4175000" width="1280" height="720"
        mimeType="video/mp4" codecs="avc1.640028,mp4a.40.2">
        <BaseURL>https://vod.example.net/full_720.mp4?sig=1</BaseURL>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio">
      <Representation id="AUD" bandwidth="128000" mimeType="audio/mp4" codecs="mp4a.40.2">
        <BaseURL>https://vod.example.net/audio.mp4</BaseURL>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="video">
      <Representation id="TS1" mimeType="video/mp2t" codecs="avc1">
        <BaseURL>https://vod.example.net/stream.ts</BaseURL>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""


class TestChzzkMpdFormats:
    """치지직 MPD → 포맷 승격 래퍼 로직 (yt-dlp MPD 파서 우회 — 2026-11-21)."""

    def test_mp4_representations_promoted_with_baseurl(self):
        import xml.etree.ElementTree as ET

        from scripts.chzzk_vod_ytdlp import formats_from_mpd

        fmts = formats_from_mpd(ET.fromstring(MPD_FIXTURE))
        urls = {f["url"] for f in fmts}
        assert "https://vod.example.net/full_1080.mp4?sig=1" in urls
        assert "https://vod.example.net/full_720.mp4?sig=1" in urls
        assert len(fmts) == 2

    def test_non_video_mp4_excluded(self):
        import xml.etree.ElementTree as ET

        from scripts.chzzk_vod_ytdlp import formats_from_mpd

        fmts = formats_from_mpd(ET.fromstring(MPD_FIXTURE))
        assert all(f["ext"] == "mp4" for f in fmts)
        assert not any("audio.mp4" in f["url"] or ".ts" in f["url"] for f in fmts)

    def test_height_and_codecs_parsed(self):
        import xml.etree.ElementTree as ET

        from scripts.chzzk_vod_ytdlp import formats_from_mpd

        best = max(formats_from_mpd(ET.fromstring(MPD_FIXTURE)), key=lambda f: f["height"])
        assert best["height"] == 1080
        assert best["width"] == 1920
        assert best["vcodec"] == "avc1.640028"
        assert best["acodec"] == "mp4a.40.2"

    def test_rep_without_baseurl_skipped(self):
        import xml.etree.ElementTree as ET

        from scripts.chzzk_vod_ytdlp import formats_from_mpd

        doc = ET.fromstring(
            MPD_FIXTURE.replace("<BaseURL>https://vod.example.net/full_720.mp4?sig=1</BaseURL>", "")
        )
        urls = {f["url"] for f in formats_from_mpd(doc)}
        assert urls == {"https://vod.example.net/full_1080.mp4?sig=1"}
