"""리먹서 Redis 보고/명령 계약 검증 (Task 7 — dashboard-redesign).

프로토콜(Task 8이 읽는 계약):
- 현재 작업: 문자열 키 `remuxer:status` = JSON 배열 [{file, state, percent}], TTL 60초 하트비트.
- 실패 기록: 해시 `remuxer:failures` field=절대경로 → JSON {retries, last_error,
  last_attempt, next_retry}, 영속(TTL 없음), 성공 시 field 삭제.
- 명령 수신: 리스트 `remuxer:commands` BLPOP(1초) → {"action":"retry","path":...}
  → retry_queue 즉시 재등록. malformed는 폐기.
- Redis 장애는 어떤 경우에도 리먹스 루프를 죽이지 않는다(조용히 스킵).

remuxer는 표준 라이브러리 + redis 패키지만으로 동작하는 단독 스크립트이므로
redis 클라이언트는 인메모리 가짜로 주입해 순수 로직을 검증한다.
(워치독 감시 자체는 기존 동작으로 설계상 테스트하지 않는다.)
"""

import json
import threading
import time
from pathlib import Path

import pytest

from scripts.remuxer import (
    FAILURES_KEY,
    STATUS_KEY,
    RemuxConfig,
    RemuxWorker,
    integrity,
)


class FakeRedis:
    """테스트용 인메모리 redis 클라이언트 (remuxer가 쓰는 최소 인터페이스)."""

    def __init__(self):
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, tuple[str, int | None]] = {}  # name -> (value, ex)
        self.commands: list[str] = []  # blpop으로 소비할 대기 명령

    def hget(self, name: str, key: str) -> str | None:
        return self.hashes.get(name, {}).get(key)

    def hset(self, name: str, key: str, value: str) -> None:
        self.hashes.setdefault(name, {})[key] = value

    def hdel(self, name: str, *keys: str) -> None:
        for key in keys:
            self.hashes.get(name, {}).pop(key, None)

    def hgetall(self, name: str) -> dict[str, str]:
        return dict(self.hashes.get(name, {}))

    def set(self, name: str, value: str, ex: int | None = None) -> None:
        self.strings[name] = (value, ex)

    def blpop(self, name: str, timeout: int = 0) -> tuple[str, str] | None:
        if self.commands:
            return (name, self.commands.pop(0))
        return None


class BrokenRedis:
    """모든 동작이 실패하는 redis 클라이언트 — 장애 흡수 검증용."""

    def _boom(self, *args, **kwargs):
        raise RuntimeError("redis down")

    hget = hset = hdel = hgetall = set = blpop = _boom


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def fake_redis_broken() -> BrokenRedis:
    return BrokenRedis()


def _make_worker(fake_redis) -> RemuxWorker:
    worker = RemuxWorker(RemuxConfig())
    worker._redis = fake_redis  # 지연 생성 클라이언트 자리에 가짜 주입
    return worker


@pytest.mark.parametrize(
    ("name", "size"),
    [("live", 8192), ("short", 20), ("녹" * 80, 8192)],
    ids=["live", "short", "long"],
)
def test_trial_retains_both_and_reports_once(tmp_path, fake_redis, monkeypatch, name, size):
    from pathlib import Path
    from types import SimpleNamespace

    worker = _make_worker(fake_redis)
    monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(tmp_path))
    monkeypatch.setattr("scripts.remuxer.send_telegram_notification", lambda msg: None)
    source = tmp_path / f"{name}.ts"
    source.write_bytes(b"x" * 8192)
    assert integrity.protect(tmp_path, source)
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd[0])
        if cmd[0] == "ffprobe":
            data = {
                "streams": [{"codec_type": "video"}],
                "packets": [{"size": "20", "flags": "K_"}],
            }
            return SimpleNamespace(returncode=0, stdout=json.dumps(data).encode())
        assert "null" not in cmd
        header = b"\0\0\0\x0cftypisom" + (size + 8).to_bytes(4, "big") + b"mdat"
        Path(cmd[-1]).write_bytes(header + source.read_bytes()[:size])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("scripts.remuxer.subprocess.run", run)
    assert worker.remux(str(source))
    assert not worker.remux(str(source))
    assert calls == ["ffmpeg", "ffprobe"]
    for p in (source, source.with_suffix(".mp4")):
        assert p.exists() and not integrity.can_release(tmp_path, p)
    completed = [
        json.loads(v) for k, (v, _) in fake_redis.strings.items() if k.startswith("remux_job:")
    ]
    assert len(completed) == 1 and completed[0]["phase"] == "basic_ok"


