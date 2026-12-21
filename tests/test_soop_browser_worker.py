"""SOOP 브라우저 워커 계약 검증 (동시성·타임아웃·WebM·분할·병합 정책)."""

import ast
import asyncio
import json
import os
import re
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from scripts.soop_browser_worker import (
    CAPTURE_JS,
    CHROMIUM_LAUNCH_ARGS,
    REQUEST_QUEUE,
    RESULT_QUEUE,
    SOOP_CHANNEL_URL,
    ByteCounter,
    SoopBrowserWorker,
    build_part_base_name,
    build_part_filename,
    build_part_path,
    mb_to_bytes,
    parse_request,
)

# ── ended 회복 + 쿠키 주입 (2026-11-17 — D-7 광고 종료 오판 + 19+ 성인 인증) ──


def test_ended_listener_does_not_end_session_immediately():
    """D-7: SOOP 광고→본방송 전환도 ended 이벤트로 발화된다(실측) — ended
    리스너의 즉시 notifyEnded는 광고까지만 녹화되는 원인이므로 금지한다.
    ended는 performDraw의 회복 창(다른 비디오 전환/재개, 750프레임)으로
    흘려보내고 회복 실패 시에만 video_unavailable로 마감한다."""
    assert "notifyEnded('ended')" not in CAPTURE_JS
    assert "video_unavailable" in CAPTURE_JS  # 회복 실패 마감 경로 존재


def test_build_playwright_cookies_dual_domain():
    from scripts.soop_browser_worker import build_playwright_cookies

    cookies = build_playwright_cookies({"AuthTicket": "v1", "AdultCheckedPass": "v2"})
    assert len(cookies) == 4  # 2쿠키 × 2도메인
    domains = {c["domain"] for c in cookies}
    assert domains == {".sooplive.co.kr", ".sooplive.com"}
    assert all(c["path"] == "/" for c in cookies)


def test_build_playwright_cookies_empty_returns_empty():
    from scripts.soop_browser_worker import build_playwright_cookies

    assert build_playwright_cookies(None) == []
    assert build_playwright_cookies({}) == []


def test_parse_request_passes_cookies_through():
    msg = {
        "platform": "soop",
        "id": "bj",
        "output_dir": "/o",
        "duration_seconds": 60,
        "cookies": [{"name": "A", "value": "v", "domain": ".sooplive.co.kr", "path": "/"}],
    }
    parsed = parse_request(json.dumps(msg))
    assert parsed is not None
    assert parsed["cookies"] == msg["cookies"]


def test_parse_request_tolerates_missing_cookies():
    msg = {"platform": "soop", "id": "bj", "output_dir": "/o", "duration_seconds": 60}
    parsed = parse_request(json.dumps(msg))
    assert parsed is not None
    assert parsed.get("cookies") in (None, [])


# ── D-8 전환 회복 (트랙 제거 오류 → 파트 교체 후 재개) ──────────────────────


def _make_session(tmp_path):
    import asyncio as asyncio_mod

    from scripts.soop_browser_worker import _RecordingSession

    (tmp_path / "output").mkdir(parents=True, exist_ok=True)
    session = _RecordingSession(
        bj_id="probe",
        output_dir=str(tmp_path / "output"),
        duration_seconds=3600,
        split_size_mb=500,
        base_name="soop_probe_20261117",
        counter=ByteCounter(mb_to_bytes(500)),
    )
    part = tmp_path / "output" / "soop_probe_part1.webm"
    part.write_bytes(b"x" * 100)
    # 세션이 파일 핸들을 소유하는 실제 녹화 흐름 재현 — SIM115 예외는 의도적
    session.current_file = open(part, "ab")  # noqa: SIM115
    session.current_path = str(part)
    session.page = object()  # evaluate는 스텁되므로 실제 페이지 불필요
    session.stop_lock = asyncio_mod.Lock()
    session.done = asyncio_mod.Event()
    session.parts = []
    session.part_number = 1
    return session


@pytest.mark.asyncio
async def test_track_removal_error_triggers_recovery_not_end(tmp_path, monkeypatch):
    """D-8: 트랙 제거 오류는 세션 종료가 아니라 회복을 트리거한다."""
    session = _make_session(tmp_path)
    worker = SoopBrowserWorker()
    called = {"recovery": 0}

    async def fake_recover(s):
        called["recovery"] += 1

    monkeypatch.setattr(worker, "_recover_media_transition", fake_recover)
    await worker._on_error(session, "MediaRecorder 오류: Tracks in MediaStream were removed")
    await asyncio.sleep(0.05)  # create_task 실행 양보

    assert session.end_reason is None  # 세션 유지
    assert called["recovery"] == 1


@pytest.mark.asyncio
async def test_other_error_still_ends_session(tmp_path):
    session = _make_session(tmp_path)
    worker = SoopBrowserWorker()
    await worker._on_error(session, "캡처 오류: 기타 오류")
    assert session.end_reason == "error"


@pytest.mark.asyncio
async def test_recovery_rotates_part_and_resumes(tmp_path, monkeypatch):
    session = _make_session(tmp_path)
    worker = SoopBrowserWorker()
    worker.MEDIA_TRANSITION_WAIT_SECONDS = 2

    evals = []

    async def fake_evaluate(page, js, timeout):
        evals.append(js)
        if "videoPlaying" in js:
            return True  # 즉시 재개 신호
        return {"stopped": True}

    monkeypatch.setattr(worker, "_evaluate_guarded", fake_evaluate)
    begin_calls = []

    async def fake_begin(s, js):
        begin_calls.append(js)

    monkeypatch.setattr(worker, "_begin_part", fake_begin)

    await worker._recover_media_transition(session)

    assert session.current_file is None  # 파트 마감됨
    assert session.part_number == 2
    assert begin_calls == ["() => window.__SOOP_RECORDER__.startNextPart()"]
    assert any("videoPlaying" in js for js in evals)


