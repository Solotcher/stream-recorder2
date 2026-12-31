import hashlib
import json
import logging
import os
from uuid import uuid4

if __package__:
    from scripts import media_integrity as integrity
else:
    import media_integrity as integrity
import queue
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from watchdog.events import FileSystemEventHandler
from watchdog.observers.polling import PollingObserver as Observer

from scripts import preserved, recovery_job

# Redis 보고/명령 프로토콜 키 (Task 8 대시보드가 읽고 쓴다)
STATUS_KEY = "remuxer:status"  # STRING: JSON 배열 [{file, state, percent}], TTL 60초 하트비트
FAILURES_KEY = "remuxer:failures"  # HASH: field=절대경로 → JSON, 영속(TTL 없음)
COMMANDS_KEY = "remuxer:commands"  # LIST: {"action":"retry","path":...}
STATUS_TTL = 60  # 하트비트 TTL(초) — _status_loop이 20초 간격으로 갱신
STATUS_HEARTBEAT_INTERVAL = 20


# 환경변수 로딩
class RemuxConfig:
    WATCH_DIR = os.environ.get("REMUX_WATCH_DIR", "/app/output")
    CONCURRENCY = int(os.environ.get("REMUX_CONCURRENCY", "2"))
    RETRY_DELAY = int(os.environ.get("REMUX_RETRY_DELAY", "300"))
    STABLE_CHECK = int(os.environ.get("REMUX_STABLE_CHECK", "30"))
    MIN_SIZE = int(os.environ.get("REMUX_MIN_SIZE", "1024"))
    # 재시도 상한 — 영구 고장 파일의 무한 재시도 차단(검수 I6). 초과 시 포기하고 로그.
    MAX_RETRIES = int(os.environ.get("REMUX_MAX_RETRIES", "10"))
    REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
    # 텔레그램 알림 설정
    TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")


# [2026-04-05 13:00:00] [INFO] [remuxer] 형식의 로깅 설정
logger = logging.getLogger("remuxer")
logger.setLevel(logging.INFO)
handler = logging.StreamHandler(sys.stdout)
formatter = logging.Formatter(
    "[%(asctime)s] [%(levelname)s] [remuxer] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
)
handler.setFormatter(formatter)
if not logger.handlers:
    logger.addHandler(handler)


# enc: 토큰 경고 1회화 플래그 — 매 전송마다 경고가 도배되지 않게 (deferred #21)
_ENC_TOKEN_WARNED = False


def send_telegram_notification(message: str) -> bool:
    """remuxer 전용 텔레그램 알림 전송 (표준 라이브러리만 사용)"""
    global _ENC_TOKEN_WARNED
    token = RemuxConfig.TELEGRAM_BOT_TOKEN
    chat_id = RemuxConfig.TELEGRAM_CHAT_ID

    if not token or not chat_id:
        return False
    if token.startswith("enc:"):
        # 앱이 data/.env에 암호화해 둔 토큰 — stdlib 전용 컨테이너는 복호화 불능.
        # 평문은 compose의 호스트 env 옵트인(recovery_worker와 동일)으로 공급받는다.
        if not _ENC_TOKEN_WARNED:
            logger.warning(
                "텔레그램 토큰이 enc: 암호값 — 복호화 불능으로 알림 스킵 "
                "(호스트 env에 평문 TELEGRAM_BOT_TOKEN 설정 필요)"
            )
            _ENC_TOKEN_WARNED = True
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": message, "parse_mode": "HTML"}).encode(
        "utf-8"
    )

    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                return True
            logger.warning(f"텔레그램 응답 코드: {resp.status}")
    except Exception as e:
        logger.warning(f"텔레그램 알림 전송 실패 (무시): {e}")
    return False


def send_telegram_error(channel_name: str, context: str, error_msg: str):
    """remuxer 전용 에러 알림 전송"""
    safe_err = str(error_msg).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    msg = (
        f"🚨 <b>시스템 에러 알림</b> 🚨\n\n"
        f"채널명: <b>{channel_name}</b>\n"
        f"발생위치: {context}\n"
        f"오류내용:\n<code>{safe_err}</code>"
    )
    send_telegram_notification(msg)