def test_basic_replacement_after_link_is_not_held(tmp_path, fake_redis, monkeypatch):
    from subprocess import CompletedProcess

    worker = _make_worker(fake_redis)
    monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(tmp_path))
    source = tmp_path / "live.ts"
    target = source.with_suffix(".mp4")
    source.write_bytes(b"t" * 8192)

    def convert(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"\0\0\x20\x08mdat" + source.read_bytes())
        return CompletedProcess(cmd, 0)

    def replace_after_link(temp):
        Path(temp).unlink()
        other = tmp_path / "other"
        other.write_bytes(b"unrelated")
        other.replace(target)

    monkeypatch.setattr("scripts.remuxer.subprocess.run", convert)
    monkeypatch.setattr(worker, "_remove_partial", replace_after_link)
    assert not worker.remux(str(source))
    assert target.read_bytes() == b"unrelated" and not list(tmp_path.glob("*.held"))
    assert source.exists() and not integrity.can_release(tmp_path, source)


def test_retry_plain_ts_keeps_existing_queue(tmp_path, fake_redis, monkeypatch):
    monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
    monkeypatch.setattr(RemuxConfig, "WATCH_DIR", str(tmp_path))
    source = tmp_path / "ordinary.ts"
    source.write_bytes(b"plain")
    assert integrity.protect(tmp_path, source)
    worker = _make_worker(fake_redis)
    worker._handle_command(json.dumps({"action": "retry", "path": str(source)}))
    assert worker.retry_queue.get_nowait()[1] == str(source)
    assert not worker._candidates


def test_review_retry_during_worker_cleanup_is_not_lost(tmp_path, fake_redis, monkeypatch):
    monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
    monkeypatch.setattr(RemuxConfig, "WATCH_DIR", str(tmp_path))
    worker = _make_worker(fake_redis)
    source = tmp_path / "held.ts"
    source.write_bytes(b"data")
    path = str(source)
    identity = integrity._identity(source)
    worker.processing_files[path] = identity
    integrity._write(
        tmp_path,
        path,
        phase="held",
        state="basic_pending",
        identity=identity,
        review_reason="packet",
    )
    calls = []
    monkeypatch.setattr(worker.executor, "submit", lambda func, arg: calls.append(arg))
    worker._handle_command(json.dumps({"action": "retry", "path": path}))
    worker._dispatch_ready(0)
    worker._dispatch_ready(60)
    assert not calls
    worker._remove_status(path)
    worker._dispatch_ready(120)
    worker._dispatch_ready(180)
    assert calls == [path]


def test_review_retry_resets_snapshot_before_assignment(tmp_path, fake_redis, monkeypatch):
    monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
    monkeypatch.setattr(RemuxConfig, "WATCH_DIR", str(tmp_path))
    worker = _make_worker(fake_redis)
    source = tmp_path / "held.ts"
    source.write_bytes(b"data")
    path = str(source)
    integrity._write(
        tmp_path,
        path,
        phase="held",
        state="basic_pending",
        identity=integrity._identity(path),
        review_reason="packet",
    )
    calls = []
    monkeypatch.setattr(worker.executor, "submit", lambda func, arg: calls.append(arg))
    worker.scan_existing()
    worker._dispatch_ready(0)
    ready_time = worker._ready_time

    def retry_after_snapshot(*args):
        worker._handle_command(json.dumps({"action": "retry", "path": path}))
        return ready_time(*args)

    with monkeypatch.context() as during:
        during.setattr(worker, "_ready_time", retry_after_snapshot)
        worker._dispatch_ready(60)
    assert not calls and not worker.processing_files
    worker._dispatch_ready(120)
    worker._dispatch_ready(180)
    assert calls == [path] and worker.processing_files[path] == integrity._identity(source)