@pytest.mark.asyncio
async def test_recovery_timeout_ends_session(tmp_path, monkeypatch):
    session = _make_session(tmp_path)
    worker = SoopBrowserWorker()
    worker.MEDIA_TRANSITION_WAIT_SECONDS = 0.2

    async def fake_evaluate(page, js, timeout):
        return False  # 재개 신호 없음

    monkeypatch.setattr(worker, "_evaluate_guarded", fake_evaluate)
    await worker._recover_media_transition(session)

    assert session.end_reason == "ended"
    assert session.error_message == "전환 후 방송 신호 없음"


# ─── 원본 Step 1 테스트 (계획서 그대로) ─────────────────────────────


def test_max_tabs_enforced():
    worker = SoopBrowserWorker(max_tabs=4)
    for i in range(4):
        worker._active_tabs.add(f"bj_{i}")
    assert worker._can_start_new() is False


def test_timeout_on_no_response():
    """브라우저에서 60초 내 응답이 없으면 타임아웃 예외."""
    worker = SoopBrowserWorker(max_tabs=4)
    assert worker.RESPONSE_TIMEOUT_SECONDS == 60


def test_webm_extension():
    """출력 파일은 반드시 .webm 확장자."""
    worker = SoopBrowserWorker(max_tabs=4)
    assert worker.get_output_extension() == ".webm"


def test_default_split_size_500mb():
    """분할 크기 기본값은 500MB (SOOPtalking 원본 방식)."""
    worker = SoopBrowserWorker(max_tabs=4)
    assert worker.get_split_size_mb() == 500


def test_start_recording_returns_list_of_parts():
    """녹화 결과는 파트 경로 목록(분할 시 복수)을 반환한다."""
    worker = SoopBrowserWorker(max_tabs=4)
    assert hasattr(worker, "_completed_parts")


def test_auto_merge_default_true():
    """기본 동작은 자동 병합 (선택지 A)."""
    from app.core.config import Settings

    s = Settings(_env_file=None)
    assert s.SOOP_AUTO_MERGE is True
    assert s.SOOP_SPLIT_SIZE_MB == 500


# ─── Ruling 12(a): 메시지 파싱 계약 (순수 함수) ──────────────────────


def test_parse_request_valid_message():
    """정상 요청은 정규화된 dict로 반환된다 (필수 키 전부)."""
    raw = json.dumps(
        {
            "platform": "soop",
            "id": "test123",
            "output_dir": "/data/output",
            "duration_seconds": 3600,
        }
    )
    assert parse_request(raw) == {
        "bj_id": "test123",
        "output_dir": "/data/output",
        "duration_seconds": 3600.0,
        "split_size_mb": None,
        "cookies": None,
        "recording_id": None,
    }


def test_parse_request_accepts_bytes():
    """Redis BLPOP은 bytes로 반환하므로 bytes 입력도 파싱되어야 한다."""
    raw = json.dumps(
        {"platform": "soop", "id": "test123", "output_dir": "/out", "duration_seconds": 60}
    ).encode("utf-8")
    assert parse_request(raw)["bj_id"] == "test123"


def test_parse_request_invalid_messages_return_none():
    """불량 메시지(잘못된 JSON/dict 아님/키 누락/값 타입 오류)는 None."""
    assert parse_request("{잘못된 json") is None
    assert parse_request("") is None
    assert parse_request("[1, 2, 3]") is None  # dict가 아님
    base = {"platform": "soop", "id": "test123", "output_dir": "/out", "duration_seconds": 60}
    for broken in (
        {k: v for k, v in base.items() if k != "id"},  # id 누락
        {k: v for k, v in base.items() if k != "output_dir"},  # output_dir 누락
        {k: v for k, v in base.items() if k != "duration_seconds"},  # duration 누락
        {**base, "duration_seconds": 0},  # 비양수
        {**base, "duration_seconds": "abc"},  # 비숫자
        {**base, "duration_seconds": True},  # bool은 거부
        {**base, "id": ""},  # 빈 id
        {**base, "output_dir": 123},  # output_dir 비문자열
    ):
        assert parse_request(json.dumps(broken)) is None


def test_parse_request_platform_mismatch_returns_none():
    """platform이 "soop"이 아니면(또는 없으면) None."""
    base = {"id": "test123", "output_dir": "/out", "duration_seconds": 60}
    assert parse_request(json.dumps({**base, "platform": "twitch"})) is None
    assert parse_request(json.dumps(base)) is None  # platform 키 없음


def test_parse_request_split_size_passthrough():
    """split_size_mb는 선택 키 — 유효하면 전달, 불량이면 None(기본값 폴백)."""
    base = {"platform": "soop", "id": "test123", "output_dir": "/out", "duration_seconds": 60}
    assert parse_request(json.dumps({**base, "split_size_mb": 200}))["split_size_mb"] == 200
    assert parse_request(json.dumps({**base, "split_size_mb": "bad"}))["split_size_mb"] is None


# ─── Ruling 12(b): 파트명 계약 (병합 파이프라인 호환 — load-bearing) ─


def test_part_base_name_matches_ruling3_format():
    """base는 soop_<bj_id>_<YYYYMMDD_HHMMSS> — Ruling 3 예시 그대로."""
    base = build_part_base_name("test123", datetime(2026, 10, 15, 14, 30, 52))
    assert base == "soop_test123_20261015_143052"


def test_part_filename_is_base_part_n_webm():
    """파트명은 <base>_part<N>.webm — 분할 안 된 1파일 녹화도 _part1 접미(T7 균일성)."""
    base = "soop_test123_20261015_143052"
    assert build_part_filename(base, 1) == "soop_test123_20261015_143052_part1.webm"


def test_part_number_increments_with_base_fixed():
    """분할 시 part 번호만 증가하고 base(타임스탬프)는 세션 내 고정."""
    base = build_part_base_name("test123", datetime(2026, 10, 15, 14, 30, 52))
    names = [build_part_filename(base, n) for n in range(1, 4)]
    assert names[1] == "soop_test123_20261015_143052_part2.webm"
    assert names[2] == "soop_test123_20261015_143052_part3.webm"
    # 모든 파트가 동일 base에서 파생된다
    assert all(name.startswith("soop_test123_20261015_143052_part") for name in names)


