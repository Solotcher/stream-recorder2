"""SOOP 브라우저 녹화 워커 — Playwright + Chromium Canvas 캡처 (SOOPtalking 방식 이식).

독립 컨테이너(Dockerfile.soop)에서 실행되는 Redis 큐 소비 데몬이다:

    요청 큐(soop_recording) BLPOP
      → Chromium으로 SOOP 방송 페이지(play.sooplive.co.kr/<bj_id>) 오픈
      → 페이지 주입 JS가 <video>를 Canvas로 캡처(captureStream + MediaRecorder)
      → 청크(base64)를 expose_function 콜백으로 파이썬에 스트리밍 → WebM 파트 파일
      → 파트 크기가 분할 기준(기본 500MB)에 도달하면 300ms 전환 후 새 파트 시작
      → 종료(시간 도달/방송 종료/수동 정지) 시 결과 큐(soop_recording_results) 발행

캡처 JS는 SOOPtalking(숲토킹) v3.7.0 content-main.js의 requestAnimationFrame +
captureStream(0) 로직을 이식했다(모듈 상수 CAPTURE_JS). 앱 코드를 임포트하지 않고
독립 실행되므로 SOOP URL 형식은 app/extractors/soop.py와 동일 값을 상수로 복제한다.

파트명 계약(load-bearing): 파트는 반드시 <base>_part<N>.webm이고 <base>는
soop_<bj_id>_<YYYYMMDD_HHMMSS>(세션 시작 시각 1회 생성)이다. 기존 병합 파이프라인
merger._gather_soop_parts가 `{base}_part*.*` glob으로 파트를 수집하므로 이 형태가
어긋나면 Task 7 병합이 조용히 실패한다.

아키텍처 규율: playwright/redis 등 무거운 서드파티는 전부 메서드 내부 지연 임포트다.
호스트 pytest에 playwright/redis가 없어도 생성자/상수/순수 메서드는 임포트만으로
동작해야 한다.
"""

import asyncio
import base64
import contextlib
import json
import logging
import os

if __package__:
    from scripts import media_integrity as integrity
else:
    import media_integrity as integrity
import re
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, BinaryIO