def test_review_write_failure_cannot_start_repeated_copies(tmp_path, fake_redis, monkeypatch):
    from subprocess import CompletedProcess

    monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
    monkeypatch.setattr(RemuxConfig, "WATCH_DIR", str(tmp_path))
    source = tmp_path / "held.ts"
    source.write_bytes(b"data" * 1024)
    worker = _make_worker(fake_redis)
    write = integrity._write
    calls = []

    def fail_marker(root, path, **record):
        if record.get("review_reason"):
            raise OSError("보류 기록 쓰기 실패")
        write(root, path, **record)

    def convert(cmd, **kwargs):
        calls.append(cmd[0])
        Path(cmd[-1]).write_bytes(b"\0\0\x20\x08mdat" + source.read_bytes())
        return CompletedProcess(cmd, 0)

    monkeypatch.setattr(integrity, "_write", fail_marker)
    monkeypatch.setattr("scripts.remuxer.subprocess.run", convert)
    monkeypatch.setattr(worker.executor, "submit", lambda func, arg: func(arg))
    worker.process(str(source))
    worker.scan_existing()
    worker._dispatch_ready(0)
    worker._dispatch_ready(60)
    assert calls == ["ffmpeg"] and worker.retry_queue.empty()
    assert source.exists() and not integrity.can_release(tmp_path, source)
    assert source.with_suffix(".mp4").exists()
    assert not integrity.can_release(tmp_path, source.with_suffix(".mp4"))


@pytest.mark.parametrize("reason", ["truncated", "unknown", "packet"])
@pytest.mark.parametrize("size", [8192, 20])
def test_basic_review_does_not_recopy(tmp_path, fake_redis, monkeypatch, reason, size):
    from subprocess import CompletedProcess

    monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
    monkeypatch.setattr(RemuxConfig, "WATCH_DIR", str(tmp_path))
    source = tmp_path / "new.ts"
    path = str(source)
    data = b"x" * 8192
    source.write_bytes(data)
    assert integrity.protect(tmp_path, source)
    conversions = []

    def run(cmd, **kwargs):
        if cmd[0] == "ffprobe":
            assert reason == "packet"
            return CompletedProcess(cmd, 0, b'{"streams":[{"codec_type":"video"}],"packets":[]}')
        assert cmd[0] == "ffmpeg" and "null" not in cmd
        conversions.append(path)
        length = {"truncated": size + 9, "unknown": 0, "packet": size + 8}[reason]
        Path(cmd[-1]).write_bytes(length.to_bytes(4, "big") + b"mdat" + data[:size])
        return CompletedProcess(cmd, 0)

    monkeypatch.setattr("scripts.remuxer.subprocess.run", run)
    worker = _make_worker(BrokenRedis() if size < 1024 else fake_redis)
    worker.process(path)
    assert worker.retry_queue.empty()
    assert integrity._read(tmp_path, source)["review_reason"] == reason
    assert not integrity.basic_source(tmp_path, source)
    assert source.read_bytes() == data and not integrity.can_release(tmp_path, source)
    (held,) = tmp_path.glob("*.held")
    assert held.stat().st_size == size + 8

    restarted = _make_worker(fake_redis)
    monkeypatch.setattr(restarted.executor, "submit", lambda func, arg: func(arg))
    restarted.scan_existing()
    restarted._dispatch_ready(0)
    restarted._dispatch_ready(60)
    assert not restarted._candidates and conversions == [path]
    retry = json.dumps({"action": "retry", "path": path})
    with integrity.claim(tmp_path, source) as locked:
        assert locked
        restarted._handle_command(retry)
    assert integrity._read(tmp_path, source)["review_reason"] == reason
    restarted._handle_command(retry)
    restarted._handle_command(retry)
    assert not integrity._read(tmp_path, source).get("review_reason")
    restarted._dispatch_ready(120)
    restarted._dispatch_ready(180)
    assert conversions == [path, path] and restarted.retry_queue.empty()
    source.write_bytes(b"replacement")
    restarted._handle_command(retry)
    assert integrity._read(tmp_path, source)["review_reason"] == reason
    assert not restarted._candidates and restarted.retry_queue.empty()