class RemuxWorker:
    def __init__(self, config: RemuxConfig):
        self.config = config
        self._candidates = {}
        # 고정 워커풀 (검수 I10) — 백로그 시 파일당 스레드 무한 생성을 막는다
        self.executor = ThreadPoolExecutor(max_workers=self.config.CONCURRENCY)
        self.retry_queue = queue.Queue()
        self.running = True
        self.processing_files = {}  # 실행 경로와 배정 시점 파일 식별값
        self.lock = threading.Lock()
        self._publish_lock = threading.Lock()
        # Redis 보고 상태 (지연 연결 — Redis 부재가 리먹스에 영향 없어야 함)
        self._redis = None
        self._redis_ok = None  # None=미확인, True=정상, False=장애 (전이 시에만 로그)
        self._status: dict[str, dict] = {}  # path -> {state, percent, size}

    # ── Redis 접근 (모든 실패 흡수 — 리먹스 루프 무영향) ──────────────────

    def _get_redis(self):
        """설정된 REDIS_URL로 클라이언트를 지연 생성한다(실패 시 None)."""
        if self._redis is not None:
            return self._redis
        try:
            import redis

            self._redis = redis.Redis.from_url(
                self.config.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
        except Exception as exc:
            self._set_redis_state(False, exc)
        return self._redis

    def _set_redis_state(self, ok: bool, exc: Exception | None = None):
        """연결 상태 전이 시에만 로그 (틱마다 스팸 금지)."""
        if ok and self._redis_ok is not True:
            logger.info("Redis 연결 정상 — 상태 보고 재개")
        elif not ok and self._redis_ok is not False:
            logger.warning(f"Redis 사용 불가 — 보고·명령 스킵 (리먹스 동작 무영향): {exc}")
        self._redis_ok = ok

    def _redis_call(self, operation):
        """Redis 작업 실행 후 실패를 None으로 흡수한다."""
        client = self._get_redis()
        if client is None:
            return None
        try:
            result = operation(client)
            self._set_redis_state(True)
            return result
        except Exception as exc:
            self._set_redis_state(False, exc)
            return None

    # ── 현재 작업 보고 (remuxer:status) ──────────────────────────────────

    def _set_status(self, ts_path: str, state: str, size: int = 0, *, phase=None, output=None):
        """파일 상태를 갱신하고 즉시 발행 (queued 진입 / 변환 시작 시 호출)."""
        with self.lock:
            old = self._status.get(ts_path, {})
            now = time.monotonic()
            timings = old.get("timings", {}).copy()
            if "since" in old:
                timings[old["phase"]] = round(now - old["since"], 4)
            self._status[ts_path] = {
                "timings": timings,
                "since": now,
                "started_at": old.get("started_at") or (time.time() if state != "queued" else None),
                "state": state,
                "phase": phase or ("waiting" if state == "queued" else state),
                "size": size,
                "output": output,
                "percent": 0.0,
                "progress_known": False,
            }
        self._publish_status()

    def _report_progress(self, ts_path: str, sample: dict):
        with self.lock:
            entry = self._status.get(ts_path)
            if not entry or entry["phase"] not in ("checking_source", "checking_output"):
                return
            entry["sample"] = sample
        self._publish_status()

    def _remove_status(self, ts_path: str, *, observe_again=False):
        """처리 종료(성공/실패/대상 아님) 시 상태에서 제거."""
        with self.lock:
            self.processing_files.pop(ts_path, None)
            if observe_again and self.running:
                self._candidates[ts_path] = None
            popped = self._status.pop(ts_path, None)
        if popped is not None:
            self._publish_status()

    def _publish_status(self):
        with self._publish_lock:
            self._publish_snapshot()

    def _publish_snapshot(self):
        """현재 작업 스냅샷을 remuxer:status에 TTL 60초로 발행."""
        with self.lock:
            entries = [
                {
                    "file": path,
                    "source_identity": self.processing_files.get(path),
                    "state": entry["state"],
                    "percent": entry["percent"],
                    "phase": entry["phase"],
                    "progress_known": entry["progress_known"],
                    "started_at": entry.get("started_at"),
                    "timings": entry.get("timings", {}),
                    "updated_at": time.time(),
                    **entry.get("sample", {}),
                }
                for path, entry in self._status.items()
            ]
        payload = json.dumps(entries, ensure_ascii=False)

        def op(client):
            client.set(STATUS_KEY, payload, ex=STATUS_TTL)

        self._redis_call(op)

    def _update_progress_percents(self):
        """변환 중 파일의 percent를 출력 크기 성장 기반으로 추정 (단조 유지)."""
        with self.lock:
            for entry in self._status.values():
                if not entry.get("output") or not entry.get("size"):
                    continue
                try:
                    mp4_size = os.path.getsize(entry["output"])
                except OSError:
                    entry["progress_known"] = False
                    continue
                entry["progress_known"] = mp4_size > 0
                percent = min(99.0, mp4_size / entry["size"] * 100.0)
                entry["percent"] = max(entry["percent"], percent)

    def _status_loop(self):
        """하트비트 루프 — TTL 만료 방지 + 변환 중 percent 갱신."""
        while self.running:
            time.sleep(STATUS_HEARTBEAT_INTERVAL)
            if not self.running:
                break
            self._update_progress_percents()
            self._publish_status()

    # ── 실패 기록 (remuxer:failures 해시, 영속) ──────────────────────────

    def _record_failure(self, ts_path: str, error: str, next_retry: float | None = None):
        """변환 실패를 기록 — retries 누적, last_error는 300자 절단, TTL 없음."""
        if next_retry is None:
            next_retry = time.time() + self.config.RETRY_DELAY

        def op(client):
            existing = client.hget(FAILURES_KEY, ts_path)
            retries = 0
            if existing:
                try:
                    retries = int(json.loads(existing).get("retries", 0))
                except (ValueError, TypeError):
                    retries = 0
            payload = json.dumps(
                {
                    "retries": retries + 1,
                    "event_id": uuid4().hex,
                    "last_error": str(error)[:300],
                    "last_attempt": time.time(),
                    "next_retry": next_retry,
                }
            )
            client.hset(FAILURES_KEY, ts_path, payload)

        self._redis_call(op)

    def _clear_failure(self, ts_path: str):
        """변환 성공 시 영속 실패 기록을 삭제한다."""
        self._redis_call(lambda client: client.hdel(FAILURES_KEY, ts_path))

    def _failure_retries(self, ts_path: str) -> int:
        """누적 재시도 횟수 조회 — 조회 실패 시 0(기존 동작 유지)."""

        def op(client):
            existing = client.hget(FAILURES_KEY, ts_path)
            if not existing:
                return 0
            try:
                return int(json.loads(existing).get("retries", 0))
            except (ValueError, TypeError):
                return 0

        return self._redis_call(op) or 0

    # ── 명령 수신 (remuxer:commands 리스트) ──────────────────────────────

    def _command_loop(self):
        """명령 폴링 루프 — BLPOP(1초)으로 retry 명령을 즉시 큐에 재등록."""
        logger.info("Redis 명령 수신 루프 시작")
        while self.running:
            item = self._redis_call(lambda client: client.blpop(COMMANDS_KEY, 1))
            if item:
                self._handle_command(item[1])
            elif self._redis is None or self._redis_ok is False:
                time.sleep(1)  # Redis 부재/장애 중 폴링 스피너 방지

    def _handle_command(self, raw: str):
        """retry 명령 처리 — malformed/알 수 없는 action은 로그 후 폐기."""
        try:
            message = json.loads(raw)
        except (ValueError, TypeError):
            logger.warning(f"malformed 명령 폐기: {str(raw)[:200]}")
            return
        if not isinstance(message, dict) or message.get("action") != "retry":
            logger.warning("알 수 없는 명령 폐기")
            return
        path = message.get("path")
        if not isinstance(path, str) or "\0" in path or not self.is_valid_target(path):
            return
        # 신뢰 경계: 명령 큐는 공유 Redis라 임의 컨테이너가 적재 가능 — 감시 디렉터리 밖 경로 폐기
        watch_root = os.path.realpath(self.config.WATCH_DIR)
        if not os.path.realpath(path).startswith(watch_root + os.sep):
            logger.warning(f"감시 디렉터리 밖 경로 명령 폐기: {str(path)[:200]}")
            return
        if integrity.basic_trial() and os.path.lexists(path) and self._handle_review_retry(path):
            return
        logger.info(f"재시도 명령 수신 — 큐 즉시 재등록: {path}")
        self.retry_queue.put((time.time(), path))

    def _handle_review_retry(self, path: str) -> bool:
        """보류 건은 한 번만 배정하고 일반 실패는 기존 재시도 큐에 맡긴다."""
        root = self.config.WATCH_DIR
        try:
            review = integrity._read(root, path).get("review_reason")
        except integrity.ERRORS as exc:
            logger.warning("수동 재시도 확인 보류: %s", type(exc).__name__)
            return True
        if review and not integrity.allow_basic_retry(root, path):
            return True
        with self.lock:
            if review:
                self._candidates[path] = None
            return path in self._candidates

    def is_remuxed(self, ts_path: str) -> bool:
        mp4_path = ts_path[:-3] + ".mp4"
        return os.path.exists(mp4_path)

    def is_valid_target(self, filepath: str) -> bool:
        base = os.path.basename(filepath)
        if not base.endswith(".ts"):
            return False
        if "_part" in base or preserved.retry_name(base):
            return False
        return "fixed_" not in base

    def _discard_candidate(self, path):
        with self.lock:
            self._candidates.pop(path, None)

    def _ready_time(self, path, previous, now):
        """파일이 안정되고 녹화 보호가 풀렸을 때만 종료 시각을 반환한다."""
        if self.is_remuxed(path) or os.path.islink(path):
            self._discard_candidate(path)
            return None
        identity = integrity._identity(path)
        if not previous or previous[0] != identity:
            with self.lock:
                self._candidates[path] = (identity, now)
            return None
        if now - previous[1] < self.config.STABLE_CHECK:
            return None
        record = integrity._read(self.config.WATCH_DIR, path)
        phase = record.get("phase")
        if phase == "recording":
            return None
        if (
            phase == "partial"
            or record.get("review_reason")
            or (integrity.basic_trial() and record.get("state") in ("damaged", "failed"))
        ):
            with self.lock:
                if self._candidates.get(path) == previous:
                    self._candidates.pop(path, None)
            return None
        return float(record["updated"]) if phase == "pending" else identity[3] / 1e9

    def _report_basic_success(self, path):
        payload = json.dumps(
            dict(
                kind="remuxer",
                path=path,
                state="completed",
                phase="basic_ok",
                updated_at=time.time(),
            )
        )
        key = "remux_job:basic:" + hashlib.sha256(path.encode()).hexdigest()
        self._redis_call(lambda client: client.set(key, payload, ex=600))

    def remux(self, ts_path: str) -> bool:
        root = self.config.WATCH_DIR
        final = ts_path[:-3] + ".mp4"
        if os.path.lexists(final):
            return False
        if not integrity.has_space(root, [ts_path]):
            self._record_failure(ts_path, "저장 공간 부족 또는 확인 불가")
            return False

        def report_phase(phase):
            self._set_status(ts_path, "remuxing", phase=phase)

        def report_progress(sample):
            self._report_progress(ts_path, sample)

        basic = integrity.basic_trial()
        if basic:
            expected = integrity.basic_source(root, ts_path)
            valid = bool(expected)
        else:
            valid = (
                integrity.verify(root, ts_path, on_phase=report_phase, on_progress=report_progress)[
                    "state"
                ]
                == "ok"
            )
        if not valid:
            detail = integrity.describe(root, ts_path)
            self._record_failure(ts_path, detail)
            return False
        mp4_path = str(integrity.generated_sibling(final, ".tmp.mp4"))
        try:
            file_size = os.path.getsize(ts_path)
        except OSError:
            logger.error(f"파일을 찾을 수 없음: {ts_path}")
            self._record_failure(ts_path, "파일을 찾을 수 없음")
            return False

        if file_size < self.config.MIN_SIZE:
            logger.warning(f"파일이 너무 작아 리먹싱 스킵 (크기: {file_size}): {ts_path}")
            self._record_failure(
                ts_path, f"파일이 너무 작음 ({file_size}B < {self.config.MIN_SIZE}B)"
            )
            return False

        # 파일 크기에 비례한 동적 타임아웃 (GB당 120초 + 기본 300초)
        # 예시: 1GB=420초, 10GB=1500초(25분), 20GB=2700초(45분), 30GB=3900초(65분)
        file_size_gb = file_size / (1024 * 1024 * 1024)
        timeout = 300 + int(file_size_gb * 120)

        logger.info(f"리먹싱 시작: {ts_path}")
        self._set_status(ts_path, "remuxing", size=file_size, output=mp4_path)
        cmd = [
            "ffmpeg",
            "-n",
            "-nostdin",
            "-i",
            ts_path,
            "-c:v",
            "copy",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            mp4_path,
        ]

        try:
            started = time.monotonic()
            proc = subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout
            )
            copy_seconds = round(time.monotonic() - started, 4)
            if proc.returncode == 0:
                mp4_size = os.path.getsize(mp4_path) if os.path.exists(mp4_path) else 0
                # 기본 모드는 짧은 결과도 크기 대신 구조와 실제 영상 패킷으로 판정한다.
                min_output_size = 1 if basic else self.config.MIN_SIZE
                if mp4_size >= min_output_size:
                    report_phase("finalizing")
                    if basic:
                        output_identity = integrity._identity(mp4_path)
                    os.link(mp4_path, final)
                    self._remove_partial(mp4_path)
                    if basic:
                        report_phase("basic_check")
                        valid = integrity.basic_generated(
                            root,
                            ts_path,
                            expected,
                            final,
                            copy_seconds=copy_seconds,
                            output_identity=output_identity,
                        )
                    else:
                        valid = integrity.finish_generated(
                            root,
                            [ts_path],
                            final,
                            on_phase=report_phase,
                            on_progress=report_progress,
                            copy_seconds=copy_seconds,
                        )
                    if not valid:
                        self._record_failure(ts_path, integrity.describe(root, ts_path, final))
                        return False
                    mp4_path = final
                    logger.info(f"리먹싱 성공 ({mp4_size // (1024 * 1024)}MB): {mp4_path}")

                    self._clear_failure(ts_path)
                    if basic:
                        self._report_basic_success(ts_path)
                        send_telegram_notification("MP4 기본 검사 통과 · 원본 보존 · 업로드 보류")
                        return True

                    # 텔레그램 완료 알림 전송
                    filename = os.path.basename(mp4_path)
                    send_telegram_notification(
                        f"🎬 <b>리먹싱(변환) 완료</b>\n\n"
                        f"파일: <code>{filename}</code>\n"
                        f"크기: <b>{mp4_size // (1024 * 1024)} MB</b>"
                    )

                    try:
                        if not integrity.remove_verified(root, ts_path):
                            return False
                        logger.info(f"원본 삭제: {ts_path}")
                    except Exception as e:
                        logger.warning(f"원본 삭제 실패 {ts_path}: {e}")
                    return True
                else:
                    logger.error(f"결과 파일 크기 미달 ({mp4_size}B). 원본 유지: {ts_path}")
                    self._record_failure(ts_path, f"결과 파일 크기 미달 ({mp4_size}B)")
                    if os.path.exists(mp4_path):
                        os.remove(mp4_path)
            else:
                err_text = proc.stderr.decode("utf-8", errors="replace")[-500:]
                logger.error(f"리먹싱 실패 (Code: {proc.returncode})\nStderr: {err_text}")
                self._record_failure(ts_path, f"ffmpeg 종료 코드 {proc.returncode}: {err_text}")
                send_telegram_error(os.path.basename(ts_path), "remuxer 컨테이너", err_text)
                self._remove_partial(mp4_path)
        except subprocess.TimeoutExpired:
            logger.error(f"리먹싱 타임아웃 ({timeout}초 초과): {ts_path}")
            self._record_failure(ts_path, f"타임아웃 {timeout}초 초과")
            send_telegram_error(
                os.path.basename(ts_path), "remuxer 컨테이너", f"타임아웃 {timeout}초 초과"
            )
            if mp4_path != final:
                self._remove_partial(mp4_path)
        except Exception as e:
            logger.error(f"리먹싱 실행 중 예외: {str(e)}")
            self._record_failure(ts_path, f"실행 중 예외: {e}")
            if mp4_path != final:
                self._remove_partial(mp4_path)

        return False

    @staticmethod
    def _remove_partial(mp4_path: str):
        """부분 mp4 제거 — 잔존하면 is_remuxed()가 성공으로 오판해 재시도가
        영구 차단된다(검수 C3). 제거 실패는 경고만(다음 사이클 재시도)."""
        try:
            if os.path.exists(mp4_path):
                os.remove(mp4_path)
                logger.info(f"부분 출력 제거: {mp4_path}")
        except OSError as e:
            logger.warning(f"부분 mp4 제거 실패 {mp4_path}: {e}")

    def _retry_blocked(self, path: str) -> bool:
        """기본 검사 보류나 이미 접수한 수동 재시도에는 자동 재시도를 추가하지 않는다."""
        if not integrity.basic_trial():
            return False
        if self.is_remuxed(path):
            return True
        with self.lock:
            if path in self._candidates:
                return True
        try:
            return bool(integrity._read(self.config.WATCH_DIR, path).get("review_reason"))
        except integrity.ERRORS as exc:
            logger.warning("재시도 전 보호 기록 확인 보류: %s", type(exc).__name__)
            return True

    def process(self, ts_path: str):
        changed = False
        try:
            if self.running and ts_path.endswith(".preserve"):
                preserved.run(self.config.WATCH_DIR, Path(ts_path).stem)
                return
            if self.running and ts_path.endswith(".recover"):
                with self.lock:
                    self._status[ts_path].update(
                        state="running", phase="recovering", started_at=time.time()
                    )
                self._publish_status()
                recovery_job.run_recovery(self.config.WATCH_DIR, ts_path)
                return
            if not self.running or not self.is_valid_target(ts_path) or self.is_remuxed(ts_path):
                return
            with self.lock:
                expected = self.processing_files.get(ts_path)
            if expected and expected != integrity._identity(ts_path):
                changed = True
                return
            if self.remux(ts_path) or not self.running or self._retry_blocked(ts_path):
                return
            if self._failure_retries(ts_path) >= self.config.MAX_RETRIES:
                logger.warning("리먹싱 재시도 한도 초과")
            else:
                self.retry_queue.put((time.time() + self.config.RETRY_DELAY, ts_path))
        finally:
            self._remove_status(ts_path, observe_again=changed)

    def submit(self, ts_path: str):
        if not self.running or not self.is_valid_target(ts_path):
            return
        with self.lock:
            if ts_path not in self.processing_files:
                self._candidates.setdefault(ts_path, None)

    def _dispatch_ready(self, now):
        """재시도 루프 한 곳에서만 후보를 정렬하고 빈 자리만 배정한다."""
        tickets = list(recovery_job.pending(self.config.WATCH_DIR))
        tickets.extend(preserved.pending(self.config.WATCH_DIR))
        with self.lock:
            for ticket in tickets:
                if str(ticket) not in self.processing_files:
                    self._candidates.setdefault(str(ticket), None)
            candidates = [
                (p, state)
                for p, state in self._candidates.items()
                if p not in self.processing_files
            ]
        ready = []
        for path, previous in candidates:
            try:
                if path.endswith((".recover", ".preserve")):
                    data = json.loads(Path(path).read_text(encoding="ascii"))
                    ended = float(data["ended_at"])
                    previous = (None, now)
                    with self.lock:
                        self._candidates[path] = previous
                else:
                    ended = self._ready_time(path, previous, now)
            except FileNotFoundError:
                self._discard_candidate(path)
            except integrity.ERRORS as exc:
                logger.warning("리먹싱 후보 확인 보류: %s", type(exc).__name__)
            else:
                if ended is not None:
                    ready.append((ended, path, previous))
        self._assign_ready(sorted(ready))

    def _assign_ready(self, ready):
        with self.lock:
            # 수동 재시도가 관찰을 초기화했으면 새 안정화 시간을 기다린다.
            paths = [
                path
                for _, path, snapshot in ready
                if snapshot is not None and self._candidates.get(path) is snapshot
            ]
            waiting = set(self._status) - self.processing_files.keys()
            for path in waiting.difference(paths):
                del self._status[path]
            for path in paths:
                self._status.setdefault(
                    path, dict(state="queued", phase="waiting", percent=0.0, progress_known=False)
                )
            slots = max(0, self.config.CONCURRENCY - len(self.processing_files))
            selected = paths[:slots] if self.running else []
            for path in selected:
                self.processing_files[path] = self._candidates.pop(path)[0]
        if waiting != set(paths):
            self._publish_status()
        for path in selected:
            self.executor.submit(self.process, path)

    def scan_existing(self):
        logger.info(f"기존 .ts 파일 스캔 시작: {self.config.WATCH_DIR}")
        for filepath in Path(self.config.WATCH_DIR).rglob("*.ts"):
            path_str = str(filepath)
            if self.is_valid_target(path_str) and not self.is_remuxed(path_str):
                self.submit(path_str)

    def retry_loop(self):
        logger.info("재시도(Retry) 워커 루프 시작")
        pending = []
        while self.running:
            try:
                while True:
                    pending.append(self.retry_queue.get_nowait())
            except queue.Empty:
                pass

            now = time.time()
            to_process = [item for item in pending if now >= item[0]]
            pending = [item for item in pending if now < item[0]]
            schedule = json.dumps({path: due for due, path in pending})
            self._redis_call(
                lambda client, value=schedule: client.set("remuxer:scheduled", value, ex=15)
            )

            for _, ts_path in to_process:
                self.submit(ts_path)

            self._dispatch_ready(time.monotonic())
            time.sleep(5)