logger = logging.getLogger("soop_browser_worker")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(
        logging.Formatter(
            "[%(asctime)s] [%(levelname)s] [soop_browser_worker] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(_handler)

# ── Redis 큐 이름 (Task 6 디스패처와 공유하는 계약 — Ruling 2) ──────────
REQUEST_QUEUE = "soop_recording"
RESULT_QUEUE = "soop_recording_results"
RESULT_TTL_SECONDS = 25 * 3600


def recording_result_key(bj_id: str, recording_id: str) -> str:
    """채널·녹화 조합이 다른 결과와 충돌하지 않도록 길이를 붙인다."""
    return f"{RESULT_QUEUE}:{len(bj_id)}:{bj_id}:{recording_id}"


# ── 요청 상태 전이 (티켓 B2 — app/utils/soop_dispatcher.py와 공유하는 계약) ──
# 상태 키/전이 규칙의 단일 진실은 app/utils/soop_request_state.py의 순수 함수다.
# 워커는 앱 모듈을 임포트하지 않으므로 같은 Lua를 상수로 복제한다(기존 상수
# 복제 규율과 동일 — 한쪽만 바꾸면 계약이 깨지므로 함께 수정한다).
# 전이는 pending에서만 성공하고 두 전이 사이에 우선권이 없다 — Redis에서
# 먼저 성공한 쪽(인수 또는 취소)이 이긴다.
SOOP_STATE_KEY_PREFIX = "soop:request:"
STATE_TRANSITION_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 'missing' end
local ok, state = pcall(cjson.decode, raw)
if not ok then return 'corrupt' end
if state['recording_id'] ~= ARGV[1] then return 'mismatch' end
if state['status'] ~= 'pending' then return state['status'] end
state['status'] = ARGV[2]
redis.call('SET', KEYS[1], cjson.encode(state), 'KEEPTTL')
return ARGV[2]
"""

# ── 완료 기록 (티켓 C — Redis 완료 통지 유실 대비 디스크 근거) ────────────────
# 녹화 마감 시 공유 출력 아래 요청별 기록을 임시 파일로 쓰고 같은 디렉터리에서
# 원자 교체한 뒤 결과를 발행한다. 발행이 유실돼도 앱이 기록만으로 후처리를
# 회수한다. 접두사가 `_part` glob과 겹치지 않도록 숨김파일 형태를 쓴다.
DONE_RECORD_PREFIX = ".soop_done_"


def build_done_record_path(output_dir: str, recording_id: str) -> str:
    """요청별 완료 기록 경로 — 파일명 추측 없이 녹화 ID로 직접 특정한다."""
    return os.path.join(output_dir, f"{DONE_RECORD_PREFIX}{recording_id}.json")


def write_done_record(
    output_dir: str, recording_id: str, bj_id: str, parts: list[str]
) -> str | None:
    """완료 기록을 임시 파일에 쓰고 같은 디렉터리에서 원자 교체한다.

    담는 것은 요청 ID·채널 ID·정상 마감된 파트 목록뿐이다. 기록 실패는
    결과 발행을 막지 않는다 — None 반환(경로 없음)과 오류 로그만 남긴다.
    """
    record = {"recording_id": recording_id, "bj_id": bj_id, "parts": list(parts)}
    path = build_done_record_path(output_dir, recording_id)
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False)
        os.replace(tmp_path, path)
        return path
    except OSError as exc:
        logger.error(f"[{bj_id}] 완료 기록 저장 실패({path}): {exc}")
        with contextlib.suppress(OSError):
            os.remove(tmp_path)
        return None


# ── Chromium 실행 인자 (Ruling 6) ─────────────────────────────────────────
# non-root(pwuser) + seccomp 커널 환경이므로 샌드박스 무력화가 필수다.
# --disable-dev-shm-usage는 불필요: compose가 shm_size 512mb를 할당한다.
# --autoplay-policy=no-user-gesture-required (Fix Round 2 — 컨트롤러 승인):
# headless Chrome의 user-gesture 요구가 SOOP 플레이어의 실 스트림 시작을
# 차단한다(실측: 미적용 시 320x240 data: 플레이스홀더만 존재 + AudioContext
# 시작 거부 → 17초 video_unavailable 마감. 적용 시 960x540 실시간 재생).
CHROMIUM_LAUNCH_ARGS: list[str] = [
    "--no-sandbox",
    "--autoplay-policy=no-user-gesture-required",
    # Chrome의 Local Network Access(LNA) 검사가 ws://localhost:26737(그리드
    # 에이전트 연동 WebSocket)을 차단한다(2026-12-11 실측:
    # ERR_BLOCKED_BY_LOCAL_NETWORK_ACCESS_CHECKS). 비활성화해야 그리드 에이전트가
    # 설치된 호스트에서 1080p/1440p 원본 시청·녹화가 가능하다. 에이전트가 없는
    # 컨테이너에서는 플래그가 무시되고 기존 540p 동작 그대로다.
    "--disable-features=LocalNetworkAccessChecks,LocalNetworkAccessRestrict,LocalNetworkAccess",
]

# ── SOOP 채널 페이지 URL (Ruling 11 — app/extractors/soop.py와 동일 형식) ─
# 워커는 앱 코드 없이 독립 컨테이너에서 실행되므로 동일 값을 상수로 복제한다.
SOOP_CHANNEL_URL = "https://play.sooplive.co.kr/{}"

# 브라우저 User-Agent — 앱 config(Settings.USER_AGENT) 기본값과 동일 문자열을
# 워커 컨테이너용으로 복제했다(HeadlessChrome UA 차단 가능성 완화).
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

MB = 1024 * 1024  # 분할 크기 MB → 바이트 환산용

# ── 화질 고정 JS ─────────────────────────────────────────────────────────
# 플레이어 기본값이 "자동"(ABR)이라 헤드리스 세션에서 720p/540p를 골라 녹화
# 화질이 떨어졌다(2026-12-11 실측: 파트1 720p → 광고 전환 후 파트2 540p).
# 마스터 플레이리스트엔 1440p/1080p가 존재하므로 1080p 버튼을 클릭해 고정한다.
# 버튼 셀렉터는 SOOP 플레이어 내부 구현 의존(shortcut: 클래스명 변경 시
# 고정 실패 → auto 모드로 계속, 캡처에는 영향 없음).
PIN_QUALITY_JS = """
async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const button = document.querySelector('button.high_quality_8000');
  if (!button) { return 'unavailable'; }
  const before = document.querySelector('video')?.videoWidth ?? 0;
  button.click();
  const deadline = Date.now() + 6000;
  while (Date.now() < deadline) {
    await sleep(250);
    const v = document.querySelector('video');
    if (v && v.videoWidth === 1920) { break; }
  }
  const v = document.querySelector('video');
  return `${v ? v.videoWidth : 0}x${v ? v.videoHeight : 0} (before ${before})`;
}
"""

# ── 페이지 주입 JS (Ruling 5 — SOOPtalking v3.7.0 content-main.js 이식) ───
# 파이썬이 page.evaluate로 주입한다. 원본(확장 프로그램)과의 아키텍처 차이:
#  - 원본은 청크를 브라우저에 모아 Blob으로 저장 — 여기서는 청크를 base64로
#    __soopOnChunk 콜백에 즉시 스트리밍해 파이썬이 파일로 쓴다(Ruling 4).
#  - 분할 판정/파일명/파트 번호는 파이썬이 관리 — 이 스크립트는 정지/재개
#    함수(stopCurrentPart/startNextPart)만 제공한다.
CAPTURE_JS = """
// ===== SOOP 캡처 스크립트 (SOOPtalking v3.7.0 content-main.js 이식) =====
(() => {
  'use strict';
  if (window.__SOOP_RECORDER__) { return; }

  // ===== 설정 (원본 CONFIG 이식) =====
  const CONFIG = {
    VIDEO_BITRATE: 6000000,      // 영상 비트레이트 (원본 v3.7.1 단일 품질)
    AUDIO_BITRATE: 128000,       // 오디오 비트레이트
    TARGET_FPS: 60,              // 캔버스 드로우 목표 FPS
    TIMESLICE: 2000,             // MediaRecorder.start 타임슬라이스(ms) — 주기적 청크
    MAX_VIDEO_UNAVAILABLE: 750, // 비디오 결실 허용 한도 — 초과 시 방송 종료 판정
    VIDEO_LOAD_TIMEOUT: 15000,   // 비디오 loadeddata 대기 한도(ms)
    VIDEO_POLL_INTERVAL: 250,    // 비디오 요소 폴링 간격(ms)
    STOP_DRAIN_TIMEOUT: 10000,   // 정지 시 진행 중 청크 전송 대기 한도(ms)
    STOP_TIMEOUT: 15000,         // MediaRecorder.stop 완료 대기 한도(ms)
  };

  // 코덱 우선순위 — isTypeSupported 체인: avc1(H.264) 우선 → vp9 → vp8.
  // (숲토킹 v5.4.7 대응 — 2026-11-17 워커 컨테이너 실측으로 avc1-in-WebM
  //  지원 확정, ffprobe codec_name=h264. H.264 파트는 앱 copy 리먹스로
  //  즉시 변환된다 — 재인코딩 병목 제거)
  const CODEC_PRIORITY = ['avc1.640028', 'avc1.4d0028', 'vp9', 'vp8'];

  // ===== 상태 =====
  let mediaRecorder = null;
  let currentMimeType = null;
  let canvasStream = null;
  let canvasVideoTrack = null;
  let recordingCanvas = null;
  let recordingCtx = null;
  let sourceVideo = null;
  let rafId = null;          // requestAnimationFrame 핸들
  let bgIntervalId = null;   // 백그라운드 탭 폴백 setInterval 핸들
  let isRecording = false;
  let isBackgroundTab = false;
  let videoUnavailableCount = 0;
  let inFlightChunks = 0;    // 파이썬 전송 중 청크 수 — 정지 핸드셰이크 동기화용
  let lastDrawTime = 0;
  // 오디오 — AudioContext 경로 (원본 getOrCreateAudioTrack 이식)
  let audioCtx = null;
  let audioSource = null;
  let audioDest = null;
  let connectedVideo = null;
  // 백그라운드 타이머 throttling 우회 (원본 keep-alive 무음 오디오 이식)
  let keepAliveCtx = null;
  let keepAliveOscillator = null;
  let keepAliveGain = null;

  function log(...args) { console.log('[SOOP캡처]', ...args); }
  function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

  // ===== 비디오 탐색 (원본 findVideoElement 이식 + D-4(a) 플레이스홀더 배제) =====
  // readyState>=2 & 면적 최대 video 우선, 없으면 조건 완화 폴백.
  // 플레이스홀더 판별 (Fix Round 3 — D-4(a), 컨트롤러 승인): SOOP 페이지의
  // 초기 DOM엔 320x240 data: 소스 안내 클립(플레이스홀더)이 존재하고 실
  // 스트림 video(blob:)은 수 초 뒤 생성된다. 이를 배제하지 않으면 폴백 체인이
  // 플레이스홀더를 선점해 녹화가 즉시 회수된다(라이브 실측 — 14초 video_unavailable).
  function isPlaceholderVideo(video) {
    try {
      const src = video.currentSrc || video.src || '';
      return src.lastIndexOf('data:', 0) === 0;
    } catch (e) { return false; }
  }

  function findVideoElement() {
    const videos = document.querySelectorAll('video');
    let best = null;
    let maxArea = 0;
    for (const v of videos) {
      if (isPlaceholderVideo(v)) { continue; }
      if (v.readyState >= 2 && !v.paused && v.videoWidth > 0) {
        const area = v.videoWidth * v.videoHeight;
        if (area > maxArea) { maxArea = area; best = v; }
      }
    }
    if (best) { return best; }
    for (const v of videos) {
      if (isPlaceholderVideo(v)) { continue; }
      if (v.readyState >= 2 && v.videoWidth > 0) { return v; }
    }
    for (const v of videos) {
      if (isPlaceholderVideo(v)) { continue; }
      if (v.videoWidth > 0) { return v; }
    }
    return null;
  }

  // 비디오 요소가 아직 없을 때 폴링 대기 (플레이어 지연 생성 대응)
  async function waitForVideo(timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const v = findVideoElement();
      if (v) { return v; }
      await sleep(CONFIG.VIDEO_POLL_INTERVAL);
    }
    return findVideoElement();
  }

  // ===== 코덱 선택 (원본 getBestMimeType — vp9→vp8→기본 체인) =====
  function getBestMimeType() {
    for (const codec of CODEC_PRIORITY) {
      const mimeType = 'video/webm;codecs=' + codec + ',opus';
      if (MediaRecorder.isTypeSupported(mimeType)) { return mimeType; }
    }
    return 'video/webm';
  }

  // ===== 방송 종료/오류 통지 (파이썬 expose_function 브리지) =====
  function notifyEnded(reason) {
    try { window.__soopOnEnded(reason); } catch (e) { log('종료 통지 실패:', e && e.message); }
  }

  function notifyError(message) {
    try { window.__soopOnError(String(message)); } catch (e) {}
  }

  // ===== 오디오 트랙 확보 (원본 getOrCreateAudioTrack 이식) =====
  // 1차: AudioContext.createMediaElementSource → MediaStreamDestination.
  // 폴백: video.captureStream()의 오디오 트랙(SOOP 플레이어가 이미
  // MediaElementSource를 연결한 경우 대응). 실패 시 영상만 녹화한다.
  async function getOrCreateAudioTrack(video) {
    if (audioCtx && audioCtx.state === 'closed') {
      audioCtx = null; audioSource = null; audioDest = null; connectedVideo = null;
    }
    if (connectedVideo === video && audioDest) {
      const track = audioDest.stream.getAudioTracks()[0];
      if (track && track.readyState === 'live') { return track; }
      connectedVideo = null;
    }
    try {
      if (audioCtx && connectedVideo !== video) {
        try { audioCtx.close(); } catch (e) {}
        audioCtx = null; audioSource = null; audioDest = null;
      }
      if (!audioCtx) { audioCtx = new AudioContext(); }
      if (audioCtx.state === 'suspended') { await audioCtx.resume(); }
      audioSource = audioCtx.createMediaElementSource(video);
      audioDest = audioCtx.createMediaStreamDestination();
      audioSource.connect(audioDest);
      audioSource.connect(audioCtx.destination);  // 원본 방송 소리 유지
      connectedVideo = video;
      log('오디오 합성 준비 완료');
      return audioDest.stream.getAudioTracks()[0];
    } catch (e) {
      log('AudioContext 오디오 연결 실패:', e && e.message);
      if (audioDest && connectedVideo === video) {
        const track = audioDest.stream.getAudioTracks()[0];
        if (track) { return track; }
      }
      try {
        const capture = video.captureStream || video.mozCaptureStream;
        if (capture) {
          const captured = capture.call(video);
          const audioTrack = captured.getAudioTracks()[0];
          if (audioTrack && audioTrack.readyState === 'live') {
            log('captureStream 폴백으로 오디오 확보');
            return audioTrack;
          }
        }
      } catch (e2) { log('captureStream 폴백 실패:', e2 && e2.message); }
      return null;
    }
  }

  // ===== 오디오 재연결 (원본 reconnectAudioToNewVideo 이식) =====
  async function reconnectAudioToNewVideo(newVideo) {
    if (connectedVideo === newVideo) { return; }
    try {
      const track = await getOrCreateAudioTrack(newVideo);
      if (track && canvasStream) {
        canvasStream.getAudioTracks().forEach((t) => {
          try { canvasStream.removeTrack(t); } catch (e) {}
        });
        canvasStream.addTrack(track);
        log('오디오 트랙 재연결 완료');
      }
    } catch (e) { log('오디오 재연결 실패:', e && e.message); }
  }

  // ===== 캔버스 정리 (setupCanvas 재설정 시 이전 캔버스 해제) =====
  // Task 8 실측에서 cleanupCanvas 호출부만 있고 정의가 누락돼 있어 모든 녹화
  // 세션이 ReferenceError로 실패했었다(Fix Round 1 — D-1). cleanup()의 캔버스
  // 해제 로직을 이 함수로 추출해 양쪽이 공유한다.
  function cleanupCanvas() {
    if (recordingCanvas) {
      try {
        recordingCanvas.width = 0;
        recordingCanvas.height = 0;
      } catch (e) {}
      recordingCanvas = null;
    }
    recordingCtx = null;
  }

  // ===== 캔버스 설정 (원본 setupCanvas 이식) =====
  function setupCanvas(video) {
    cleanupCanvas();
    const width = video.videoWidth || 1920;
    const height = video.videoHeight || 1080;
    recordingCanvas = document.createElement('canvas');
    recordingCanvas.width = width;
    recordingCanvas.height = height;
    try {
      recordingCtx = recordingCanvas.getContext('2d', { alpha: false, desynchronized: true });
    } catch (e) {
      recordingCtx = recordingCanvas.getContext('2d', { alpha: false });
    }
    if (!recordingCtx) { return false; }
    log('캔버스 생성:', width + 'x' + height);
    return true;
  }

  // ===== 백그라운드 keep-alive (원본 이식 — 타이머 throttling 우회) =====
  function startKeepAliveAudio() {
    if (keepAliveCtx) { return; }
    try {
      keepAliveCtx = new (window.AudioContext || window.webkitAudioContext)();
      keepAliveOscillator = keepAliveCtx.createOscillator();
      keepAliveOscillator.frequency.value = 1;  // 사람이 들을 수 없는 주파수
      keepAliveGain = keepAliveCtx.createGain();
      keepAliveGain.gain.value = 0.00001;  // 사실상 무음 (완전 0은 일부 브라우저가 최적화로 제거)
      keepAliveOscillator.connect(keepAliveGain);
      keepAliveGain.connect(keepAliveCtx.destination);
      keepAliveOscillator.start();
      log('백그라운드 keep-alive 오디오 시작');
    } catch (e) { log('keep-alive 실패(무시):', e && e.message); }
  }

  function stopKeepAliveAudio() {
    if (keepAliveOscillator) {
      try { keepAliveOscillator.stop(); } catch (e) {}
      try { keepAliveOscillator.disconnect(); } catch (e) {}
      keepAliveOscillator = null;
    }
    if (keepAliveGain) {
      try { keepAliveGain.disconnect(); } catch (e) {}
      keepAliveGain = null;
    }
    if (keepAliveCtx) {
      try { keepAliveCtx.close(); } catch (e) {}
      keepAliveCtx = null;
    }
  }

  // ===== 방송 종료 감지 (Ruling 9 — 비디오 ended 조건) =====
  function attachVideoEndWatcher(video) {
    try {
      video.addEventListener('ended', () => {
        // D-7: SOOP 광고→본방송 전환도 ended로 발화된다(실측) — 즉시 종료하지
        // 않고 performDraw의 회복 창(다른 비디오 전환/재개, 750프레임)에 맡긴다.
        // 회복 실패 시 video_unavailable로 마감한다(실제 방송 종료 포함).
        log('비디오 ended — 회복 창 진입(전환 대기)');
      });
    } catch (e) {}
  }

  // ===== 프레임 드로우 (원본 performDraw 이식) =====
  // 반환 false = 드로우 루프 중단(방송 종료 판정).
  function performDraw(timestamp) {
    if (!sourceVideo || !isRecording) { return false; }
    // 비디오 요소가 DOM에서 사라지면 새 video로 교체 (원본 이식)
    if (!document.body.contains(sourceVideo)) {
      const newVideo = findVideoElement();
      if (newVideo && newVideo !== sourceVideo) {
        sourceVideo = newVideo;
        attachVideoEndWatcher(newVideo);
        reconnectAudioToNewVideo(newVideo);
        videoUnavailableCount = 0;
        log('새 비디오 요소로 전환');
      } else {
        videoUnavailableCount += 1;
        if (videoUnavailableCount > CONFIG.MAX_VIDEO_UNAVAILABLE) {
          notifyEnded('video_removed');
          return false;
        }
        return true;
      }
    }
    // 재생 상태 점검 — 일시정지면 자동재생 재시도 (원본 이식)
    const unavailable = sourceVideo.ended
      || sourceVideo.readyState < 2
      || sourceVideo.videoWidth === 0;
    if (sourceVideo.paused && !sourceVideo.ended && sourceVideo.readyState >= 2) {
      sourceVideo.play().catch(() => {});
    }
    if (unavailable) {
      // 회복 시도 (Fix Round 3 — D-4(c), 컨트롤러 승인): 현재 비디오가 죽었으면
      // 재생 중인 다른 비디오(플레이스홀더 제외)로 전환한다. 전환하지 못했을 때만
      // unavailable 카운트를 올려 기존 종료 판정(750프레임)을 그대로 유지한다.
      const rescue = findVideoElement();
      if (rescue && rescue !== sourceVideo && !rescue.paused) {
        sourceVideo = rescue;
        attachVideoEndWatcher(rescue);
        reconnectAudioToNewVideo(rescue);
        videoUnavailableCount = 0;
        log('죽은 비디오 감지 — 재생 중 비디오로 전환');
        return true;
      }
      videoUnavailableCount += 1;
      if (videoUnavailableCount > CONFIG.MAX_VIDEO_UNAVAILABLE) {
        notifyEnded('video_unavailable');
        return false;
      }
      return true;
    }
    videoUnavailableCount = 0;
    // 목표 FPS 프레임 간격 준수 (원본 이식)
    const frameInterval = 1000 / CONFIG.TARGET_FPS;
    if (timestamp - lastDrawTime < frameInterval) { return true; }
    try {
      // 해상도 변경 감지 (원본 이식)
      if (recordingCanvas.width !== sourceVideo.videoWidth
          || recordingCanvas.height !== sourceVideo.videoHeight) {
        if (sourceVideo.videoWidth > 0 && sourceVideo.videoHeight > 0) {
          recordingCanvas.width = sourceVideo.videoWidth;
          recordingCanvas.height = sourceVideo.videoHeight;
          log('해상도 변경:', recordingCanvas.width + 'x' + recordingCanvas.height);
        }
      }
      // 캔버스에 프레임 그리기
      recordingCtx.drawImage(sourceVideo, 0, 0, recordingCanvas.width, recordingCanvas.height);
      // captureStream(0) 수동 프레임 요청 (원본 v3.7.0 이식)
      if (canvasVideoTrack && canvasVideoTrack.requestFrame) {
        canvasVideoTrack.requestFrame();
      }
      lastDrawTime = timestamp;
    } catch (e) {
      log('drawImage 실패:', e && e.message);
    }
    return true;
  }

  function rafLoop(timestamp) {
    if (!isRecording || isBackgroundTab) { return; }
    if (performDraw(timestamp)) { rafId = requestAnimationFrame(rafLoop); }
  }

  function startBackgroundFallback(frameIntervalMs) {
    if (bgIntervalId) { return; }
    startKeepAliveAudio();
    const interval = Math.max(frameIntervalMs, 33);  // keep-alive 덕에 최소 33ms (약 30fps)
    bgIntervalId = setInterval(() => {
      if (!isRecording) {
        clearInterval(bgIntervalId);
        bgIntervalId = null;
        stopKeepAliveAudio();
        return;
      }
      performDraw(performance.now());
    }, interval);
    log('백그라운드 폴백 드로우 시작 (setInterval ' + interval + 'ms)');
  }

  function handleVisibilityChange() {
    if (!isRecording) { return; }
    isBackgroundTab = document.hidden;
    if (isBackgroundTab) {
      if (rafId) { cancelAnimationFrame(rafId); rafId = null; }
      startBackgroundFallback(1000 / CONFIG.TARGET_FPS);
    } else {
      if (bgIntervalId) { clearInterval(bgIntervalId); bgIntervalId = null; }
      stopKeepAliveAudio();
      rafId = requestAnimationFrame(rafLoop);
    }
  }

  // ===== 드로우 루프 시작 (원본 startCanvasDrawing 이식) =====
  function startCanvasDrawing(video, targetFps) {
    sourceVideo = video;
    videoUnavailableCount = 0;
    lastDrawTime = 0;
    document.addEventListener('visibilitychange', handleVisibilityChange);
    isBackgroundTab = document.hidden;
    if (isBackgroundTab) {
      startBackgroundFallback(1000 / targetFps);
    } else {
      rafId = requestAnimationFrame(rafLoop);
    }
    log('캔버스 드로우 루프 시작 (requestAnimationFrame)');
  }

  // ===== 청크 전송 (아키텍처 차이 — 파이썬 스트리밍, Ruling 4) =====
  // ondataavailable → base64 인코딩 → __soopOnChunk. expose_function 인자는
  // JSON 직렬화 가능 값만 전달되므로 base64 문자열을 사용한다.
  async function handleDataAvailable(event) {
    if (!event.data || event.data.size === 0) { return; }
    inFlightChunks += 1;
    try {
      const buffer = await event.data.arrayBuffer();
      const bytes = new Uint8Array(buffer);
      let binary = '';
      const STEP = 0x8000;  // String.fromCharCode.apply 인자 수 한계 방지
      for (let i = 0; i < bytes.length; i += STEP) {
        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + STEP));
      }
      await window.__soopOnChunk(btoa(binary), event.data.size);
    } catch (e) {
      log('청크 전송 실패:', e && e.message);
      notifyError('청크 전송 실패: ' + (e && e.message));
    } finally {
      inFlightChunks -= 1;
    }
  }

  // ===== 정지 핸드셰이크 =====
  // 진행 중(in-flight) 청크 전송이 모두 끝날 때까지 대기한다 — 파이썬은 이
  // 호출 반환 후에 파트 파일을 마감하므로, 마지막 청크가 현재 파트에 안전하게
  // 기록되려면 이 드레인이 선행되어야 한다.
  async function drainInFlight(timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    while (inFlightChunks > 0 && Date.now() < deadline) {
      await sleep(50);
    }
  }

  // 현재 MediaRecorder 정지(파트 마감용) — 파이썬이 분할/세션 종료 시 호출.
  async function stopCurrentPart() {
    try {
      if (!mediaRecorder || mediaRecorder.state === 'inactive') {
        await drainInFlight(CONFIG.STOP_DRAIN_TIMEOUT);
        try { window.__soopOnStopped(); } catch (e) {}
        return { stopped: true };
      }
      await Promise.race([
        new Promise((resolve) => {
          mediaRecorder.onstop = () => resolve();
          try {
            if (mediaRecorder.state === 'recording') { mediaRecorder.requestData(); }
          } catch (e) {}
          try { mediaRecorder.stop(); } catch (e) { resolve(); }
        }),
        sleep(CONFIG.STOP_TIMEOUT),
      ]);
      await drainInFlight(CONFIG.STOP_DRAIN_TIMEOUT);
      try { window.__soopOnStopped(); } catch (e) {}
      return { stopped: true };
    } catch (e) {
      log('정지 실패:', e && e.message);
      try { window.__soopOnStopped(); } catch (e2) {}
      return { stopped: false };
    }
  }

  // ===== MediaRecorder 생성/시작 =====
  function createRecorder(stream) {
    const options = {
      mimeType: currentMimeType,
      videoBitsPerSecond: CONFIG.VIDEO_BITRATE,
      audioBitsPerSecond: CONFIG.AUDIO_BITRATE,
    };
    mediaRecorder = new MediaRecorder(stream, options);
    mediaRecorder.ondataavailable = handleDataAvailable;
    mediaRecorder.onerror = (event) => {
      log('MediaRecorder 오류:', event && event.error && event.error.message);
      notifyError('MediaRecorder 오류: '
        + (event && event.error ? event.error.message : '알 수 없음'));
    };
    mediaRecorder.start(CONFIG.TIMESLICE);  // 타임슬라이스 — 주기적 청크 발생 (원본 이식)
    log('MediaRecorder 시작 — 코덱:', currentMimeType);
  }

  // ===== 캔버스 스트림 검증/재생성 (원본 ensureValidCanvasStream 이식) =====
  function recreateCanvasStream() {
    if (!recordingCanvas) { return false; }
    try {
      canvasStream = recordingCanvas.captureStream(0);  // 수동 프레임 모드
      canvasVideoTrack = canvasStream.getVideoTracks()[0];
      if (audioDest) {
        const audioTrack = audioDest.stream.getAudioTracks()[0];
        if (audioTrack && audioTrack.readyState === 'live') {
          canvasStream.addTrack(audioTrack);
        } else {
          log('오디오 트랙 무효 — 영상만 계속');
        }
      }
      return true;
    } catch (e) {
      log('캔버스 스트림 재생성 실패:', e && e.message);
      return false;
    }
  }

  function ensureValidCanvasStream() {
    if (!canvasStream) { return recreateCanvasStream(); }
    const hasLiveVideo = canvasStream.getVideoTracks().some((t) => t.readyState === 'live');
    if (!hasLiveVideo) { return recreateCanvasStream(); }
    if (audioDest && !canvasStream.getAudioTracks().some((t) => t.readyState === 'live')) {
      const audioTrack = audioDest.stream.getAudioTracks()[0];
      if (audioTrack && audioTrack.readyState === 'live') {
        canvasStream.getAudioTracks().forEach((t) => {
          try { canvasStream.removeTrack(t); } catch (e) {}
        });
        canvasStream.addTrack(audioTrack);
      }
    }
    return true;
  }

  // ===== 녹화 시작 (원본 startRecording 이식) =====
  async function start() {
    if (isRecording) { return { started: false, reason: 'already_recording' }; }
    try {
      // 1) 비디오 탐색 + 로딩 대기 (원본 v3.5.16 강화 로직 이식)
      let video = findVideoElement();
      if (!video) {
        video = await waitForVideo(CONFIG.VIDEO_LOAD_TIMEOUT);
        if (!video) { throw new Error('비디오 요소를 찾을 수 없습니다'); }
      }
      if (video.readyState < 2) {
        await new Promise((resolve, reject) => {
          const timer = setTimeout(
            () => reject(new Error('비디오 로딩 타임아웃')),
            CONFIG.VIDEO_LOAD_TIMEOUT
          );
          video.addEventListener('loadeddata', () => { clearTimeout(timer); resolve(); }, { once: true });
        });
      }
      if (video.paused) {
        try { await video.play(); } catch (e) { log('자동재생 실패 — 녹화 계속:', e && e.message); }
        await sleep(500);
      }
      log('비디오 확보:', video.videoWidth + 'x' + video.videoHeight);
      // 2) 캔버스 + 수동 프레임 스트림 (원본 v3.7.0 — captureStream(0))
      if (!setupCanvas(video)) { throw new Error('캔버스 설정 실패'); }
      canvasStream = recordingCanvas.captureStream(0);
      canvasVideoTrack = canvasStream.getVideoTracks()[0];
      // 3) 드로우 루프 — isRecording을 먼저 세팅 (원본 v3.7.0 순서)
      isRecording = true;
      attachVideoEndWatcher(video);
      startCanvasDrawing(video, CONFIG.TARGET_FPS);
      await sleep(200);  // 원본: 첫 프레임 드로우 대기
      // 4) 오디오 트랙 합성
      const audioTrack = await getOrCreateAudioTrack(video);
      if (audioTrack) { canvasStream.addTrack(audioTrack); log('오디오 트랙 합성 완료'); }
      else { log('오디오 확보 실패 — 영상만 녹화'); }
      // 5) MediaRecorder 시작
      currentMimeType = getBestMimeType();
      createRecorder(canvasStream);
      return { started: true, mimeType: currentMimeType };
    } catch (e) {
      log('녹화 시작 실패:', e && e.message);
      isRecording = false;
      cleanup();
      notifyError('녹화 시작 실패: ' + (e && e.message));
      return { started: false, reason: e && e.message };
    }
  }

  // ===== 다음 파트 시작 (분할 — 새 MediaRecorder, 새 WebM 헤더) =====
  // 원본 splitWithRecorderRestart의 재시작 파트 이식: 캔버스/스트림은 재사용하고
  // MediaRecorder만 새로 만든다 — 각 파트가 독립 재생 가능한 완결 WebM이 된다.
  async function startNextPart() {
    if (!isRecording) { return { started: false, reason: 'not_recording' }; }
    if (!ensureValidCanvasStream()) {
      notifyError('캔버스 스트림 재생성 실패 — 녹화 중단');
      return { started: false, reason: 'stream_invalid' };
    }
    if (!currentMimeType) { currentMimeType = getBestMimeType(); }
    createRecorder(canvasStream);
    log('다음 파트 녹화 시작 (새 WebM 헤더)');
    return { started: true };
  }

  // ===== 정리 =====
  function cleanup() {
    isRecording = false;
    if (rafId) { cancelAnimationFrame(rafId); rafId = null; }
    if (bgIntervalId) { clearInterval(bgIntervalId); bgIntervalId = null; }
    stopKeepAliveAudio();
    canvasVideoTrack = null;
    isBackgroundTab = false;
    if (canvasStream) {
      canvasStream.getVideoTracks().forEach((t) => { try { t.stop(); } catch (e) {} });
      canvasStream = null;
    }
    cleanupCanvas();
    // 오디오: 녹화용 연결만 해제 (원본 v5.4.7 — audioSource→destination 유지)
    if (audioSource && audioDest) { try { audioSource.disconnect(audioDest); } catch (e) {} }
    if (audioDest) {
      try { audioDest.stream.getTracks().forEach((t) => t.stop()); } catch (e) {}
      audioDest = null;
    }
    sourceVideo = null;
    mediaRecorder = null;
    videoUnavailableCount = 0;
    log('캡처 리소스 정리 완료');
  }

  // ===== 전환 회복 판정 (D-8 — 파이썬 회복 루프의 재개 프로브) =====
  function videoPlaying() {
    const v = sourceVideo || findVideoElement();
    return !!(v && !v.paused && !v.ended && v.videoWidth > 0);
  }

  // ===== 공개 인터페이스 (파이썬이 evaluate로 호출) =====
  window.__SOOP_RECORDER__ = {
    start: start,
    stopCurrentPart: stopCurrentPart,
    startNextPart: startNextPart,
    cleanup: cleanup,
    videoPlaying: videoPlaying,
    getStatus: () => ({
      isRecording: isRecording,
      mimeType: currentMimeType,
      inFlightChunks: inFlightChunks,
    }),
  };
})();
"""

# ── 파이썬 → JS 호출 스크립트 (expose_function 브리지로 JS가 호출됨) ─────
_JS_START = "() => window.__SOOP_RECORDER__.start()"
_JS_STOP_CURRENT = "() => window.__SOOP_RECORDER__.stopCurrentPart()"
_JS_START_NEXT = "() => window.__SOOP_RECORDER__.startNextPart()"
_JS_CLEANUP = "() => window.__SOOP_RECORDER__.cleanup()"
_JS_VIDEO_RESUMED_PROBE = "() => window.__SOOP_RECORDER__.videoPlaying()"


class RecordingTimeoutError(Exception):
    """페이지/비디오가 응답 시간(RESPONSE_TIMEOUT_SECONDS) 내에 준비되지 않은 경우."""


def _read_positive_int_env(name: str) -> int | None:
    """env에서 양의 정수 읽기 — 불량값은 None(기본값 사용)."""
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def mb_to_bytes(size_mb: int) -> int:
    """MB → 바이트 환산 (분할 임계값 계산용)."""
    return int(size_mb) * MB


def sanitize_bj_id(bj_id: str) -> str:
    """파일명에 안전하지 않은 문자 치환 — 파트명이 디렉터리 탈출하지 않게 한다.

    SOOP 채널 ID는 업스트림(validate_clean_id)에서 URL 세그먼트 안전 문자로
    검증되지만, 워커는 큐 메시지를 직접 소비하므로 방어적으로 치환한다.
    """
    return re.sub(r"[^\w.-]", "_", bj_id)


def build_part_base_name(bj_id: str, now: datetime | None = None) -> str:
    """세션 base 이름 생성 — soop_<bj_id>_<YYYYMMDD_HHMMSS> (Ruling 3).

    타임스탬프는 세션 시작 시각이며, 호출부(세션 생성)에서 1회만 생성해
    세션 전체 파트가 동일 base를 공유한다.
    """
    timestamp = (now if now is not None else datetime.now()).strftime("%Y%m%d_%H%M%S")
    return f"soop_{sanitize_bj_id(bj_id)}_{timestamp}"


def build_part_filename(base_name: str, part_number: int) -> str:
    """파트 파일명 — <base>_part<N>.webm (merger._gather_soop_parts glob 호환).

    분할 안 된 1파일 녹화도 _part1 접미를 붙인다(T7 변환·병합 파이프라인 균일성).
    """
    if part_number < 1:
        raise ValueError("part_number는 1 이상이어야 합니다")
    return f"{base_name}_part{part_number}.webm"


def build_part_path(output_dir: str, base_name: str, part_number: int) -> str:
    """파트 전체 경로 생성 — 출력 디렉터리 + <base>_part<N>.webm."""
    return os.path.join(output_dir, build_part_filename(base_name, part_number))


# 녹화 시간 상한 (검수 I9) — 단위 혼동값(7200000초 등)이 탭을 수개월 점유하는 것을 차단
MAX_RECORDING_SECONDS = 86400  # 24시간


def parse_request(raw: bytes | str) -> dict | None:
    """Redis 큐 메시지 파싱·검증 (순수 함수 — Ruling 8).

    필수 키: platform(=="soop"), id, output_dir, duration_seconds.
    선택 키: split_size_mb(세션 분할 크기 오버라이드 — 불량값은 None 폴백).
    잘못된 메시지는 None을 반환하고 호출부가 로그를 남겨 버린다(워커 크래시 금지).
    """
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        message = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(message, dict):
        return None
    if message.get("platform") != "soop":
        return None

    bj_id = message.get("id")
    if not isinstance(bj_id, str) or not bj_id.strip():
        return None

    # 정지 제어 메시지 (P2) — action 없으면 기존 녹화 요청, "stop"이면 정지 지시.
    # 미지원 action은 불량 메시지로 버린다 (워커 크래시 금지).
    action = message.get("action", "record")
    if action == "stop":
        stop_recording_id = message.get("recording_id")
        if stop_recording_id is not None and not isinstance(stop_recording_id, str):
            return None
        return {
            "action": "stop",
            "bj_id": bj_id.strip(),
            "recording_id": stop_recording_id,
        }
    if action != "record":
        return None

    output_dir = message.get("output_dir")
    if not isinstance(output_dir, str) or not output_dir.strip():
        return None
    # 큐 신뢰경계 (검수 I9) — output_dir는 공유 OUTPUT_DIR 루트 안이어야 한다.
    # remuxer.py의 realpath 감시디렉터리 검증과 동일 기준. env 미설정 환경은 기존 동작 유지.
    root = os.environ.get("OUTPUT_DIR", "")
    if root:
        real = os.path.realpath(output_dir)
        real_root = os.path.realpath(root)
        if real != real_root and not real.startswith(real_root + os.sep):
            return None

    duration_raw = message.get("duration_seconds")
    if isinstance(duration_raw, bool):
        return None
    try:
        duration = float(duration_raw)
    except (TypeError, ValueError):
        return None
    if duration <= 0 or duration > MAX_RECORDING_SECONDS:
        return None

    split_raw = message.get("split_size_mb")
    split_size_mb: int | None = None
    if split_raw is not None and not isinstance(split_raw, bool):
        try:
            candidate = int(split_raw)
        except (TypeError, ValueError):
            candidate = None
        if candidate is not None and candidate >= 1:
            split_size_mb = candidate

    # 쿠키(Playwright add_cookies 형식) — 19+ 성인 인증 방송용(옵션, D-6/19금)
    cookies = message.get("cookies")
    if cookies is not None and not isinstance(cookies, list):
        return None

    # 녹화 ID(옵션, 티켓 B1) — 발행 앱이 결과 소유 판별에 쓴다. 형식만 검증.
    recording_id = message.get("recording_id")
    if recording_id is not None and (not isinstance(recording_id, str) or not recording_id.strip()):
        return None

    return {
        "bj_id": bj_id.strip(),
        "output_dir": output_dir,
        "duration_seconds": duration,
        "split_size_mb": split_size_mb,
        "cookies": cookies,
        "recording_id": recording_id.strip() if isinstance(recording_id, str) else None,
        **({"keyed_result": True} if recording_id and message.get("keyed_result") is True else {}),
    }


def build_playwright_cookies(cookie_dict: dict[str, str] | None) -> list[dict]:
    """저장소 쿠키 딕셔너리를 Playwright add_cookies 형식으로 변환한다.

    SOOP 인증 쿠키는 구·신 도메인(.sooplive.co.kr/.sooplive.com) 양쪽에
    설정해야 성인 인증 게이트가 통과된다(2026-11-17 도메인 이행 중 실측).
    """
    cookies: list[dict] = []
    for name, value in (cookie_dict or {}).items():
        for domain in (".sooplive.co.kr", ".sooplive.com"):
            cookies.append({"name": str(name), "value": str(value), "domain": domain, "path": "/"})
    return cookies


class ByteCounter:
    """파트별 청크 바이트 누적기 (순수 클래스 — 분할 임계 판정, Ruling 4/12g).

    현재 파트에 기록된 바이트를 추적하고 분할 기준 도달 여부를 판정한다.
    임계 도달 후 분할이 완료되면 reset()으로 다음 파트 기준으로 초기화한다.
    """

    def __init__(self, threshold_bytes: int) -> None:
        if threshold_bytes <= 0:
            raise ValueError("threshold_bytes는 양수여야 합니다")
        self.threshold_bytes = threshold_bytes
        self._bytes = 0

    @property
    def current(self) -> int:
        """현재까지 누적된 바이트."""
        return self._bytes

    def add(self, count: int) -> int:
        """바이트 누적 — 누적 후 총량을 반환한다."""
        if count < 0:
            raise ValueError("count는 음수일 수 없습니다")
        self._bytes += count
        return self._bytes

    def reached_threshold(self) -> bool:
        """분할 기준(임계값) 도달 여부 — 경계값(정확히 같음) 포함."""
        return self._bytes >= self.threshold_bytes

    def reset(self) -> None:
        """새 파트 시작 시 누적값 초기화."""
        self._bytes = 0


@dataclass
class _RecordingSession:
    """녹화 세션 상태 — 채널 1개 = 세션 1개 = 브라우저 context 1개.

    파트 번호·카운터·파일 핸들은 세션 소유이며, 분할 시 part_number만 증가하고
    base_name(타임스탬프)은 세션 시작 시 1회 생성 값으로 고정된다(Ruling 3).
    """

    bj_id: str
    output_dir: str
    duration_seconds: float
    split_size_mb: int
    base_name: str
    counter: ByteCounter
    recording_id: str | None = None  # 발행 앱의 결과 소유 판별용(티켓 B1)

    part_number: int = 1
    parts: list[str] = field(default_factory=list)
    current_path: str | None = None
    current_file: BinaryIO | None = None
    end_reason: str | None = None
    error_message: str | None = None
    split_pending: bool = False
    split_task: asyncio.Task | None = None
    timer_task: asyncio.Task | None = None
    page: Any = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    stop_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def request_end(self, reason: str) -> None:
        """세션 종료 요청 — 타이머/방송 종료/수동 정지 3종이 호출 (Ruling 9)."""
        if self.end_reason is None:
            self.end_reason = reason
        self.done.set()


class SoopBrowserWorker:
    """SOOP 브라우저 녹화 워커 — Redis 큐 소비 + Playwright Canvas 캡처.

    생명주기: run()이 Redis BLPOP 루프를 돌며 요청을 녹화 태스크로 스폰하고,
    각 태스크가 start_recording()으로 세션을 수행한 뒤 결과를 발행한다.
    생성자는 브라우저/Redis에 접촉하지 않는다(지연 임포트 규율, Ruling 1).
    """

    # 브라우저 응답 상한(초) — 페이지 로드/비디오 대기에 적용 (Ruling 9)
    RESPONSE_TIMEOUT_SECONDS = 60
    # 전환(광고→본방송) 후 재개 대기 상한(초) — 초과 시 실제 종료로 판정 (D-8)
    MEDIA_TRANSITION_WAIT_SECONDS = 90
    # 파트 전환 대기(초) — SOOPtalking SPLIT_TRANSITION_DELAY(300ms)와 동일
    SPLIT_TRANSITION_DELAY_SECONDS = 0.3
    # JS 정지/재개 호출 상한(초) — 페이지 무응답 시 세션이 영구 걸리지 않게
    RECORDER_CONTROL_TIMEOUT_SECONDS = 20
    DEFAULT_MAX_TABS = 4
    DEFAULT_SPLIT_SIZE_MB = 500
    # SOOPtalking 원본과 동일한 보정 규칙: 100MB 미만 분할값은 무효로 본다
    MIN_SPLIT_SIZE_MB = 100

    def __init__(
        self,
        max_tabs: int | None = None,
        split_size_mb: int | None = None,
        redis_url: str | None = None,
    ) -> None:
        """우선순위: 명시적 인자 > env(SOOP_MAX_TABS/SOOP_SPLIT_SIZE_MB) > 기본값.

        compose(soop_worker 서비스)가 env을 주입한다 — 워커는 큐 메시지 대신
        자체 env을 분할 기본값으로 사용한다.
        """
        env_tabs = _read_positive_int_env("SOOP_MAX_TABS")
        self.max_tabs = (
            max_tabs
            if max_tabs is not None
            else (env_tabs if env_tabs is not None else self.DEFAULT_MAX_TABS)
        )
        env_split = _read_positive_int_env("SOOP_SPLIT_SIZE_MB")
        self._split_size_mb = (
            split_size_mb
            if split_size_mb is not None
            else (env_split if env_split is not None else self.DEFAULT_SPLIT_SIZE_MB)
        )
        self._redis_url = redis_url or os.environ.get("REDIS_URL", "redis://localhost:6379/0")
        self._active_tabs: set[str] = set()
        self._completed_parts: dict[str, list[str]] = {}
        self._sessions: dict[str, _RecordingSession] = {}
        self._tasks: set[asyncio.Task] = set()
        self._browser: Any = None
        self._playwright: Any = None
        self._shutdown = False

    # ── 순수 접근자/판정 (호스트 단위 테스트 대상) ──────────────────────

    def _can_start_new(self) -> bool:
        """동시 녹화 탭 상한 판정 (Ruling 7) — 초과 요청은 큐에서 대기한다."""
        return len(self._active_tabs) < self.max_tabs

    def get_output_extension(self) -> str:
        """출력 확장자 — Canvas captureStream은 WebM 컨테이너로만 기록된다."""
        return ".webm"

    def get_split_size_mb(self) -> int:
        """워커 기본 분할 크기(MB) — 기본 500 (SOOPtalking 원본 방식)."""
        return self._split_size_mb

    def resolve_split_size(self, value: int | None) -> int:
        """세션 분할 크기 결정 — 메시지 오버라이드 > 워커 기본값 (Ruling 8/12f).

        메시지 값이 최소(MIN_SPLIT_SIZE_MB) 미만이면 무효로 간주해 기본값을
        사용한다(SOOPtalking 원본과 동일한 보정 규칙).
        """
        if value is None:
            return self._split_size_mb
        try:
            candidate = int(value)
        except (TypeError, ValueError):
            return self._split_size_mb
        if candidate < self.MIN_SPLIT_SIZE_MB:
            return self._split_size_mb
        return candidate

    def request_shutdown(self) -> None:
        """SIGTERM/SIGINT 처리 — 메인 루프가 다음 폴링에서 빠져나간다."""
        logger.info("[SOOP워커] 종료 요청 수신 — 진행 중 녹화 마감 후 종료")
        self._shutdown = True

    # ── Redis 메인 루프 (Ruling 7) ─────────────────────────────────────

    async def run(self) -> None:
        """워커 메인 루프 — BLPOP으로 요청을 1개씩 꺼내 녹화 태스크로 스폰한다."""
        import redis.asyncio as aioredis  # 지연 임포트 (Ruling 1)

        client = aioredis.from_url(self._redis_url, decode_responses=False)
        logger.info(
            f"[SOOP워커] 대기 시작 — 요청 큐={REQUEST_QUEUE}, 결과 큐={RESULT_QUEUE}, "
            f"최대 탭={self.max_tabs}, 분할 기준={self.get_split_size_mb()}MB"
        )
        try:
            while not self._shutdown:
                try:
                    item = await client.blpop(REQUEST_QUEUE, timeout=1)
                except Exception as exc:
                    logger.error(f"[SOOP워커] Redis 오류 — 5초 후 재시도: {exc}")
                    await asyncio.sleep(5)
                    continue
                if item is None:
                    continue
                _, raw = item
                request = parse_request(raw)
                if request is None:
                    # 불량 메시지는 로그만 남기고 버림 — 워커 크래시 금지 (Ruling 8)
                    logger.warning(f"[SOOP워커] 불량 요청 무시: {str(raw)[:200]!r}")
                    continue
                if request.get("action") == "stop":
                    # 정지 제어 메시지 (P2) — 중복/탭 체크보다 우선 처리한다:
                    # 녹화 중인 채널의 정지가 큐 끝 재삽입 루프로 밀리면 안 된다.
                    await self._handle_stop_request(request["bj_id"], request.get("recording_id"))
                    continue
                bj_id = request["bj_id"]
                if bj_id in self._active_tabs:
                    # 이미 녹화 중인 채널 — 중복 녹화 방지, 큐 끝으로 재삽입
                    logger.warning(f"[{bj_id}] 이미 녹화 중 — 요청을 큐 끝으로 미룸")
                    await client.rpush(REQUEST_QUEUE, raw)
                    await asyncio.sleep(1.0)
                    continue
                if not self._can_start_new():
                    # 탭 상한 초과 — 메시지를 큐에 되돌려 자연 대기시킨다 (Ruling 7)
                    logger.info(f"[{bj_id}] 탭 상한({self.max_tabs}) — 큐 대기로 재삽입")
                    await client.rpush(REQUEST_QUEUE, raw)
                    await asyncio.sleep(0.5)
                    continue
                # 티켓 B2 — 탭 여유 확인 후 원자 인수 전이가 성공했을 때만 작업을
                # 시작한다. 취소되었거나 상태가 없거나 확인 불가한 요청은 폐기한다 —
                # 앱이 폴백 녹화를 시작했을 수 있어 중복 녹화를 막는 안전판이다.
                recording_id = request.get("recording_id")
                if recording_id:
                    outcome = await self._try_accept_request(client, bj_id, recording_id)
                    if outcome != "accepted":
                        logger.warning(
                            f"[{bj_id}] 인수 전이 실패({outcome}) — 요청 폐기(작업/파일 생성 없음)"
                        )
                        continue
                # 동기적으로 탭 점유 표시 — 태스크 스폰 전에 중복/초과 판정이
                # 일관되게 이루어져야 한다(비동기 스폰 경로 제거).
                self._active_tabs.add(bj_id)
                task = asyncio.create_task(self._handle_request(client, request))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        finally:
            try:
                if self._sessions:
                    logger.info(f"[SOOP워커] 종료 — 진행 중 녹화 {len(self._sessions)}개 마감")
                    for session in list(self._sessions.values()):
                        session.request_end("shutdown")
                if self._tasks:
                    await asyncio.wait(self._tasks, timeout=30)
            finally:
                with contextlib.suppress(Exception):
                    await client.aclose()

    async def _try_accept_request(self, client: Any, bj_id: str, recording_id: str) -> str:
        """pending → accepted 원자 전이 — 'accepted'일 때만 녹화를 시작한다.

        반환값: 'accepted'(성공) / 'cancelled'(앱이 취소한 요청) / 'missing'·
        'corrupt'·'mismatch'(상태 없음·불량 — 오래된 요청) / 'error'(Redis 오류).
        accepted 외 전부 폐기 대상이다. 녹화 ID가 있는 요청에만 호출한다(구형
        메시지는 상태 키가 없어 기존 동작을 유지한다 — 티켓 B1 호환).
        """
        try:
            result = await client.eval(
                STATE_TRANSITION_LUA,
                1,
                f"{SOOP_STATE_KEY_PREFIX}{recording_id}",
                recording_id,
                "accepted",
            )
            # 실 Redis 클라이언트(decode_responses=False)는 bytes로 돌려준다 —
            # b'accepted'를 그대로 비교하면 유효 요청이 폐기되므로 정규화한다.
            return result.decode("utf-8") if isinstance(result, bytes) else result
        except Exception as exc:
            logger.error(f"[{bj_id}] 인수 전이 Redis 오류 — 요청 폐기: {exc}")
            return "error"

    async def _handle_request(self, client: Any, request: dict) -> None:
        """요청 1건 처리 — 녹화 수행 + 결과 큐 발행(오류도 결과로 통지)."""
        bj_id = request["bj_id"]
        recording_id = request.get("recording_id")
        keyed = bool(recording_id and request.get("keyed_result"))
        try:
            parts = await self.start_recording(
                bj_id=bj_id,
                output_dir=request["output_dir"],
                duration_seconds=request["duration_seconds"],
                split_size_mb=request.get("split_size_mb"),
                cookies=request.get("cookies"),
                recording_id=recording_id,
            )
            # 티켓 C — 발행 유실 대비 완료 기록을 먼저 원자 저장한다.
            # 큐 등록과 달리 디스크 기록은 앱 재시작 후에도 남는 회수 근거다.
            if recording_id and parts:
                write_done_record(request["output_dir"], recording_id, bj_id, parts)
            # 완료 통지 (Ruling 3) — 앱은 parts 경로에서 base를 파생한다
            await self._publish(
                client,
                {
                    "status": "completed",
                    "bj_id": bj_id,
                    "parts": parts,
                    **({"recording_id": recording_id} if recording_id else {}),
                },
                keyed=keyed,
            )
            logger.info(f"[{bj_id}] 녹화 완료 — 파트 {len(parts)}개")
        except RecordingTimeoutError as exc:
            # 60초 무응답 — 앱이 회복 가능한 표준 오류 통지 (Ruling 9)
            logger.error(f"[{bj_id}] 응답 타임아웃: {exc}")
            await self._publish(
                client,
                {
                    "status": "error",
                    "bj_id": bj_id,
                    "reason": "timeout",
                    **({"recording_id": recording_id} if recording_id else {}),
                },
                keyed=keyed,
            )
        except Exception as exc:
            logger.error(f"[{bj_id}] 녹화 실패: {exc}")
            await self._publish(
                client,
                {
                    "status": "error",
                    "bj_id": bj_id,
                    "reason": str(exc)[:200],
                    **({"recording_id": recording_id} if recording_id else {}),
                },
                keyed=keyed,
            )
        finally:
            self._active_tabs.discard(bj_id)

    async def _publish(self, client: Any, payload: dict, *, keyed: bool = False) -> None:
        """신규 요청은 녹화별 단일 결과, 구형 요청만 공용 큐에 발행한다."""
        try:
            raw = json.dumps(payload, ensure_ascii=False)
            if keyed:
                key = recording_result_key(payload["bj_id"], payload["recording_id"])
                await client.set(key, raw, ex=RESULT_TTL_SECONDS, nx=True)
            else:
                await client.rpush(RESULT_QUEUE, raw)
        except Exception as exc:
            logger.error(f"[SOOP워커] 결과 발행 실패: {exc}")

    # ── 녹화 세션 (Playwright — 전부 지연 임포트 경로) ──────────────────

    async def start_recording(
        self,
        bj_id: str,
        output_dir: str,
        duration_seconds: float,
        split_size_mb: int | None = None,
        cookies: list[dict] | None = None,
        recording_id: str | None = None,
    ) -> list[str]:
        """단일 채널 녹화 세션 수행 — 완료된 WebM 파트 경로 목록을 반환한다.

        세션 base 이름(타임스탬프)은 이 지점에서 1회만 생성한다(Ruling 3).
        종료 조건 3종(Ruling 9): duration_seconds 타이머 / 비디오 ended /
        stop_recording(). 방송 종료 등으로 파트가 이미 기록된 채 오류가 발생하면
        오류를 올리지 않고 기록된 파트를 반환해 데이터를 회수한다.
        """
        split_mb = self.resolve_split_size(split_size_mb)
        session = _RecordingSession(
            bj_id=bj_id,
            output_dir=output_dir,
            duration_seconds=float(duration_seconds),
            split_size_mb=split_mb,
            base_name=build_part_base_name(bj_id),
            counter=ByteCounter(mb_to_bytes(split_mb)),
            recording_id=recording_id,
        )
        os.makedirs(session.output_dir, exist_ok=True)
        self._sessions[bj_id] = session
        self._completed_parts[bj_id] = session.parts
        logger.info(
            f"[{bj_id}] 녹화 세션 시작 — URL={SOOP_CHANNEL_URL.format(bj_id)}, "
            f"분할={split_mb}MB, 시간 제한={duration_seconds}초"
        )
        context: Any = None
        try:
            browser = await self._get_browser()
            context = await browser.new_context(
                user_agent=BROWSER_USER_AGENT,
                locale="ko-KR",
                timezone_id="Asia/Seoul",
                viewport={"width": 1920, "height": 1080},
            )
            if cookies:
                # 19+ 성인 인증 방송용 — 페이지 오픈 전에 주입해야 게이트가 통과된다
                await context.add_cookies(cookies)
                logger.info(f"[{bj_id}] 쿠키 {len(cookies)}개 주입")
            page = await context.new_page()
            session.page = page
            # 크래시/소멸 감시를 컨텍스트 생성 직후 배선 — 무감시 시 duration까지 탭 점유
            self._attach_page_watchers(page, context, session)
            await self._install_page_bridge(page, session)
            try:
                # 페이지 로드 + 비디오 대기 + 녹화 개시에 응답 시간 상한 적용 (Ruling 9)
                await asyncio.wait_for(
                    self._open_channel_and_start(page, session),
                    timeout=self.RESPONSE_TIMEOUT_SECONDS,
                )
            except TimeoutError as exc:
                raise RecordingTimeoutError(
                    f"{self.RESPONSE_TIMEOUT_SECONDS}초 내 브라우저/비디오 준비 안 됨"
                ) from exc
            session.timer_task = asyncio.create_task(self._duration_timer(session))
            await session.done.wait()  # 3종 종료 조건 대기
            await self._end_recording(session)
            if not session.parts and session.error_message:
                raise RuntimeError(session.error_message)
            logger.info(
                f"[{bj_id}] 녹화 세션 종료({session.end_reason}) — 파트 {len(session.parts)}개"
            )
            return list(session.parts)
        finally:
            if session.timer_task is not None:
                session.timer_task.cancel()
            await self._close_current_part(session)  # 실패 경로에서도 핸들/빈 파트 정리
            if context is not None:
                with contextlib.suppress(Exception):
                    await context.close()
            self._sessions.pop(bj_id, None)
            self._completed_parts.pop(bj_id, None)

    async def _pin_stream_quality(self, page: Any, bj_id: str) -> None:
        """플레이어 화질을 1080p로 고정 — ABR 자동 선택에 의한 저화질 녹화 방지.

        캡처 캔버스가 video.videoWidth를 따르므로 캡처 JS 주입 전에 실행해
        1080p 전환이 캔버스 설정보다 먼저 끝나도록 한다. 실패해도 녹화는
        계속해야 하므로 예외를 올리지 않는다.
        """
        try:
            result = await page.evaluate(PIN_QUALITY_JS)
            logger.info(f"[{bj_id}] 화질 고정 결과: {result}")
        except Exception as exc:  # 셀렉터 변경 등 — auto 모드로 계속
            logger.warning(f"[{bj_id}] 화질 고정 실패(자동 모드로 계속): {exc}")

    async def _open_channel_and_start(self, page: Any, session: _RecordingSession) -> None:
        """방송 페이지 오픈 → 캡처 JS 주입 → 첫 파트 녹화 개시."""
        url = SOOP_CHANNEL_URL.format(session.bj_id)
        timeout_ms = self.RESPONSE_TIMEOUT_SECONDS * 1000
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        await page.wait_for_selector("video", timeout=timeout_ms)
        await self._pin_stream_quality(page, session.bj_id)
        await page.evaluate(CAPTURE_JS)
        await self._begin_part(session, _JS_START, propagate=True)

    async def _install_page_bridge(self, page: Any, session: _RecordingSession) -> None:
        """page.expose_function 브리지 설치 — JS→Python 청크/종료/오류 채널 (Ruling 4).

        expose_function 바인딩은 내비게이션 이후에도 유지되므로 goto 전에 설치한다.
        """

        async def on_chunk(b64: str, size: int) -> None:
            await self._handle_chunk(session, b64, size)

        async def on_ended(reason: str) -> None:
            await self._on_ended(session, reason)

        async def on_error(message: str) -> None:
            await self._on_error(session, message)

        async def on_stopped() -> None:
            await self._on_stopped(session)

        await page.expose_function("__soopOnChunk", on_chunk)
        await page.expose_function("__soopOnEnded", on_ended)
        await page.expose_function("__soopOnError", on_error)
        await page.expose_function("__soopOnStopped", on_stopped)

    def _attach_page_watchers(self, page: Any, context: Any, session: _RecordingSession) -> None:
        """페이지 크래시/소멸 감시 배선 — 세션 즉시 회수(fail-fast, fix round 1).

        페이지가 크래시/소멸하면 주입 JS의 ended 감지도 함께 소실되어 세션이
        duration 타이머까지(수 시간) 탭을 점유한다 — 4탭 환경에서 워커 수용
        능력 마비로 이어진다. 세 이벤트를 request_end("error")로 연결한다.
        정상 종료 정리 중 발화하는 context/page close 이벤트는 _on_page_lost의
        종료 가드가 무시한다(request_end 자체도 idempotent).
        """
        page.on("crash", lambda _page: self._on_page_lost(session, "페이지 크래시"))
        page.on("close", lambda _page: self._on_page_lost(session, "페이지 소멸"))
        context.on("close", lambda _context: self._on_page_lost(session, "브라우저 컨텍스트 종료"))

    def _on_page_lost(self, session: _RecordingSession, event: str) -> None:
        """크래시/소멸 감지 — 세션을 오류로 회수 마감한다 (idempotent 가드 포함)."""
        if session.done.is_set():
            # 이미 종료된 세션(정상 종료 후 정리 중 발화 등) — 상태 불변
            return
        logger.error(f"[{session.bj_id}] {event} 감지 — 세션 회수(오류)")
        session.error_message = event
        session.request_end("error")

    async def _get_browser(self) -> Any:
        """Chromium 인스턴스 지연 확보 — 세션마다 독립 context를 배정한다.

        Playwright import/launch는 이 메서드 내부에서만 발생한다(Ruling 1).
        """
        from playwright.async_api import async_playwright  # 지연 임포트 (Ruling 1)

        if self._browser is None or not self._browser.is_connected():
            if self._browser is not None:
                with contextlib.suppress(Exception):
                    await self._browser.close()
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            # non-root + seccomp 환경: --no-sandbox 필수, headless (Ruling 6)
            self._browser = await self._playwright.chromium.launch(
                args=list(CHROMIUM_LAUNCH_ARGS), headless=True
            )
            logger.info(f"[SOOP워커] Chromium 기동 — args={CHROMIUM_LAUNCH_ARGS}, headless=True")
        return self._browser

    async def _evaluate_guarded(
        self, page: Any, script: str, timeout: float, *, propagate: bool = False
    ) -> Any:
        """JS evaluate 래퍼 — 상한 시간과 (기본) 예외 삼킴으로 세션이 영구 걸리지 않게.

        propagate=True(첫 녹화 시작)면 예외를 그대로 올려 워커가 error 결과를
        발행하게 한다. 분할/종료 경로는 삼켜서 이미 기록된 파트라도 회수한다.
        """
        try:
            return await asyncio.wait_for(page.evaluate(script), timeout=timeout)
        except Exception as exc:
            if propagate:
                raise
            logger.warning(f"[SOOP워커] JS 호출 실패(무시하고 계속): {script[:60]}… — {exc}")
            return None

    async def _begin_part(
        self, session: _RecordingSession, start_script: str, *, propagate: bool = False
    ) -> str:
        """새 파트 파일을 열고(먼저!) MediaRecorder를 시작한다.

        파일을 먼저 열어야 시작 직후 도착하는 첫 청크가 유실되지 않는다.
        JS 시작 결과가 started=false면 실패로 처리한다 — 첫 파트는 예외로
        올리고(propagate), 분할 경로는 _split_part가 잡아 세션을 안전 마감한다.
        """
        part_path = build_part_path(session.output_dir, session.base_name, session.part_number)
        # 파일 핸들은 세션 수명 동안 열어 두어야 청크가 계속 기록된다.
        # 마감은 _close_current_part가 담당한다(with 블록은 세션 생명주기와 맞지 않음).
        if not integrity.protect(
            os.getenv("OUTPUT_DIR") or session.output_dir, part_path, "recording"
        ):
            raise RuntimeError("녹화 경로 보호 실패")
        session.current_file = open(part_path, "xb")  # noqa: SIM115
        session.current_path = part_path
        session.counter.reset()
        timeout = (
            self.RESPONSE_TIMEOUT_SECONDS if propagate else self.RECORDER_CONTROL_TIMEOUT_SECONDS
        )
        result = await self._evaluate_guarded(
            session.page, start_script, timeout, propagate=propagate
        )
        # 시작 실패 판정(fix round 1): 결과가 None(예외 삼켜짐/undefined)이거나
        # started 플래그가 거짓이면 레코더가 기동되지 않은 것이다. 이를 무시하면
        # 이후 청크가 없는 침묵 절단이 짧은 파트 목록으로 completed 발행된다.
        if not isinstance(result, dict) or not result.get("started"):
            reason = result.get("reason") if isinstance(result, dict) else None
            raise RuntimeError(f"캡처 시작 실패: {reason or result!r}")
        logger.info(
            f"[{session.bj_id}] 파트 {session.part_number} 시작: {os.path.basename(part_path)}"
        )
        return part_path

    async def _handle_chunk(self, session: _RecordingSession, b64: str, size: int) -> None:
        """JS MediaRecorder 청크(base64) → 현재 파트 파일 스트리밍 (Ruling 4).

        청크는 항상 '현재 열려 있는 파트'에 기록된다. 임계값 도달 시 분할을
        별도 태스크로 예약한다 — 콜백 안에서 정지 시퀀스를 직렬 실행하면 JS
        정지 핸드셰이크와 교착한다(마지막 청크 전송 완료가 정지 완료를 막음).
        """
        if session.current_file is None:
            logger.debug(f"[{session.bj_id}] 파트 전환 중 청크 무시 ({size}B)")
            return
        try:
            data = base64.b64decode(b64)
        except Exception as exc:
            logger.error(f"[{session.bj_id}] 청크 base64 디코딩 실패(무시): {exc}")
            return
        try:
            session.current_file.write(data)
        except OSError as exc:
            logger.error(f"[{session.bj_id}] 파트 쓰기 실패 — 세션 종료: {exc}")
            session.error_message = f"파트 쓰기 실패: {exc}"
            session.request_end("error")
            return
        session.counter.add(len(data))
        if session.counter.reached_threshold() and not session.split_pending:
            session.split_pending = True
            session.split_task = asyncio.create_task(self._split_part(session))

    async def _split_part(self, session: _RecordingSession) -> None:
        """분할 수행 — 현재 파트 마감 → 300ms 대기 → 새 MediaRecorder로 다음 파트.

        청크 임계값 판정은 파이썬이 수행한다(Ruling 4 — 브라우저 메모리에 전체를
        쌓지 않는 스트리밍 아키텍처). 대기 시간은 SOOPtalking SPLIT_TRANSITION_DELAY.
        원본 순서(stop → save → wait → 재시작)와 대응: 정지 → 파트 마감 →
        300ms 대기 → 새 파트 파일 오픈 + 새 MediaRecorder 기동.
        """
        try:
            async with session.stop_lock:
                # 락 재획득 후 재판정 — 대기 사이에 다른 태스크가 이미 분할을
                # 끝냈거나 세션이 종료되었을 수 있다.
                if session.current_file is None or session.done.is_set():
                    return
                if not session.counter.reached_threshold():
                    return
                page = session.page
                # 1) JS 캡처 정지 — 진행 중 청크 전송까지 마감한 뒤 반환한다.
                # 정지 실패(삼켜진 예외/무응답)를 무시하면 이전 레코더가 잔존해
                # 다음 파트와 청크가 뒤섞일 수 있으므로 회수로 전환한다(fix round 1).
                stop_result = (
                    await self._evaluate_guarded(
                        page, _JS_STOP_CURRENT, self.RECORDER_CONTROL_TIMEOUT_SECONDS
                    )
                    if page is not None
                    else None
                )
                if not isinstance(stop_result, dict) or not stop_result.get("stopped"):
                    raise RuntimeError(f"파트 정지 실패: {stop_result!r}")
                # 2) 현재 파트 마감(완결 WebM으로 확정)
                await self._close_current_part(session)
                # 3) SOOPtalking 파트 전환 대기(300ms)
                await asyncio.sleep(self.SPLIT_TRANSITION_DELAY_SECONDS)
                # 4) 다음 파트: 파일 오픈 → 새 MediaRecorder 기동(새 WebM 헤더)
                session.part_number += 1
                await self._begin_part(session, _JS_START_NEXT)
        except Exception as exc:
            logger.error(f"[{session.bj_id}] 분할 실패 — 세션 종료: {exc}")
            session.error_message = f"분할 실패: {exc}"
            session.request_end("error")
        finally:
            session.split_pending = False

    async def _close_current_part(self, session: _RecordingSession) -> None:
        """현재 파트 파일 마감 — 0바이트 파트는 버린다(빈 WebM은 병합 불가)."""
        if session.current_file is not None:
            with contextlib.suppress(Exception):
                session.current_file.close()
            session.current_file = None
        if session.current_path is not None:
            try:
                if os.path.getsize(session.current_path) > 0:
                    if not integrity.protect(
                        os.getenv("OUTPUT_DIR") or session.output_dir, session.current_path
                    ):
                        logger.error("녹화 보호 상태 갱신 실패: 원본 유지 및 검사 보류")
                    session.parts.append(session.current_path)
                    size_mb = os.path.getsize(session.current_path) / MB
                    logger.info(
                        f"[{session.bj_id}] 파트 마감: "
                        f"{os.path.basename(session.current_path)} ({size_mb:.1f}MB)"
                    )
                else:
                    os.remove(session.current_path)
                    logger.info(
                        f"[{session.bj_id}] 빈 파트 제거: {os.path.basename(session.current_path)}"
                    )
            except OSError as exc:
                logger.error(f"[{session.bj_id}] 파트 마감 실패: {exc}")
            session.current_path = None

    async def _end_recording(self, session: _RecordingSession) -> None:
        """세션 종료 처리 — 현재 MediaRecorder 정지 + 마지막 파트 마감 (Ruling 9)."""
        page = session.page
        async with session.stop_lock:
            if page is not None:
                await self._evaluate_guarded(
                    page, _JS_STOP_CURRENT, self.RECORDER_CONTROL_TIMEOUT_SECONDS
                )
            await self._close_current_part(session)
        if page is not None:
            await self._evaluate_guarded(page, _JS_CLEANUP, self.RECORDER_CONTROL_TIMEOUT_SECONDS)

    async def _duration_timer(self, session: _RecordingSession) -> None:
        """설정 시간 도달 시 녹화 종료 (Ruling 9 — 타이머 종료 조건)."""
        try:
            await asyncio.sleep(session.duration_seconds)
        except asyncio.CancelledError:
            return
        logger.info(
            f"[{session.bj_id}] 설정 시간({session.duration_seconds:.0f}초) 도달 — 녹화 종료"
        )
        session.request_end("duration")

    # ── JS → Python 콜백 (expose_function 브리지) ───────────────────────

    async def _on_ended(self, session: _RecordingSession, reason: str) -> None:
        """방송 종료 감지(비디오 ended/장기 결실) — Ruling 9의 방송 종료 조건."""
        logger.info(f"[{session.bj_id}] 방송 종료 감지({reason}) — 녹화 마감")
        session.request_end("ended")

    async def _on_error(self, session: _RecordingSession, message: str) -> None:
        """캡처 오류 — 세션 종료(이미 기록된 파트가 있으면 그대로 회수).

        D-8 예외: 광고→본방송 전환 시 오디오 소스(비디오 요소) 교체로
        'Tracks in MediaStream were removed' 오류가 발화된다(2026-11-17 실측) —
        이는 방송 종료가 아니라 전환 신호이므로 세션을 유지하고 파트 교체 후
        재개를 시도한다(_recover_media_transition). 회복 실패 시에만 종료한다.
        """
        if (
            "Tracks in MediaStream were removed" in message
            and not session.done.is_set()
            and not session.split_pending
        ):
            logger.warning(
                f"[{session.bj_id}] 미디어 트랙 제거 감지 — 광고/본방송 전환으로 판단, "
                f"파트 교체 후 회복 대기"
            )
            asyncio.create_task(self._recover_media_transition(session))
            return
        logger.error(f"[{session.bj_id}] 캡처 오류: {message}")
        session.error_message = str(message)[:300]
        session.request_end("error")

    async def _recover_media_transition(self, session: _RecordingSession) -> None:
        """D-8 — 전환 트랙 제거 오류를 파트 교체로 회복한다.

        현재 파트를 마감한 뒤 새 비디오가 재생을 재개하면 startNextPart로
        이어서 녹화한다. MEDIA_TRANSITION_WAIT_SECONDS 내 재개 신호가 없으면
        실제 방송 종료로 간주해 세션을 닫는다(기록된 파트는 그대로 회수).
        """
        page = session.page
        try:
            async with session.stop_lock:
                if session.done.is_set():
                    return
                if page is not None:
                    # JS 레코더는 이미 사망(트랙 제거) — 정지 호출은 멱등 처리된다
                    await self._evaluate_guarded(
                        page, _JS_STOP_CURRENT, self.RECORDER_CONTROL_TIMEOUT_SECONDS
                    )
                await self._close_current_part(session)
            resumed = False
            deadline = time.monotonic() + self.MEDIA_TRANSITION_WAIT_SECONDS
            while time.monotonic() < deadline and not session.done.is_set():
                await asyncio.sleep(1)
                probe = await self._evaluate_guarded(
                    page, _JS_VIDEO_RESUMED_PROBE, self.RECORDER_CONTROL_TIMEOUT_SECONDS
                )
                if probe is True:
                    resumed = True
                    break
            if session.done.is_set():
                return
            if not resumed:
                logger.warning(
                    f"[{session.bj_id}] 전환 후 방송 신호 없음"
                    f"({self.MEDIA_TRANSITION_WAIT_SECONDS}초) — 세션 마감"
                )
                session.error_message = "전환 후 방송 신호 없음"
                session.request_end("ended")
                return
            async with session.stop_lock:
                if session.done.is_set() or session.current_file is not None:
                    return  # 다른 경로가 이미 재개함
                session.part_number += 1
                await self._begin_part(session, _JS_START_NEXT)
            logger.info(f"[{session.bj_id}] 전환 회복 — 녹화 재개")
        except Exception as exc:
            logger.error(f"[{session.bj_id}] 전환 회복 실패 — 세션 종료: {exc}")
            session.error_message = f"전환 회복 실패: {exc}"
            session.request_end("error")

    async def _on_stopped(self, session: _RecordingSession) -> None:
        """JS MediaRecorder 정지 완료 통지(관측용 — 핸드셰이크는 evaluate 반환으로 종결)."""
        logger.debug(f"[{session.bj_id}] MediaRecorder 정지 완료")

    # ── 수동 정지 (Ruling 9 — stop_recording 종료 조건) ────────────────

    async def _handle_stop_request(self, bj_id: str, recording_id: str | None = None) -> None:
        """정지 제어 메시지 처리 (P2) — 녹화 세션에 마감 요청.

        recording_id가 주어지고 활성 세션이 ID를 갖는 경우(티켓 B1), 둘이
        다르면 무시한다 — 이전 녹화의 늦은 정지가 새 녹화를 끄는 사고를
        차단한다. 세션이 없거나 ID가 없는 구형 요청은 기존 동작을 유지한다
        (stop_recording의 False 반환 로그 후 계속 순환).
        """
        session = self._sessions.get(bj_id)
        if (
            session is not None
            and session.recording_id
            and recording_id
            and session.recording_id != recording_id
        ):
            logger.info(
                f"[{bj_id}] 정지 요청 녹화 ID 불일치"
                f"(요청={recording_id}, 활성={session.recording_id}) — 무시"
            )
            return
        handled = await self.stop_recording(bj_id)
        if not handled:
            logger.info(f"[{bj_id}] 녹화 중 아님 — 정지 요청 무시")

    async def stop_recording(self, bj_id: str) -> bool:
        """녹화 중지 요청 — 파일 마감은 세션 태스크가 수행한다.

        녹화 중이 아닌 채널이면 False를 반환한다(no-op).
        """
        session = self._sessions.get(bj_id)
        if session is None:
            logger.warning(f"[{bj_id}] 녹화 중 아님 — stop_recording 무시")
            return False
        logger.info(f"[{bj_id}] 수동 녹화 중지 요청")
        session.request_end("manual")
        return True

    # ── 종료 정리 ──────────────────────────────────────────────────────

    async def close(self) -> None:
        """워커 리소스 정리 — 잔여 태스크 취소, 브라우저/Playwright 종료."""
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._browser is not None:
            with contextlib.suppress(Exception):
                await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                await self._playwright.stop()
            self._playwright = None
        logger.info("[SOOP워커] 리소스 정리 완료 — 종료")


# ── 진입점 (Dockerfile.soop CMD: python -u soop_browser_worker.py) ────────


async def _run_main() -> None:
    worker = SoopBrowserWorker()
    loop = asyncio.get_running_loop()
    # 컨테이너 stop(docker stop → SIGTERM)에 우아하게 응답한다.
    for sig in (signal.SIGTERM, signal.SIGINT):
        # Windows 개발 환경에서는 시그널 핸들러 등록이 불가 — 컨테이너는 Linux
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, worker.request_shutdown)
    try:
        await worker.run()
    finally:
        await worker.close()


def main() -> None:
    """워커 진입점 — stdout 로그를 실시간으로 남긴다(-u 플래그와 정합)."""
    try:
        asyncio.run(_run_main())
    except KeyboardInterrupt:
        logger.info("[SOOP워커] SIGINT 수신 — 종료")


if __name__ == "__main__":
    main()