def test_trial_protected_inputs_never_enter_pool(tmp_path, fake_redis, monkeypatch):
    worker = _make_worker(fake_redis)
    monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(worker.executor, "submit", lambda *a: pytest.fail("보호 파일 배정"))
    for state in ("failed", "damaged"):
        path = tmp_path / f"{state}.ts"
        path.write_bytes(b"protected")
        integrity._write(
            tmp_path, path, phase="held", state=state, identity=integrity._identity(path)
        )
        worker.submit(str(path))
    worker._dispatch_ready(0)
    worker._dispatch_ready(60)
    assert not worker._candidates


# ── 실패 기록 계약 (해시 remuxer:failures, 영속) ──────────────────────────


def test_failure_recorded_to_hash(fake_redis):
    """실패 시 해시에 {retries, last_error, last_attempt, next_retry} 기록."""
    worker = _make_worker(fake_redis)
    worker._record_failure("/app/output/a.ts", "rc=1", next_retry=123.0)

    stored = fake_redis.hgetall(FAILURES_KEY)
    assert "/app/output/a.ts" in stored
    data = json.loads(stored["/app/output/a.ts"])
    assert data["retries"] == 1
    assert data["last_error"] == "rc=1"
    assert data["next_retry"] == 123.0
    assert isinstance(data["last_attempt"], float)


def test_failure_retries_increment_and_error_truncated(fake_redis):
    """실패마다 retries 증가, last_error는 300자로 절단, 값 갱신."""
    worker = _make_worker(fake_redis)
    worker._record_failure("/app/output/a.ts", "rc=1", next_retry=1.0)
    worker._record_failure("/app/output/a.ts", "r" * 1000, next_retry=2.0)

    data = json.loads(fake_redis.hget(FAILURES_KEY, "/app/output/a.ts"))
    assert data["retries"] == 2
    assert data["last_error"] == "r" * 300
    assert data["next_retry"] == 2.0


def test_success_clears_failure(fake_redis):
    """성공 시 실패 해시의 field가 삭제된다(영속 기록 정리)."""
    worker = _make_worker(fake_redis)
    worker._record_failure("/app/output/a.ts", "rc=1", next_retry=1.0)
    assert "/app/output/a.ts" in fake_redis.hgetall(FAILURES_KEY)

    worker._clear_failure("/app/output/a.ts")
    assert "/app/output/a.ts" not in fake_redis.hgetall(FAILURES_KEY)


# ── 명령 수신 계약 (리스트 remuxer:commands) ─────────────────────────────