def test_part_names_compatible_with_merger_glob(tmp_path):
    """파트명은 merger._gather_soop_parts의 `{base}_part*.*` glob과 호환 + 숫자 정렬."""
    from app.services.merger import _gather_soop_parts

    base = build_part_base_name("test123", datetime(2026, 10, 15, 14, 30, 52))
    for n in (1, 2, 10):  # 두 자리 파트 번호에서도 숫자 정렬 유지
        Path(build_part_path(str(tmp_path), base, n)).write_bytes(b"x")
    # 다른 세션 파트는 수집 대상에서 제외되어야 한다
    other = build_part_base_name("otherchannel", datetime(2026, 10, 15, 14, 30, 52))
    Path(build_part_path(str(tmp_path), other, 1)).write_bytes(b"x")

    gathered = _gather_soop_parts(str(tmp_path), base)
    assert [os.path.basename(p) for p in gathered] == [
        "soop_test123_20261015_143052_part1.webm",
        "soop_test123_20261015_143052_part2.webm",
        "soop_test123_20261015_143052_part10.webm",
    ]


def test_part_base_name_sanitizes_path_hostile_ids():
    """큐로 주입된 경로 위반 id도 파트명이 디렉터리 탈출하지 않는다."""
    base = build_part_base_name("../evil id", datetime(2026, 10, 15, 14, 30, 52))
    assert "/" not in base
    assert "\\" not in base
    assert base.startswith("soop_")


# ─── Ruling 12(c): Chromium 실행 인자 ────────────────────────────────


def test_chromium_launch_args_include_no_sandbox():
    """non-root + seccomp 필수 인자. --disable-dev-shm-usage는 불필요(shm_size 512mb)."""
    assert "--no-sandbox" in CHROMIUM_LAUNCH_ARGS
    assert "--disable-dev-shm-usage" not in CHROMIUM_LAUNCH_ARGS


def test_chromium_launch_args_include_no_user_gesture_autoplay():
    """autoplay user-gesture 요구 해제 인자 (Fix Round 2 — 컨트롤러 승인).

    headless 환경에서 SOOP 플레이어가 실 스트림을 재생하려면 필수다:
    미적용 시 페이지에 320x240 data: 플레이스홀더만 남고 실 스트림 video가
    등장하지 않아 17초 video_unavailable으로 녹화가 마감된다(라이브 실측).
    """
    assert "--autoplay-policy=no-user-gesture-required" in CHROMIUM_LAUNCH_ARGS


# ─── Ruling 12(d): 캡처 JS 이식 마커 (실브라우저 동작은 Task 8 실측) ─


def test_capture_js_contains_ported_markers():
    """SOOPtalking 원본 이식 요소들이 JS 상수에 존재해야 한다."""
    markers = (
        "MediaRecorder",
        "captureStream",
        "requestAnimationFrame",
        "isTypeSupported",
        "ondataavailable",
        "requestFrame",  # captureStream(0) 수동 프레임 (원본 v3.7.0)
        "AudioContext",  # 오디오 트랙 합성
        "__soopOnChunk",  # 청크 스트리밍 콜백 (Ruling 4)
        "__soopOnEnded",  # 방송 종료 통지 (Ruling 9)
    )
    for marker in markers:
        assert marker in CAPTURE_JS, f"CAPTURE_JS에 필수 마커 누락: {marker}"


def test_capture_js_codec_chain_priority():
    """isTypeSupported 체인은 vp9 → vp8 → 기본 순서 (Ruling 5)."""
    assert CAPTURE_JS.index("'vp9'") < CAPTURE_JS.index("'vp8'")


# ─── Fix Round 1 (D-1): JS 식별자 참조 무결성 — 미정의 호출 회귀 방지 ──

# bare-call 식별자 중 함수 정의 없이 허용되는 예외: JS 키워드, 표준/브라우저
# 내장, 그리고 new Promise((resolve, reject) => ...)의 executor 매개변수(함수값).
_JS_CALL_EXEMPT = {
    # JS 키워드
    "new",
    "if",
    "for",
    "while",
    "catch",
    "return",
    # 표준/브라우저 내장
    "AudioContext",
    "Error",
    "MediaRecorder",
    "Promise",
    "String",
    "Uint8Array",
    "btoa",
    "cancelAnimationFrame",
    "clearInterval",
    "clearTimeout",
    "requestAnimationFrame",
    "setInterval",
    "setTimeout",
    "Date",
    "Math",
    "Number",
    "parseFloat",
    "parseInt",
    "console",
    "window",
    "document",
    # Promise executor 매개변수(호출 형태로 등장: resolve() / reject())
    "resolve",
    "reject",
}


def _strip_js_comments(js: str) -> str:
    """주석 제거 — 주석 속 관용구(captureStream(0) 등)의 가짜 양성 방지.

    CAPTURE_JS에 '//'를 포함한 문자열 리터럴이 없음을 전제로 한 최소 파서다
    (URL 등이 JS 안에 들어오면 이 테스트가 코드를 가릴 수 있으므로 주석 참고).
    """
    no_block = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    return re.sub(r"//[^\n]*", "", no_block)