class TsFileHandler(FileSystemEventHandler):
    def __init__(self, worker: RemuxWorker):
        self.worker = worker

    def on_created(self, event):
        if event.is_directory:
            return
        if self.worker.is_valid_target(event.src_path):
            self.worker.submit(event.src_path)

    def on_modified(self, event):
        if event.is_directory:
            return
        if self.worker.is_valid_target(event.src_path):
            self.worker.submit(event.src_path)


def main():
    """출력 폴더를 공유하는 모든 작업자 중 하나만 변환을 수행한다."""
    config = RemuxConfig()
    root = Path(config.WATCH_DIR)
    root.mkdir(parents=True, exist_ok=True)
    with integrity.claim(root, root / ".remuxer") as held:
        if not held:
            logger.error("변환 작업자 중복 실행 또는 공유 폴더 잠금 실패")
            sys.exit(1)
        worker = RemuxWorker(config)
        try:
            _run_worker(config, worker)
        finally:
            worker.running = False
            worker.executor.shutdown(wait=True, cancel_futures=True)


def _run_worker(config: RemuxConfig, worker: RemuxWorker):
    """공유 잠금을 보유한 상태에서 기존 파일 및 신규 작업을 감시한다."""

    def signal_handler(signum, frame):
        logger.info("SIGTERM/SIGINT 수신. 리먹서 종료 중...")
        worker.running = False
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    worker.scan_existing()

    threading.Thread(target=worker.retry_loop, daemon=True).start()
    threading.Thread(target=worker._status_loop, daemon=True).start()
    threading.Thread(target=worker._command_loop, daemon=True).start()

    handler = TsFileHandler(worker)
    observer = Observer()
    observer.schedule(handler, path=config.WATCH_DIR, recursive=True)
    observer.start()

    logger.info(f"워치독(Watchdog) 시작됨: {config.WATCH_DIR} 하위를 감시합니다.")

    try:
        while observer.is_alive() and worker.running:
            observer.join(1)
    except KeyboardInterrupt:
        observer.stop()
    observer.join()


if __name__ == "__main__":
    main()