def test_command_enqueues_retry(fake_redis):
    """{"action":"retry","path":...} 명령 → retry_queue에 즉시 재등록."""
    worker = _make_worker(fake_redis)
    fake_redis.commands.append(json.dumps({"action": "retry", "path": "/app/output/a.ts"}))

    worker.running = True
    thread = threading.Thread(target=worker._command_loop, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if not worker.retry_queue.empty():
                break
            time.sleep(0.02)
        available_at, path = worker.retry_queue.get_nowait()
        assert path == "/app/output/a.ts"
        assert available_at <= time.time()  # 즉시 재시도 (지연 없음)
    finally:
        worker.running = False
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_malformed_command_discarded(fake_redis):
    """malformed JSON / 알 수 없는 action은 로그 후 폐기(큐 미등록)."""
    worker = _make_worker(fake_redis)
    worker._handle_command("{{not json")
    worker._handle_command(json.dumps({"action": "stop", "path": "/app/output/a.ts"}))
    worker._handle_command(json.dumps({"action": "retry"}))  # path 누락

    assert worker.retry_queue.empty()


def test_command_path_outside_watch_dir_dropped(tmp_path, monkeypatch, fake_redis):
    """감시 디렉터리 밖 경로(.. 탈출·형제 디렉터리)는 큐 미등록 — 신뢰 경계."""
    monkeypatch.setattr(RemuxConfig, "WATCH_DIR", str(tmp_path))
    worker = _make_worker(fake_redis)

    worker._handle_command(
        json.dumps({"action": "retry", "path": str(tmp_path.parent / "evil.ts")})
    )
    worker._handle_command(
        json.dumps({"action": "retry", "path": str(tmp_path / ".." / "escape.ts")})
    )

    assert worker.retry_queue.empty()


def test_command_path_inside_watch_dir_enqueued(tmp_path, monkeypatch, fake_redis):
    """감시 디렉터리 내부 정상 경로는 기존과 동일하게 큐에 즉시 재등록."""
    monkeypatch.setattr(RemuxConfig, "WATCH_DIR", str(tmp_path))
    worker = _make_worker(fake_redis)
    valid_path = str(tmp_path / "a.ts")

    worker._handle_command(json.dumps({"action": "retry", "path": valid_path}))

    _, path = worker.retry_queue.get_nowait()
    assert path == valid_path


# ── Redis 장애 흡수 계약 ─────────────────────────────────────────────────


def test_redis_errors_are_absorbed(fake_redis_broken):
    """Redis 전 장애에서도 보고/기록/삭제/루프가 예외를 밖으로 던지지 않는다."""
    worker = _make_worker(fake_redis_broken)
    worker.running = True

    worker._publish_status()  # 예외 없음
    worker._record_failure("/app/output/a.ts", "boom", next_retry=1.0)
    worker._clear_failure("/app/output/a.ts")
    worker._set_status("/app/output/a.ts", "queued")
    worker._remove_status("/app/output/a.ts")
    worker._update_progress_percents()

    thread = threading.Thread(target=worker._command_loop, daemon=True)
    thread.start()
    time.sleep(0.2)
    assert thread.is_alive()  # 장애 중에도 루프 생존
    assert worker.running is True
    worker.running = False
    thread.join(timeout=3)
    assert not thread.is_alive()


# ── 상태 보고 계약 (문자열 키 remuxer:status, TTL 60) ────────────────────


def test_status_publish_shape_and_ttl(fake_redis):
    """상태 키는 JSON 배열 [{file, state, percent}] + TTL 60초."""
    worker = _make_worker(fake_redis)
    worker._set_status("/app/output/a.ts", "remuxing", size=1000)
    worker._set_status("/app/output/b.ts", "queued")
    worker._publish_status()

    value, ttl = fake_redis.strings[STATUS_KEY]
    entries = json.loads(value)
    assert {e["file"] for e in entries} == {"/app/output/a.ts", "/app/output/b.ts"}
    remuxing = next(e for e in entries if e["file"] == "/app/output/a.ts")
    assert remuxing["state"] == "remuxing" and remuxing["percent"] == 0
    assert remuxing["phase"] == "remuxing" and not remuxing["progress_known"]
    assert remuxing["updated_at"] > 0
    assert 0 < remuxing["started_at"] <= remuxing["updated_at"]
    assert ttl == 60

    worker._remove_status("/app/output/b.ts")
    worker._publish_status()
    entries = json.loads(fake_redis.strings[STATUS_KEY][0])
    assert [e["file"] for e in entries] == ["/app/output/a.ts"]


def test_track_switch(fake_redis):
    worker = _make_worker(fake_redis)
    path = "/app/output/demo.ts"
    worker._set_status(path, "remuxing", phase="checking_source")
    video = dict(track="video", percent=40.5, progress_known=True, sampled_at=123)
    worker._report_progress(path, video)
    assert json.loads(fake_redis.strings[STATUS_KEY][0])[0]["percent"] == 40.5
    worker._report_progress(path, dict(track="audio", progress_known=False, percent=0))
    job = json.loads(fake_redis.strings[STATUS_KEY][0])[0]
    assert job["track"] == "audio" and not job["progress_known"]
    worker._set_status(path, "remuxing", phase="finalizing")
    worker._report_progress(path, video)
    assert "track" not in json.loads(fake_redis.strings[STATUS_KEY][0])[0]
    assert "checking_source" in json.loads(fake_redis.strings[STATUS_KEY][0])[0]["timings"]
    worker._remove_status(path)
    worker._report_progress(path, video)
    assert not json.loads(fake_redis.strings[STATUS_KEY][0])


def test_status_empty_publishes_empty_array(fake_redis):
    """유휴 상태에서도 하트비트(빈 배열)를 발행해 TTL을 유지한다."""
    worker = _make_worker(fake_redis)
    worker._publish_status()
    assert json.loads(fake_redis.strings[STATUS_KEY][0]) == []


def test_percent_tracks_output_growth_monotonic(tmp_path: Path, fake_redis):
    """percent는 출력(mp4) 크기 / 입력(ts) 크기 기반, 상한 99, 단조 유지."""
    worker = _make_worker(fake_redis)
    ts = tmp_path / "a.ts"
    ts.write_bytes(b"x" * 1000)
    mp4 = tmp_path / "a.mp4.abc.tmp.mp4"
    worker._set_status(str(ts), "remuxing", size=1000, output=str(mp4))
    mp4.write_bytes(b"y" * 500)
    worker._update_progress_percents()
    assert worker._status[str(ts)]["percent"] == pytest.approx(50.0)
    worker._publish_status()
    payload = fake_redis.strings[STATUS_KEY][0]
    assert json.loads(payload)[0]["progress_known"] and ".tmp.mp4" not in payload

    mp4.write_bytes(b"y" * 2000)  # 입력보다 커져도 상한 99
    worker._update_progress_percents()
    assert worker._status[str(ts)]["percent"] == pytest.approx(99.0)

    mp4.write_bytes(b"y" * 100)  # 크기가 줄어도 percent는 감소하지 않는다
    worker._update_progress_percents()
    assert worker._status[str(ts)]["percent"] == pytest.approx(99.0)


def _forbid_urlopen(*args, **kwargs):
    raise AssertionError("enc: 토큰은 전송 시도를 해서는 안 된다")


def test_encrypted_token_skips_send_with_one_time_warning(monkeypatch, caplog):
    """enc: 암호 토큰은 전송 시도 없이 스킵하고 경고는 1회만 남긴다 (deferred #21).

    배경: 앱이 data/.env에 암호화(enc:)해 둔 토큰을 env_file로 받는 stdlib
    컨테이너는 복호화 불능 — 기존엔 401 실패가 반복됐다(무음 실패).
    """
    import scripts.remuxer as remuxer_mod

    monkeypatch.setattr(RemuxConfig, "TELEGRAM_BOT_TOKEN", "enc:ciphertext")
    monkeypatch.setattr(RemuxConfig, "TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(remuxer_mod, "_ENC_TOKEN_WARNED", False, raising=False)
    monkeypatch.setattr(remuxer_mod.urllib.request, "urlopen", _forbid_urlopen)

    assert remuxer_mod.send_telegram_notification("알림") is False
    assert remuxer_mod.send_telegram_notification("알림") is False

    enc_warnings = [r for r in caplog.records if "enc:" in r.getMessage()]
    assert len(enc_warnings) == 1


# ── 부분 mp4 정리 계약 (검수 C3 — 잔존 시 is_remuxed 오판으로 재시도 영구 차단) ──


def _setup_remux_failure(tmp_path, worker, monkeypatch, *, timeout=False, partial=True):
    """ffmpeg 실패/타임아웃 상황을 주입하고 (ts, mp4) 경로를 돌려준다."""
    import subprocess as sp

    import scripts.remuxer as remuxer_mod

    ts = tmp_path / "a.ts"
    ts.write_bytes(b"x" * 4096)
    mp4 = tmp_path / "a.mp4"
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(
        "scripts.media_integrity._inspect", lambda p, **kwargs: {"state": "ok", "audio": True}
    )

    if timeout:

        def fake_run(*a, **k):
            Path(a[0][-1]).write_bytes(b"y" * 500)
            raise sp.TimeoutExpired(cmd="ffmpeg", timeout=1)
    else:

        class FakeProc:
            returncode = 1
            stderr = b"boom"

        def fake_run(*a, **k):
            if partial:
                Path(a[0][-1]).write_bytes(b"y" * 500)
            return FakeProc()

    monkeypatch.setattr(remuxer_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(remuxer_mod, "send_telegram_notification", lambda *a, **k: True)
    monkeypatch.setattr(remuxer_mod, "send_telegram_error", lambda *a, **k: True)
    return ts, mp4


def test_remux_failure_removes_partial_mp4(tmp_path, fake_redis, monkeypatch):
    worker = _make_worker(fake_redis)
    ts, mp4 = _setup_remux_failure(tmp_path, worker, monkeypatch)

    assert worker.remux(str(ts)) is False
    assert not list(tmp_path.glob("*.tmp.mp4"))
    assert not mp4.exists(), "실패 시 부분 mp4가 남아 재시도가 영구 차단된다"


def test_remux_timeout_removes_partial_mp4(tmp_path, fake_redis, monkeypatch):
    worker = _make_worker(fake_redis)
    ts, mp4 = _setup_remux_failure(tmp_path, worker, monkeypatch, timeout=True)

    assert worker.remux(str(ts)) is False
    assert not list(tmp_path.glob("*.tmp.mp4"))
    assert not mp4.exists(), "타임아웃 시 부분 mp4가 남아 재시도가 영구 차단된다"


def test_retry_gives_up_after_max_retries(tmp_path, fake_redis, monkeypatch):
    """실패 누적이 상한에 도달하면 재시도 큐에 다시 넣지 않는다(검수 I6)."""
    import json as json_mod

    worker = _make_worker(fake_redis)
    ts = tmp_path / "a.ts"
    ts.write_bytes(b"x" * 4096)

    max_retries = getattr(worker.config, "MAX_RETRIES", 10)
    payload = json_mod.dumps(
        {"retries": max_retries, "last_error": "e", "last_attempt": 0, "next_retry": 0}
    )
    fake_redis.hset("remuxer:failures", str(ts), payload)

    _setup_remux_failure(tmp_path, worker, monkeypatch, partial=False)

    worker.process(str(ts))

    assert worker.retry_queue.empty(), "상한 도달 파일이 재시도 큐에 재등록됐다"


def test_recovery_queue_shares_slot(fake_redis, monkeypatch, tmp_path):
    from scripts import recovery_job as jobs

    worker = _make_worker(fake_redis)
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(worker.config, "CONCURRENCY", 1)
    submitted = []
    monkeypatch.setattr(worker.executor, "submit", lambda fn, path: submitted.append(path))
    parts = [tmp_path / "a.ts", tmp_path / "b.ts"]
    for path in parts:
        assert integrity.protect(tmp_path, path, "recording")
        path.write_bytes(b"data")
        worker.submit(str(path))
    ticket = jobs.enqueue_recovery(tmp_path, "a" * 32, parts, "user_stop", 1)
    worker._dispatch_ready(0)
    worker._dispatch_ready(60)
    assert submitted == [str(ticket)]
    parts[1].write_bytes(b"changed")
    worker.process(str(ticket))
    assert jobs.result(ticket) == "needs_review"
    assert not list(tmp_path.glob("*.mp4"))


def test_submit_uses_bounded_pool(fake_redis, monkeypatch, tmp_path):
    """submit은 파일당 스레드 대신 CONCURRENCY 크기 고정 풀로 제출한다(검수 I10)."""
    from concurrent.futures import ThreadPoolExecutor

    worker = _make_worker(fake_redis)
    assert isinstance(worker.executor, ThreadPoolExecutor)
    assert worker.executor._max_workers == worker.config.CONCURRENCY

    submitted = []
    monkeypatch.setattr(worker.executor, "submit", lambda fn, *a: submitted.append(fn))
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(tmp_path))
    ts = tmp_path / "a.ts"
    ts.write_bytes(b"legacy")
    worker.submit(str(ts))
    assert not submitted
    worker._dispatch_ready(0)
    assert not submitted
    worker._dispatch_ready(worker.config.STABLE_CHECK)

    assert submitted == [worker.process], "제출이 고정 풀을 경유하지 않았다"


def test_recording_never_occupies_pool_and_end_order_wins(fake_redis, tmp_path, monkeypatch):
    worker = _make_worker(fake_redis)
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(worker.config, "CONCURRENCY", 1)
    monkeypatch.setattr(worker.config, "STABLE_CHECK", 30)
    dispatched = []
    monkeypatch.setattr(worker.executor, "submit", lambda fn, path: dispatched.append(path))
    long, later, first = (tmp_path / name for name in ("long.ts", "a.ts", "z.ts"))
    for path in (long, later, first):
        assert integrity.protect(tmp_path, path, "recording")
        path.write_bytes(b"recording")
        worker.submit(str(path))
        worker.submit(str(path))
    assert dispatched == []
    worker._dispatch_ready(0)
    worker._dispatch_ready(60)
    assert not dispatched and not worker.processing_files
    with monkeypatch.context() as clock:
        clock.setattr(integrity.time, "time", lambda: 100)
        assert integrity.protect(tmp_path, first, "pending")
        clock.setattr(integrity.time, "time", lambda: 101)
        assert integrity.protect(tmp_path, later, "pending")
    worker._dispatch_ready(65)
    assert dispatched == [str(first)]
    assert worker._status[str(later)]["state"] == "queued"
    assert str(long) not in worker._status
    worker._remove_status(str(first))
    worker._dispatch_ready(70)
    assert dispatched == [str(first), str(later)]


def test_growing_file_partial_and_missing_do_not_take_slots(tmp_path, fake_redis, monkeypatch):
    worker = _make_worker(fake_redis)
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(worker.config, "STABLE_CHECK", 30)
    dispatched = []
    monkeypatch.setattr(worker.executor, "submit", lambda fn, path: dispatched.append(path))
    growing = tmp_path / "growing.ts"
    partial = tmp_path / "partial.ts"
    gone = tmp_path / "gone.ts"
    for path in (growing, partial, gone, tmp_path / "direct.mp4"):
        path.write_bytes(b"test")
    assert integrity.protect(tmp_path, partial, "partial")
    worker.scan_existing()
    worker._dispatch_ready(0)
    growing.write_bytes(b"changed")
    gone.unlink()
    worker._dispatch_ready(30)
    assert not dispatched
    worker._dispatch_ready(60)
    assert dispatched == [str(growing)]
    assert partial.read_bytes() == b"test"


def test_changed_after_assignment_returns_to_observation(tmp_path, fake_redis, monkeypatch):
    worker = _make_worker(fake_redis)
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(tmp_path))
    monkeypatch.setattr(worker.config, "STABLE_CHECK", 30)
    monkeypatch.setattr(worker.executor, "submit", lambda *args: None)
    monkeypatch.setattr(worker, "remux", lambda path: pytest.fail("변경된 원본 처리 금지"))
    path = tmp_path / "changing.ts"
    path.write_bytes(b"one")
    worker.submit(str(path))
    worker._dispatch_ready(0)
    worker._dispatch_ready(30)
    assert str(path) in worker.processing_files
    path.write_bytes(b"changed")
    worker.process(str(path))
    assert not worker.processing_files
    assert str(path) in worker._candidates and worker.retry_queue.empty()
    assert path.read_bytes() == b"changed"