def test_capture_js_bare_calls_reference_defined_functions():
    """CAPTURE_JS의 bare-call 식별자는 정의된 함수여야 한다 (D-1 회귀 방지).

    Task 8 실측에서 setupCanvas()가 미정의 cleanupCanvas()를 호출해 모든
    SOOP 브라우저 녹화가 ReferenceError로 실패했다(4회 재현). 이를 잡는 최소
    기계적 검증: 주석 제거 후 점(.) 없이 직접 호출되는 식별자가 CAPTURE_JS
    내 함수 정의 또는 알려진 내장/키워드/매개변수 화이트리스트에 속하는지 검사.
    """
    body = _strip_js_comments(CAPTURE_JS)
    defined = set(re.findall(r"\b(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", body))
    calls = set(re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(", body))
    undefined = calls - defined - _JS_CALL_EXEMPT
    assert undefined == set(), f"CAPTURE_JS 미정의 식별자 호출: {sorted(undefined)}"


def test_capture_js_defines_cleanup_canvas_called_by_setup_canvas():
    """setupCanvas가 호출하는 cleanupCanvas가 함수 정의로 존재해야 한다 (D-1 직접 회귀)."""
    body = _strip_js_comments(CAPTURE_JS)
    assert re.search(r"\bfunction\s+cleanupCanvas\s*\(", body), (
        "cleanupCanvas 함수 정의 부재 — setupCanvas 재설정 정리가 다시 깨진다"
    )
    assert "cleanupCanvas();" in body  # setupCanvas 첫 줄 호출 유지


# ─── Fix Round 3 (D-4): 플레이스홀더 배제 + 죽은 비디오 회복 ────────────────


def test_capture_js_excludes_placeholder_videos():
    """findVideoElement는 data: 소스 플레이스홀더를 전 폴백 체인에서 배제한다 (D-4(a)).

    SOOP 페이지의 초기 DOM에 존재하는 320x240 data: 안내 클립을 선점하면 실
    스트림 video 생성 전에 녹화가 즉시 회수된다(라이브 실측 — 14초 0파트 마감).
    실동작은 라이브 E2E가 완증한다 — 여기선 계약 문자열을 잠근다.
    """
    body = _strip_js_comments(CAPTURE_JS)
    assert re.search(r"\bfunction\s+isPlaceholderVideo\s*\(", body), (
        "isPlaceholderVideo 함수 정의 부재 — data: 플레이스홀더 판별이 없다"
    )
    assert "data:" in body, "data: 소스 검사가 사라졌다"
    # 3개 폴백 패스 전부에서 배제 호출이 있어야 한다 (정의는 (video), 호출은 (v))
    assert body.count("isPlaceholderVideo(v)") >= 3, (
        "findVideoElement의 폴백 패스 중 data: 배제가 누락됐다"
    )


def test_capture_js_recovers_to_playing_video_on_unavailable():
    """현재 비디오 unavailable 시 재생 중 다른 비디오로 전환 회복이 있다 (D-4(c))."""
    body = _strip_js_comments(CAPTURE_JS)
    assert "죽은 비디오 감지 — 재생 중 비디오로 전환" in body, (
        "performDraw의 unavailable 회복(전환 로그)이 없다"
    )
    assert "rescue !== sourceVideo" in body, "자기 자신으로의 전환 방지 조건이 없다"
    assert "!rescue.paused" in body, "전환 대상이 재생 중(playing)임을 보장해야 한다"


# ─── Ruling 12(e): 큐 이름 상수 (Task 6와 공유 계약) ─────────────────


def test_queue_name_constants_match_ruling2():
    assert REQUEST_QUEUE == "soop_recording"
    assert RESULT_QUEUE == "soop_recording_results"


# ─── Ruling 12(f): env/메시지 오버라이드 우선순위 ────────────────────


def test_max_tabs_env_override():
    """SOOP_MAX_TABS env이 기본값(4)을 오버라이드한다."""
    with patch.dict(os.environ, {"SOOP_MAX_TABS": "2"}):
        assert SoopBrowserWorker().max_tabs == 2


def test_max_tabs_default_when_env_absent(monkeypatch):
    monkeypatch.delenv("SOOP_MAX_TABS", raising=False)
    assert SoopBrowserWorker().max_tabs == 4


def test_max_tabs_explicit_arg_wins_over_env(monkeypatch):
    """명시적 생성자 인자가 env보다 우선한다."""
    monkeypatch.setenv("SOOP_MAX_TABS", "2")
    assert SoopBrowserWorker(max_tabs=8).max_tabs == 8


def test_split_size_env_override():
    with patch.dict(os.environ, {"SOOP_SPLIT_SIZE_MB": "300"}):
        assert SoopBrowserWorker().get_split_size_mb() == 300


def test_split_size_message_override_priority():
    """메시지 split_size_mb > 워커 기본값. 최소(100MB) 미만은 무효 처리된다."""
    worker = SoopBrowserWorker(max_tabs=4)
    assert worker.resolve_split_size(200) == 200
    assert worker.resolve_split_size(None) == 500
    assert worker.resolve_split_size(50) == 500


# ─── Ruling 12(g): 청크 누적기 (바이트 카운터) ───────────────────────


def test_byte_counter_threshold_judgment():
    """누적기는 임계값 도달을 정확히 판정한다 (경계값 포함)."""
    threshold = 500 * 1024 * 1024
    counter = ByteCounter(threshold)
    assert counter.reached_threshold() is False
    counter.add(499 * 1024 * 1024)
    assert counter.reached_threshold() is False
    counter.add(1024 * 1024)  # 정확히 500MB 도달
    assert counter.reached_threshold() is True
    counter.add(1)  # 초과
    assert counter.current == threshold + 1
    counter.reset()
    assert counter.current == 0
    assert counter.reached_threshold() is False


def test_byte_counter_rejects_invalid_values():
    with pytest.raises(ValueError):
        ByteCounter(0)
    with pytest.raises(ValueError):
        ByteCounter(100).add(-1)


def test_mb_to_bytes_conversion():
    assert mb_to_bytes(500) == 500 * 1024 * 1024


# ─── 종료 조건/결과 통지/분할 시퀀스/아키텍처 규율 ──────────────────


def test_split_transition_delay_matches_soptalking():
    """파트 전환 대기는 SOOPtalking SPLIT_TRANSITION_DELAY(300ms)와 동일."""
    assert SoopBrowserWorker.SPLIT_TRANSITION_DELAY_SECONDS == 0.3


def test_soop_channel_url_matches_extractor_format():
    """워커 URL 상수는 app/extractors/soop.py의 채널 페이지 형식과 동일 (Ruling 11)."""
    assert SOOP_CHANNEL_URL.format("test123") == "https://play.sooplive.co.kr/test123"


async def test_stop_recording_unknown_bj_returns_false():
    """녹화 중이 아닌 채널의 stop_recording은 False (no-op)."""
    worker = SoopBrowserWorker(max_tabs=4)
    assert await worker.stop_recording("nobody") is False


async def test_publish_result_message_shape():
    """완료 통지는 {status, bj_id, parts}를 RESULT_QUEUE에 JSON으로 발행 (Ruling 3)."""
    worker = SoopBrowserWorker(max_tabs=4)
    client = AsyncMock()
    payload = {
        "status": "completed",
        "bj_id": "test123",
        "parts": ["/out/soop_test123_x_part1.webm"],
    }
    await worker._publish(client, payload)
    client.rpush.assert_awaited_once()
    queue, message = client.rpush.await_args.args
    assert queue == "soop_recording_results"
    assert json.loads(message) == payload


async def test_split_part_closes_and_increments(tmp_path, monkeypatch):
    """분할 파이썬 측 시퀀스: 정지 → 파트 마감 → part 번호 증가 → 새 파트 오픈 (Ruling 4)."""
    from scripts.soop_browser_worker import _RecordingSession

    worker = SoopBrowserWorker(max_tabs=4)
    js_calls: list[str] = []

    async def fake_evaluate(page, script, timeout, *, propagate=False):
        js_calls.append(script)
        if script.endswith("startNextPart()"):
            return {"started": True}  # 분할 성공 경로 — started 플래그 필수 (fix round 1 계약)
        return {"stopped": True}

    monkeypatch.setattr(worker, "_evaluate_guarded", fake_evaluate)

    session = _RecordingSession(
        bj_id="test123",
        output_dir=str(tmp_path),
        duration_seconds=3600,
        split_size_mb=500,
        base_name="soop_test123_20261015_143052",
        counter=ByteCounter(mb_to_bytes(500)),
    )
    session.page = object()  # evaluate은 fake로 대체되므로 실 페이지 불필요
    part1 = build_part_path(str(tmp_path), session.base_name, 1)
    # 핸들은 세션 객체가 소유하며 _split_part가 마감한다
    session.current_file = open(part1, "wb")  # noqa: SIM115
    session.current_file.write(b"x" * 1024)
    session.current_path = part1
    session.counter.add(500 * 1024 * 1024)  # 임계 도달 상태 재현

    await worker._split_part(session)

    # 파트1은 마감되어 목록에 포함
    assert [os.path.basename(p) for p in session.parts] == [
        "soop_test123_20261015_143052_part1.webm"
    ]
    # 파트2가 열리고 카운터 리셋
    assert session.part_number == 2
    assert session.current_path.endswith("_part2.webm")
    assert session.counter.current == 0
    # JS 호출 순서: 현재 파트 정지 → (300ms 대기) → 다음 파트 시작
    assert js_calls[0].endswith("stopCurrentPart()")
    assert js_calls[1].endswith("startNextPart()")
    session.current_file.close()


async def test_close_current_part_discards_empty_part(tmp_path):
    """0바이트 파트(빈 WebM)는 완결성이 없으므로 기록에서 제외·삭제한다."""
    from scripts.soop_browser_worker import _RecordingSession

    worker = SoopBrowserWorker(max_tabs=4)
    session = _RecordingSession(
        bj_id="test123",
        output_dir=str(tmp_path),
        duration_seconds=60,
        split_size_mb=500,
        base_name="soop_test123_20261015_143052",
        counter=ByteCounter(mb_to_bytes(500)),
    )
    empty = build_part_path(str(tmp_path), session.base_name, 1)
    # 핸들은 세션 객체가 소유하며 _close_current_part가 마감한다
    session.current_file = open(empty, "wb")  # noqa: SIM115
    session.current_path = empty

    await worker._close_current_part(session)

    assert session.parts == []
    assert not os.path.exists(empty)
    assert session.current_file is None


def test_constructor_does_not_touch_external_resources():
    """생성자는 브라우저/Redis에 접촉하지 않는다 (Ruling 1 — 호스트 테스트 생존 조건)."""
    worker = SoopBrowserWorker(max_tabs=4)
    assert worker._browser is None
    assert worker._playwright is None
    assert worker._sessions == {}
    assert worker._active_tabs == set()


def test_no_heavy_imports_at_module_top_level():
    """playwright/redis는 모듈 상단 임포트 금지 — 함수 내부 지연 임포트만 허용 (Ruling 1)."""
    import scripts.soop_browser_worker as worker_module

    tree = ast.parse(Path(worker_module.__file__).read_text(encoding="utf-8"))
    heavy_roots = {"playwright", "redis"}
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots = {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            roots = {node.module.split(".")[0]} if node.module else set()
        else:
            continue
        assert not roots & heavy_roots, f"모듈 상단 무거운 임포트 발견: {roots}"


# ─── Fix Round 1: 실패 경로 견고성 ────────────────────────────────────


@pytest.mark.parametrize("result", [None, {"started": False}, "invalid"])
async def test_begin_part_treats_non_started_result_as_failure(tmp_path, monkeypatch, result):
    """_begin_part는 evaluate 결과 None/started 거짓을 시작 실패로 처리한다 (침묵 절단 방지).

    결과를 무시하면 레코더 기동 없이 파트 파일만 열려, 이후 청크가 없는 짧은
    파트 목록이 completed로 오보고된다.
    """
    from scripts.soop_browser_worker import _RecordingSession

    worker = SoopBrowserWorker(max_tabs=4)

    async def fake_evaluate(page, script, timeout, *, propagate=False):
        return result

    monkeypatch.setattr(worker, "_evaluate_guarded", fake_evaluate)

    session = _RecordingSession(
        bj_id="test123",
        output_dir=str(tmp_path),
        duration_seconds=60,
        split_size_mb=500,
        base_name="soop_test123_20261015_143052",
        counter=ByteCounter(mb_to_bytes(500)),
    )
    session.page = object()

    with pytest.raises(RuntimeError):
        await worker._begin_part(session, "() => window.__SOOP_RECORDER__.startNextPart()")
    # 실패해도 열린 파트 파일 핸들은 정리 대상으로 남는다
    session.current_file.close()


async def test_split_start_failure_recovers_session_as_error(tmp_path, monkeypatch):
    """분할 시작 실패(evaluate 삼켜짐 → None)는 request_end("error") 경유 회수된다.

    침묵 절단 방어: 새 MediaRecorder 기동 실패를 그대로 두면 세션이 정상
    종료(duration/ended)까지 흘러 짧아진 파트 목록이 completed로 발행된다.
    """
    from scripts.soop_browser_worker import _RecordingSession

    worker = SoopBrowserWorker(max_tabs=4)

    async def fake_evaluate(page, script, timeout, *, propagate=False):
        if script.endswith("startNextPart()"):
            return None  # _evaluate_guarded가 예외를 삼킨 상황 재현
        return {"stopped": True}

    monkeypatch.setattr(worker, "_evaluate_guarded", fake_evaluate)

    session = _RecordingSession(
        bj_id="test123",
        output_dir=str(tmp_path),
        duration_seconds=3600,
        split_size_mb=500,
        base_name="soop_test123_20261015_143052",
        counter=ByteCounter(mb_to_bytes(500)),
    )
    session.page = object()
    part1 = build_part_path(str(tmp_path), session.base_name, 1)
    # 핸들은 세션 객체가 소유하며 회수 경로가 마감한다
    session.current_file = open(part1, "wb")  # noqa: SIM115
    session.current_file.write(b"x" * 1024)
    session.current_path = part1
    session.counter.add(500 * 1024 * 1024)  # 임계 도달 상태 재현

    await worker._split_part(session)

    # 세션이 오류로 회수 마감되었다 — completed 오보고 방지
    assert session.done.is_set()
    assert session.end_reason == "error"
    assert session.error_message is not None
    # 기존 파트1은 여전히 회수 대상 목록에 있다(데이터 보존)
    assert [os.path.basename(p) for p in session.parts] == [
        "soop_test123_20261015_143052_part1.webm"
    ]
    # 분할 시도로 열린 파트2(빈 파일) 정리 — 실제 흐름에서는 _end_recording이 삭제
    session.current_file.close()


async def test_page_crash_and_context_close_end_session_as_error(tmp_path):
    """crash/close 이벤트는 request_end("error")로 세션을 즉시 회수한다 (fail-fast).

    페이지 크래시 시 주입 JS의 ended 감지도 소실되므로 이 배선이 없으면
    세션이 duration 타이머까지 탭을 점유한다. 가짜 page/context로 배선 검증.
    """
    from scripts.soop_browser_worker import _RecordingSession

    def make_session(bj_id: str) -> _RecordingSession:
        return _RecordingSession(
            bj_id=bj_id,
            output_dir=str(tmp_path),
            duration_seconds=3600,
            split_size_mb=500,
            base_name=f"soop_{bj_id}_20261015_143052",
            counter=ByteCounter(mb_to_bytes(500)),
        )

    class FakeEmitter:
        def __init__(self) -> None:
            self.handlers: dict[str, list] = {}

        def on(self, event: str, handler) -> None:
            self.handlers.setdefault(event, []).append(handler)

    worker = SoopBrowserWorker(max_tabs=4)

    # 케이스 1: 페이지 크래시 → error 회수
    session = make_session("crashbj")
    page, context = FakeEmitter(), FakeEmitter()
    worker._attach_page_watchers(page, context, session)
    assert "crash" in page.handlers  # 배선 확인
    assert "close" in page.handlers
    assert "close" in context.handlers

    page.handlers["crash"][0](page)
    assert session.done.is_set()
    assert session.end_reason == "error"
    assert session.error_message is not None

    # 케이스 2: 이미 종료된 세션의 중복 발화(정상 종료 정리 중 close 등)는 상태 불변
    frozen_reason, frozen_message = session.end_reason, session.error_message
    context.handlers["close"][0](context)
    assert session.end_reason == frozen_reason
    assert session.error_message == frozen_message

    # 케이스 3: close 이벤트 단독 발화(크래시 없는 컨텍스트 소멸)도 회수
    session2 = make_session("closebj")
    page2, context2 = FakeEmitter(), FakeEmitter()
    worker._attach_page_watchers(page2, context2, session2)
    context2.handlers["close"][0](context2)
    assert session2.done.is_set()
    assert session2.end_reason == "error"


# ═══════════════════════════════════════════════════════════════════════════════
# 정지 제어 메시지 (P2 — 앱→워커 정지 프로토콜)
# ═══════════════════════════════════════════════════════════════════════════════


def test_parse_request_stop_action():
    """action:"stop" 메시지 → {"action":"stop","bj_id"} 제어 지시로 파싱."""
    msg = json.dumps({"platform": "soop", "action": "stop", "id": "bj1"})
    assert parse_request(msg) == {"action": "stop", "bj_id": "bj1", "recording_id": None}


def test_parse_request_stop_bytes_input():
    """bytes 입력도 동일 파싱 (BLPOP 원본 그대로)."""
    msg = json.dumps({"platform": "soop", "action": "stop", "id": "bj1"}).encode()
    assert parse_request(msg) == {"action": "stop", "bj_id": "bj1", "recording_id": None}


def test_parse_request_stop_invalid_id_returns_none():
    """id 없음/빈값/비문자열 → None — 불량 메시지는 버린다 (워커 크래시 금지)."""
    assert parse_request(json.dumps({"platform": "soop", "action": "stop"})) is None
    assert parse_request(json.dumps({"platform": "soop", "action": "stop", "id": ""})) is None
    assert parse_request(json.dumps({"platform": "soop", "action": "stop", "id": 123})) is None


def test_parse_request_unknown_action_returns_none():
    """미지원 action(예: pause) → None — 알 수 없는 지시는 버린다."""
    assert parse_request(json.dumps({"platform": "soop", "action": "pause", "id": "bj1"})) is None


def test_parse_request_explicit_record_action_is_legacy():
    """action:"record" 명시 → 기존 녹화 요청 경로 (후방 호환)."""
    msg = json.dumps(
        {
            "platform": "soop",
            "action": "record",
            "id": "bj1",
            "output_dir": "/app/output/bj1",
            "duration_seconds": 120,
        }
    )
    parsed = parse_request(msg)
    assert parsed is not None
    assert parsed["bj_id"] == "bj1"
    assert parsed["output_dir"] == "/app/output/bj1"
    assert parsed.get("action", "record") != "stop"


def _fake_redis_client(stop_messages: list[bytes], rpush: AsyncMock):
    """BLPOP이 정지 메시지들을 1건씩 반환하는 가짜 redis 클라이언트."""
    import asyncio as _asyncio

    remaining = list(stop_messages)

    async def fake_blpop(queue, timeout=1):
        if remaining:
            return (queue.encode(), remaining.pop(0))
        await _asyncio.sleep(0.05)
        return None

    client = AsyncMock()
    client.blpop.side_effect = fake_blpop
    client.rpush = rpush
    return client


@pytest.mark.asyncio
async def test_run_loop_stop_message_stops_active_recording_without_requeue(monkeypatch):
    """활성 채널 정지는 즉시 처리된다 — 중복 재삽입 루프로 밀리지 않는다 (핵심 순서 계약)."""
    import asyncio

    worker = SoopBrowserWorker(max_tabs=4)
    worker._active_tabs.add("bj_active")
    stop_called = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, "stop_recording", stop_called)

    rpush = AsyncMock()
    stop_json = json.dumps({"platform": "soop", "action": "stop", "id": "bj_active"}).encode()
    client = _fake_redis_client([stop_json], rpush)
    monkeypatch.setattr("redis.asyncio.from_url", lambda *a, **k: client)

    task = asyncio.get_event_loop().create_task(worker.run())
    try:
        for _ in range(100):  # 최대 ~5초 대기
            if stop_called.await_count > 0:
                break
            await asyncio.sleep(0.05)
    finally:
        worker.request_shutdown()
        await asyncio.wait_for(task, timeout=5)

    stop_called.assert_awaited_once_with("bj_active")
    rpush.assert_not_called(), "정지 메시지는 재삽입돼선 안 된다"


@pytest.mark.asyncio
async def test_run_loop_stop_message_for_idle_channel_is_noop(monkeypatch):
    """녹화 중이 아닌 채널 정지 — False 반환 로그 후 계속 순환 (워커 크래시 금지)."""
    import asyncio

    worker = SoopBrowserWorker(max_tabs=4)
    stop_called = AsyncMock(return_value=False)
    monkeypatch.setattr(worker, "stop_recording", stop_called)

    rpush = AsyncMock()
    stop_json = json.dumps({"platform": "soop", "action": "stop", "id": "bj_idle"}).encode()
    client = _fake_redis_client([stop_json], rpush)
    monkeypatch.setattr("redis.asyncio.from_url", lambda *a, **k: client)

    task = asyncio.get_event_loop().create_task(worker.run())
    try:
        for _ in range(100):
            if stop_called.await_count > 0:
                break
            await asyncio.sleep(0.05)
    finally:
        worker.request_shutdown()
        await asyncio.wait_for(task, timeout=5)

    stop_called.assert_awaited_once_with("bj_idle")
    rpush.assert_not_called()


# ── 티켓 B2 — 원자 인수 전이 성공 시에만 녹화를 시작한다 ─────────────────────


def _fake_worker_redis(requests: list[bytes], eval_results: list[str]):
    """BLPOP이 주어진 요청을 1건씩 내놓고 eval이 주어진 결과를 순서대로 반환하는 가짜."""
    remaining = list(requests)

    async def fake_blpop(queue, timeout=1):
        if remaining:
            return (queue.encode(), remaining.pop(0))
        await asyncio.sleep(0.05)
        return None

    client = AsyncMock()
    client.blpop.side_effect = fake_blpop
    client.rpush = AsyncMock()
    client.eval.side_effect = list(eval_results)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("accept_outcome", ["cancelled", "missing", "error"])
async def test_late_worker_drops_cancelled_request(accept_outcome, monkeypatch):
    """취소되었거나 상태가 없는(인수 확인 불가 포함) 오래된 요청은 작업·파일 없이 폐기된다.

    인수 전이가 'accepted'가 아니면 태스크를 만들지 않고 요청도 재삽입하지
    않는다 — 앱이 폴백 녹화를 시작했을 수 있어 중복 녹화의 근원을 차단한다.
    """
    worker = SoopBrowserWorker(max_tabs=4)
    request_json = _base_msg(id="bj_late", recording_id="rec-late").encode("utf-8")
    client = _fake_worker_redis([request_json], [accept_outcome])
    monkeypatch.setattr("redis.asyncio.from_url", lambda *a, **k: client)

    started = AsyncMock(return_value=["soop_bj_late_part1.webm"])
    monkeypatch.setattr(worker, "start_recording", started)

    task = asyncio.get_event_loop().create_task(worker.run())
    try:
        for _ in range(100):  # 최대 ~5초 대기
            if client.eval.await_count >= 1:
                break
            await asyncio.sleep(0.05)
    finally:
        worker.request_shutdown()
        await asyncio.wait_for(task, timeout=5)

    # 인수 전이를 시도했지만 실패 — 녹화 작업을 만들지 않는다
    client.eval.assert_awaited_once()
    started.assert_not_awaited()
    # 폐기 경로다 — 큐 끝 재삽입도 없다
    client.rpush.assert_not_called()
    assert "bj_late" not in worker._active_tabs


@pytest.mark.asyncio
async def test_worker_accepts_only_after_atomic_transition(monkeypatch):
    """탭 여유가 있어도 인수 전이 성공 전에는 태스크를 만들지 않고, 성공 시에만 시작한다."""
    worker = SoopBrowserWorker(max_tabs=4)
    request_json = _base_msg(id="bj_accept", recording_id="rec-accept").encode("utf-8")
    client = _fake_worker_redis([request_json], ["accepted"])
    monkeypatch.setattr("redis.asyncio.from_url", lambda *a, **k: client)

    started = AsyncMock(return_value=["soop_bj_accept_part1.webm"])
    monkeypatch.setattr(worker, "start_recording", started)
    handle = AsyncMock(return_value=["soop_bj_accept_part1.webm"])
    monkeypatch.setattr(worker, "_handle_request", handle)

    task = asyncio.get_event_loop().create_task(worker.run())
    try:
        for _ in range(100):
            if handle.await_count >= 1:
                break
            await asyncio.sleep(0.05)
    finally:
        worker.request_shutdown()
        await asyncio.wait_for(task, timeout=5)

    client.eval.assert_awaited_once()
    handle.assert_awaited_once()
    assert "bj_accept" in worker._active_tabs


def test_accept_transition_targets_state_key_with_recording_id():
    """인수 전이는 녹화 ID별 상태 키를 대상으로 한다(키 접두사 계약)."""
    from scripts.soop_browser_worker import SOOP_STATE_KEY_PREFIX

    assert SOOP_STATE_KEY_PREFIX.startswith("soop:")
    recording_id = "abc123"
    assert f"{SOOP_STATE_KEY_PREFIX}{recording_id}" == f"soop:request:{recording_id}"


# ── 티켓 C — Redis 유실 대비 완료 기록(요청별 원자 저장) ─────────────────────


@pytest.mark.parametrize("keyed", [True, False])
@pytest.mark.asyncio
async def test_publish_failure_preserves_finalized_parts_for_recovery(tmp_path, monkeypatch, keyed):
    """Redis 발행 실패 후에도 완료 기록이 공유 출력 아래 남아 회수 근거가 된다.

    완료 기록은 발행보다 먼저 임시 파일로 쓰고 같은 디렉터리에서 원자 교체한다
    — 발행이 유실돼도 앱이 대기 시간 초과 후 기록만으로 후처리를 회수한다.
    """
    from scripts.soop_browser_worker import build_done_record_path

    worker = SoopBrowserWorker(max_tabs=4)
    out_dir = str(tmp_path)
    recording_id = "rec-c1"
    parts = [os.path.join(out_dir, "soop_bj_c_20260101_000000_part1.webm")]
    monkeypatch.setattr(worker, "start_recording", AsyncMock(return_value=parts))
    client = AsyncMock()
    client.rpush = AsyncMock(side_effect=ConnectionError("redis down"))
    client.set = AsyncMock(side_effect=ConnectionError("redis down"))

    await worker._handle_request(
        client,
        {
            "bj_id": "bj_c",
            "output_dir": out_dir,
            "duration_seconds": 60,
            "recording_id": recording_id,
            "keyed_result": keyed,
        },
    )

    if keyed:
        client.set.assert_awaited_once()
        client.rpush.assert_not_called()
    else:
        client.rpush.assert_awaited_once()
        client.set.assert_not_called()
    record_path = build_done_record_path(out_dir, recording_id)
    assert os.path.exists(record_path), "발행 실패 시에도 완료 기록이 남아야 한다"
    with open(record_path, encoding="utf-8") as f:
        record = json.load(f)
    assert record["recording_id"] == recording_id
    assert record["bj_id"] == "bj_c"
    assert record["parts"] == parts
    # 임시 파일이 남아 있으면 원자 교체가 아니었다
    assert not os.path.exists(record_path + ".tmp")


@pytest.mark.asyncio
async def test_done_record_written_before_publish(tmp_path, monkeypatch):
    """완료 기록은 결과 발행보다 먼저 기록된다(계약 순서 — 기록 선내구성)."""
    from scripts.soop_browser_worker import build_done_record_path

    worker = SoopBrowserWorker(max_tabs=4)
    out_dir = str(tmp_path)
    recording_id = "rec-c2"
    parts = [os.path.join(out_dir, "soop_bj_c_20260101_000000_part1.webm")]
    monkeypatch.setattr(worker, "start_recording", AsyncMock(return_value=parts))
    client = AsyncMock()
    client.rpush = AsyncMock(return_value=1)
    order: list[str] = []
    real_rpush = client.rpush.side_effect

    async def tracking_rpush(*args, **kwargs):
        order.append("publish")
        return await real_rpush(*args, **kwargs)

    client.rpush = AsyncMock(side_effect=tracking_rpush)
    real_write = None
    import scripts.soop_browser_worker as worker_module

    real_write = worker_module.write_done_record

    def tracking_write(*args, **kwargs):
        order.append("record")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(worker_module, "write_done_record", tracking_write)

    await worker._handle_request(
        client,
        {
            "bj_id": "bj_c",
            "output_dir": out_dir,
            "duration_seconds": 60,
            "recording_id": recording_id,
        },
    )
    assert os.path.exists(build_done_record_path(out_dir, recording_id))
    assert order == ["record", "publish"], "기록이 발행보다 먼저여야 한다"


# ── 큐 신뢰경계 (검수 I9 — duration 무상한·output_dir 무검증) ────────────────


def _base_msg(**over):
    msg = {
        "platform": "soop",
        "id": "bj1",
        "output_dir": "/app/output/bj1",
        "duration_seconds": 3600,
    }
    msg.update(over)
    return json.dumps(msg)


def test_parse_request_rejects_absurd_duration(monkeypatch):
    """단위 혼동급 duration(>24h)은 탭 수개월 점유의 원인 — 거부한다."""
    monkeypatch.delenv("OUTPUT_DIR", raising=False)
    assert parse_request(_base_msg(duration_seconds=7200000)) is None


def test_parse_request_rejects_nonpositive_duration(monkeypatch):
    monkeypatch.delenv("OUTPUT_DIR", raising=False)
    assert parse_request(_base_msg(duration_seconds=0)) is None
    assert parse_request(_base_msg(duration_seconds=-5)) is None


def test_parse_request_accepts_normal_duration(monkeypatch):
    monkeypatch.delenv("OUTPUT_DIR", raising=False)
    parsed = parse_request(_base_msg())
    assert parsed is not None
    assert parsed["duration_seconds"] == 3600.0


def test_parse_request_rejects_output_dir_outside_root(monkeypatch):
    """output_dir는 공유 OUTPUT_DIR 루트 안이어야 한다(경로 탈출 차단)."""
    monkeypatch.setenv("OUTPUT_DIR", "/app/output")
    assert parse_request(_base_msg(output_dir="/tmp/evil")) is None
    assert parse_request(_base_msg(output_dir="/app/output-evil")) is None


def test_parse_request_accepts_output_dir_inside_root(monkeypatch):
    monkeypatch.setenv("OUTPUT_DIR", "/app/output")
    assert parse_request(_base_msg()) is not None


def test_parse_request_output_dir_unchecked_without_root_env(monkeypatch):
    """OUTPUT_DIR env 미설정 환경(단독 실행 등)은 기존 동작 유지(하위호환)."""
    monkeypatch.delenv("OUTPUT_DIR", raising=False)
    assert parse_request(_base_msg(output_dir="/tmp/whatever")) is not None
