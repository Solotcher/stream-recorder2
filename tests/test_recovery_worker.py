"""녹화 파일 자동 복구 워커 계약 검증 (2026-10-20 — 사용자 요청 컨테이너 워커).

설계 합의: 손상 감지 → untrunc/정규화 복구 → A/V 정렬(>2% 불일치 시) →
복구본 <base>_recovered.mp4 저장 + 깨진 원본은 같은 폴더의 _손상원본/으로 이동(선택 B).
안전 장치: 진행 중 녹화(active_pids 경로) 제외 + 최근 수정 파일 제외 +
연속 스캔 간 크기 변동 파일 제외 — 녹화 중인 파일은 절대 손대지 않는다.

워커는 순수 표준 라이브러리로만 동작(독립 컨테이너 — app 임포트 없음)하므로
ffprobe/서브프로세스 실행부는 주입형으로 교체해 순수 로직을 검증한다.
"""

import json
import os
import time
from pathlib import Path

import pytest

from scripts.recovery_worker import (
    RecoveryWorker,
    classify_probe_result,
    load_active_paths,
)

pytestmark = pytest.mark.usefixtures("valid_media")


def _make_worker(tmp_path: Path, probe_results: dict | None = None, **overrides) -> RecoveryWorker:
    """ffprobe를 가짜로 주입한 워커 (파일 내용 기반 조회)."""
    results = probe_results or {}

    def fake_ffprobe(path: str) -> dict | None:
        return results.get(str(Path(path)))

    return RecoveryWorker(
        output_dir=str(tmp_path / "output"),
        active_pids_path=str(tmp_path / "data" / "active_pids.json"),
        ffprobe=fake_ffprobe,
        runner=lambda cmd: 0,
        **overrides,
    )


# ── 재시도 상한 (검수 I6 — 영구 고장 파일의 무한 재시도 차단) ──────────────


def _seed_broken_candidate(worker: RecoveryWorker, name: str = "broken.mp4") -> str:
    worker.output_dir.mkdir(parents=True, exist_ok=True)
    path = worker.output_dir / name
    path.write_bytes(b"x" * 4096)
    # 최근 수정 파일은 '녹화 중 가능성'으로 제외되므로 mtime을 1시간 전으로 되돌린다
    old = time.time() - 3600
    os.utime(path, (old, old))
    return str(path)


def test_scan_candidates_excludes_exhausted(tmp_path):
    worker = _make_worker(tmp_path)
    path = _seed_broken_candidate(worker)
    cap = worker.MAX_RECOVERY_RETRIES
    worker._attempts[path] = {"retries": cap, "last_error": "untrunc-failed"}

    candidates = worker.scan_candidates({})

    assert path not in candidates
    assert path in worker._last_exhausted


def test_scan_candidates_includes_below_cap(tmp_path):
    worker = _make_worker(tmp_path)
    path = _seed_broken_candidate(worker)
    worker._attempts[path] = {"retries": worker.MAX_RECOVERY_RETRIES - 1}

    candidates = worker.scan_candidates({})

    assert path in candidates
    assert path not in worker._last_exhausted


def test_finalize_failure_preserves_retry_count(tmp_path, monkeypatch):
    """finalize 실패 시에도 누적 재시도 횟수는 리셋되지 않는다(검수 Minor)."""
    import json

    victim, probes = _plant_victim(
        tmp_path, probe={"ok": False, "duration": None, "v": None, "a": None}
    )
    ref = victim.parent / "ref.mp4"
    ref.write_bytes(b"r" * 100)
    _old_mtime(ref)
    probes[str(ref)] = {"ok": True, "duration": 100.0, "v": 100.0, "a": 100.0}

    w = _make_orchestration_worker(tmp_path, probes, lambda cmd: 0)
    # untrunc 성공 경로: _fixed 파일 생성
    w.runner = lambda cmd: (
        (Path(cmd[2] + "_fixed.mp4").write_bytes(b"f"), 0)[1] if cmd[0] == "untrunc" else 0
    )
    # 사전 누적 3회 시드
    af = _attempts_file(tmp_path)
    af.parent.mkdir(parents=True, exist_ok=True)
    af.write_text(json.dumps({str(victim): {"retries": 3, "last_error": "x"}}), encoding="utf-8")
    w._attempts = json.loads(af.read_text(encoding="utf-8"))

    def boom(*args, **kwargs):
        raise RuntimeError("finalize 실패")

    monkeypatch.setattr(w, "finalize", boom)
    w.scan_once({})

    data = json.loads(af.read_text(encoding="utf-8"))
    entry = data.get(str(victim)) or {}
    assert entry.get("retries") == 4, f"카운터가 리셋됐다: {entry}"


def _old_mtime(path: Path, minutes: int = 60) -> None:
    past = time.time() - minutes * 60
    os.utime(path, (past, past))


# ── 분류 계약 ────────────────────────────────────────────────────────────


def test_classify_broken_when_ffprobe_fails():
    """ffprobe 실패(moov 없음) → 'broken' — untrunc 경로."""
    assert classify_probe_result(None) == "broken"
    assert classify_probe_result({"ok": False, "duration": None, "v": None, "a": None}) == "broken"


def test_classify_needs_normalize_when_duration_missing():
    """재생은 되지만 duration 미상(강제종료된 fragmented) → 'needs_normalize'."""
    result = {"ok": True, "duration": None, "v": None, "a": None}
    assert classify_probe_result(result) == "needs_normalize"
    result2 = {"ok": True, "duration": 0.0, "v": 0.0, "a": 0.0}
    assert classify_probe_result(result2) == "needs_normalize"


def test_classify_healthy_when_duration_present():
    """duration 있으면 정상 — 스킵."""
    result = {"ok": True, "duration": 300.5, "v": 300.4, "a": 300.5}
    assert classify_probe_result(result) == "healthy"


# ── 진행 중 녹화 제외 계약 ──────────────────────────────────────────────


def test_load_active_paths_reads_output_paths(tmp_path):
    """active_pids.json의 metadata.output_path 목록을 제외 집합으로 읽는다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "active_pids.json").write_text(
        json.dumps(
            {
                "ch1": {"pid": 111, "metadata": {"output_path": "/app/output/bbang/a.mp4"}},
                "ch2": {"pid": 222, "metadata": {"output_path": "/app/output/yuna/b.mp4"}},
                "ch3": {"pid": 333, "metadata": {}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    paths = load_active_paths(str(data_dir / "active_pids.json"))
    assert paths == {"/app/output/bbang/a.mp4", "/app/output/yuna/b.mp4"}


def test_load_active_paths_missing_file_is_empty(tmp_path):
    """파일 없으면 빈 집합 — 워커 크래시 금지."""
    assert load_active_paths(str(tmp_path / "nonexistent.json")) == set()


# ── 후보 스캔 계약 (안전 장치 3중) ────────────────────────────────────────


def test_scan_candidates_excludes_active_and_recent_and_unstable(tmp_path):
    """진행 중/최근 수정/크기 변동 파일은 후보에서 제외된다."""
    w = _make_worker(tmp_path)
    out = tmp_path / "output"
    (out / "bbang").mkdir(parents=True)

    active_file = out / "bbang" / "active.mp4"
    active_file.write_bytes(b"x" * 100)
    _old_mtime(active_file)
    recent_file = out / "bbang" / "recent.mp4"
    recent_file.write_bytes(b"x" * 100)  # 방금 생성 — stale 미만

    growing_file = out / "bbang" / "growing.mp4"
    growing_file.write_bytes(b"x" * 100)
    _old_mtime(growing_file)

    stable_file = out / "bbang" / "stable.mp4"
    stable_file.write_bytes(b"x" * 100)
    _old_mtime(stable_file)

    # 1차 스캔: growing의 현재 크기를 기록 → 직후 크기 변화 시킴
    state: dict = {}
    w.scan_candidates(state)
    growing_file.write_bytes(b"x" * 200)  # 아직 녹화 중 — 크기 변동
    # 크기 가드의 배타적 발동 검증(리뷰 #4): mtime을 다시 과거로 되돌려
    # stale 가드가 아닌 크기 가드가 이 제외를 담당하게 만든다
    _old_mtime(growing_file)
    cands2 = w.scan_candidates(state)

    assert str(growing_file) not in cands2, "크기가 변한 파일은 녹화 중 가능성 — 제외"
    assert str(recent_file) not in cands2, "최근 수정 파일 — 제외"
    assert str(stable_file) in cands2, "안정 파일은 후보"
    # active는 경로 주입 없이는 모름 — 아래에서 별도 검증


def test_scan_candidates_excludes_active_paths(tmp_path):
    """active_pids에 등록된 경로는 크기가 안정돼도 후보에서 제외된다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    out = tmp_path / "output"
    (out / "bbang").mkdir(parents=True)
    live = out / "bbang" / "live.mp4"
    live.write_bytes(b"x" * 100)
    _old_mtime(live)
    normal = out / "bbang" / "normal.mp4"
    normal.write_bytes(b"x" * 100)
    _old_mtime(normal)
    # 실제 스캔되는 경로와 동일한 문자열로 활성 등록 (운영에선 /app/output 접두로 일치)
    (data_dir / "active_pids.json").write_text(
        json.dumps({"ch1": {"pid": 1, "metadata": {"output_path": str(live)}}}),
        encoding="utf-8",
    )

    w = RecoveryWorker(
        output_dir=str(out),
        active_pids_path=str(data_dir / "active_pids.json"),
        ffprobe=lambda p: {"ok": True, "duration": 1.0, "v": 1.0, "a": 1.0},
        runner=lambda cmd: 0,
    )
    cands = w.scan_candidates({})
    assert str(live) not in cands, "진행 중 녹화 경로 — 절대 후보 금지"
    assert str(normal) in cands


def test_scan_candidates_excludes_archive_dirs_and_processed(tmp_path):
    """f/ 아카이브, _손상원본/, 복구 하위폴더, _recovered/_fixed 접미 파일은 제외."""
    out = tmp_path / "output"
    for d in ["f/손상원본", "f/복구완료", "yunamong_/_손상원본", "yunamong_"]:
        (out / d).mkdir(parents=True, exist_ok=True)
    archive = out / "f" / "복구완료" / "old.mp4"
    archive.write_bytes(b"x" * 10)
    _old_mtime(archive)
    trash = out / "yunamong_" / "_손상원본" / "b.mp4"
    trash.write_bytes(b"x" * 10)
    _old_mtime(trash)
    done = out / "yunamong_" / "20260101_x_recovered.mp4"
    done.write_bytes(b"x" * 10)
    _old_mtime(done)
    fixed = out / "yunamong_" / "20260102_x.mp4_fixed.mp4"
    fixed.write_bytes(b"x" * 10)
    _old_mtime(fixed)
    fresh = out / "yunamong_" / "20260103_ok.mp4"
    fresh.write_bytes(b"x" * 10)
    _old_mtime(fresh)

    w = _make_worker(tmp_path)
    cands = w.scan_candidates({})
    assert str(archive) not in cands, "f/ 아카이브 폴더는 수동 관리 — 제외"
    assert str(trash) not in cands
    assert str(done) not in cands, "_recovered 접미 = 이미 처리됨"
    assert str(fixed) not in cands, "_fixed = 복구 중간 산출물"
    assert str(fresh) in cands


# ── 참조 파일 선정 계약 ──────────────────────────────────────────────────


def test_pick_reference_prefers_same_dir_then_global(tmp_path):
    """같은 폴더 정상본 우선(전역에 더 최신이 있어도) → 같은 폴더에 없으면 전역 최신."""
    out = tmp_path / "output"
    for d in ["suki", "yuna"]:
        (out / d).mkdir(parents=True)

    # suki 폴더: 깨진 파일 + 같은 폴더 정상 참조 (100분 전)
    same_dir_ref = out / "suki" / "ref_same.mp4"
    same_dir_ref.write_bytes(b"x")
    _old_mtime(same_dir_ref, minutes=100)
    broken_in_suki = out / "suki" / "20260101_x.mp4"
    broken_in_suki.write_bytes(b"x")
    _old_mtime(broken_in_suki)

    # yuna 폴더: 더 최신(10분 전) 정상 참조 + 깨진 파일
    global_ref = out / "yuna" / "ref_global.mp4"
    global_ref.write_bytes(b"x")
    _old_mtime(global_ref, minutes=10)
    broken_in_yuna = out / "yuna" / "20260101_y.mp4"
    broken_in_yuna.write_bytes(b"x")
    _old_mtime(broken_in_yuna)

    healthy = lambda d: {"ok": True, "duration": d, "v": d, "a": d}  # noqa: E731
    probes = {
        str(same_dir_ref): healthy(500.0),
        str(global_ref): healthy(900.0),
        str(broken_in_suki): None,
        str(broken_in_yuna): None,
    }

    w = _make_worker(tmp_path, probes)
    # 같은 폴더에 정상본이 있으면 최우선 — 전역 최신(900초)보다 우선한다
    assert w.pick_reference(str(broken_in_suki)) == str(same_dir_ref)
    # 같은 폴더(yuna)의 정상본이 선택됨
    w2 = _make_worker(tmp_path, probes)
    assert w2.pick_reference(str(broken_in_yuna)) == str(global_ref)


def test_pick_reference_none_when_no_healthy(tmp_path):
    """정상 참조가 없으면 None — 복구 불가 명시."""
    out = tmp_path / "output"
    (out / "suki").mkdir(parents=True)
    w = _make_worker(tmp_path, {})
    assert w.pick_reference(str(out / "suki" / "x.mp4")) is None


# ── 마무리 동작 계약 (선택 B: 원본 → _손상원본/) ─────────────────────────


def test_recovered_audio_required_when_present(tmp_path, monkeypatch):
    out = tmp_path / "output"
    out.mkdir()
    original = out / "broken.mp4"
    original.write_bytes(b"broken")
    _old_mtime(original)
    temp = out / "tmp.mp4"
    temp.write_bytes(b"silent")
    worker = _make_worker(
        tmp_path, {str(original): {"a": 30}, str(temp): {"ok": True, "duration": 30}}
    )
    monkeypatch.setattr(
        "scripts.media_integrity._inspect", lambda path: {"state": "ok", "audio": False}
    )
    with pytest.raises(ValueError):
        worker.finalize(str(original), str(temp))
    assert original.exists() and not (out / "broken_recovered.mp4").exists()


def test_finalize_preserves_original(tmp_path):
    """복구 성공: 깨진 원본은 _손상원본/으로, 복구본은 _recovered.mp4로."""
    out = tmp_path / "output" / "suki"
    out.mkdir(parents=True)
    original = out / "20260101_stream.mp4"
    original.write_bytes(b"broken")
    _old_mtime(original)  # TOCTOU stale 재검증 통과용 — 노화
    recovered_tmp = tmp_path / "recovered_tmp.mp4"
    recovered_tmp.write_bytes(b"recovered")
    healthy = {
        str(Path(str(recovered_tmp))): {
            "ok": True,
            "duration": 300.0,
            "v": 299.0,
            "a": 300.0,
        }
    }

    w = _make_worker(tmp_path, healthy)
    final = w.finalize(str(original), str(recovered_tmp))

    assert final == str(out / "20260101_stream_recovered.mp4")
    assert (out / "20260101_stream_recovered.mp4").exists()
    assert original.read_bytes() == b"broken"


def test_finalize_preserves_previous_archives(tmp_path):
    """_손상원본/에 같은 이름이 있으면 타임스탬프 접미로 충돌 회피."""
    out = tmp_path / "output" / "suki"
    (out / "_손상원본").mkdir(parents=True)
    (out / "_손상원본" / "20260101_stream.mp4").write_bytes(b"older")
    original = out / "20260101_stream.mp4"
    original.write_bytes(b"broken-new")
    _old_mtime(original)  # TOCTOU stale 재검증 통과용 — 노화
    recovered_tmp = tmp_path / "tmp.mp4"
    recovered_tmp.write_bytes(b"recovered")
    healthy = {
        str(Path(str(recovered_tmp))): {
            "ok": True,
            "duration": 300.0,
            "v": 300.0,
            "a": 300.0,
        }
    }

    w = _make_worker(tmp_path, healthy)
    final = w.finalize(str(original), str(recovered_tmp))
    assert final == str(out / "20260101_stream_recovered.mp4")
    moved = list((out / "_손상원본").glob("20260101_stream*.mp4"))
    assert len(moved) == 1 and original.read_bytes() == b"broken-new"


# ── A/V 싱크 계약 ──────────────────────────────────────────────────────


def test_av_sync_factor_computed_from_durations(tmp_path):
    """비디오/오디오 duration 비율로 리타이밍 factor 산출 (세션 실측 재현)."""
    w = _make_worker(tmp_path, {})
    # v=11278.782, a=9557.504 (2.33GB 실측값) → factor ≈ 0.84742
    factor = w.av_sync_factor(v_duration=11278.782, a_duration=9557.504)
    assert abs(factor - 0.847418) < 0.0005


def test_av_sync_factor_none_when_balanced(tmp_path):
    """A/V가 2% 이내로 일치하면 리타이밍 불필요(None)."""
    w = _make_worker(tmp_path, {})
    assert w.av_sync_factor(v_duration=300.0, a_duration=302.0) is None
    assert w.av_sync_factor(v_duration=302.0, a_duration=300.0) is None


# ── finalize TOCTOU 방어 계약 (리뷰 #6) ─────────────────────────────────


def _healthy_probe(_path):
    return {"ok": True, "duration": 300.0, "v": 300.0, "a": 300.0}


def test_finalize_aborts_when_original_recently_modified(tmp_path):
    """스캔-처리 사이 원본이 수정됐으면 이동 중단 — 원본/복구 산출 모두 보존."""
    out = tmp_path / "output" / "suki"
    out.mkdir(parents=True)
    original = out / "20260101_stream.mp4"
    original.write_bytes(b"broken")
    _old_mtime(original)
    recovered_tmp = tmp_path / "tmp.mp4"
    recovered_tmp.write_bytes(b"recovered")

    w = _make_worker(tmp_path, {})
    # 스캔 이후 누군가 원본을 건드림 (mtime 최신화)
    os.utime(original, None)

    with pytest.raises(RuntimeError, match="최근에 수정"):
        w.finalize(str(original), str(recovered_tmp), state={})
    assert original.exists(), "원본은 그대로"
    assert not (out / "_손상원본").exists(), "이동 중단 — 대상 폴더도 안 만든다"
    assert not recovered_tmp.exists(), "복구 산출물은 폐기"


def test_finalize_aborts_when_original_registered_active(tmp_path):
    """스캔-처리 사이 원본이 진행 중 녹화로 등록됐으면 이동 중단."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    out = tmp_path / "output" / "suki"
    out.mkdir(parents=True)
    original = out / "20260101_stream.mp4"
    original.write_bytes(b"broken")
    _old_mtime(original)
    (data_dir / "active_pids.json").write_text(
        json.dumps({"ch1": {"pid": 1, "metadata": {"output_path": str(original)}}}),
        encoding="utf-8",
    )
    recovered_tmp = tmp_path / "tmp.mp4"
    recovered_tmp.write_bytes(b"recovered")

    w = RecoveryWorker(
        output_dir=str(tmp_path / "output"),
        active_pids_path=str(data_dir / "active_pids.json"),
        ffprobe=_healthy_probe,
        runner=lambda cmd: 0,
    )
    with pytest.raises(RuntimeError, match="진행 중 녹화"):
        w.finalize(str(original), str(recovered_tmp), state={})
    assert original.exists()
    assert not recovered_tmp.exists()


# ── scan_once 오케스트레이션 계약 (리뷰 #5) ─────────────────────────────


def _make_orchestration_worker(tmp_path, probes, runner=None, **overrides):
    def fake_ffprobe(path):
        p = str(Path(path))
        if p in probes:
            return probes[p]
        # 중간/최종 산출물은 정상으로 간주 (파일명 기반)
        if any(marker in p for marker in ("_normalized", "_fixed", "_recovered", "_sync")):
            return {"ok": True, "duration": 300.0, "v": 300.0, "a": 300.0}
        return None

    return RecoveryWorker(
        output_dir=str(tmp_path / "output"),
        active_pids_path=str(tmp_path / "data" / "active_pids.json"),
        ffprobe=fake_ffprobe,
        runner=runner or (lambda cmd: 0),
        **overrides,
    )


def _plant_victim(tmp_path, name="20260101_v.mp4", probe=None, folder="suki"):
    out = tmp_path / "output" / folder
    out.mkdir(parents=True, exist_ok=True)
    victim = out / name
    victim.write_bytes(b"x")
    _old_mtime(victim)
    probes = {str(victim): probe}
    return victim, probes


def test_scan_once_recovers_needs_normalize(tmp_path):
    """needs_normalize → 리먹스 → finalize 전 체인."""
    victim, probes = _plant_victim(
        tmp_path, probe={"ok": True, "duration": None, "v": None, "a": None}
    )

    def fake_runner(cmd):
        if cmd[0] == "ffmpeg":
            Path(cmd[-2]).write_bytes(b"normalized")  # 출력 경로 = cmd[-2] ("-y" 직전)
            return 0
        return 0

    w = _make_orchestration_worker(tmp_path, probes, fake_runner)
    report = w.scan_once({})

    expected = str(victim.with_name(victim.stem + "_recovered.mp4"))
    assert report["recovered"] == [expected]
    assert Path(expected).exists()
    assert victim.exists()


def test_scan_once_normalize_failure_reports_skip(tmp_path):
    """normalize 실패 → skip 리포트, 원본 보존."""
    victim, probes = _plant_victim(
        tmp_path, probe={"ok": True, "duration": None, "v": None, "a": None}
    )

    def fail_ffmpeg(cmd):
        if cmd[0] == "ffmpeg":
            return 1
        return 0

    w = _make_orchestration_worker(tmp_path, probes, fail_ffmpeg)
    report = w.scan_once({})

    assert report["recovered"] == []
    assert report["skipped"] and report["skipped"][0]["reason"] == "normalize-failed"
    assert victim.exists(), "원본은 그대로"


def test_scan_once_broken_no_reference_reports_skip(tmp_path):
    """broken인데 참조가 없으면 복구 보류 — 원본 보존."""
    victim, probes = _plant_victim(tmp_path, probe=None)
    w = _make_orchestration_worker(tmp_path, probes)
    report = w.scan_once({})

    assert report["skipped"] and report["skipped"][0]["reason"] == "no-reference"
    assert victim.exists()


def test_scan_once_broken_untrunc_failure_reports_skip(tmp_path):
    """untrunc 실패 → skip 리포트, 원본/중간산출물 정리."""
    victim, probes = _plant_victim(tmp_path, probe=None)
    # 같은 폴더에 정상 참조 심기
    ref = victim.parent / "ref_ok.mp4"
    ref.write_bytes(b"r")
    _old_mtime(ref)
    probes[str(ref)] = {"ok": True, "duration": 300.0, "v": 300.0, "a": 300.0}

    def fail_untrunc(cmd):
        if cmd[0] == "untrunc":
            return 1
        return 0

    w = _make_orchestration_worker(tmp_path, probes, fail_untrunc)
    report = w.scan_once({})

    assert report["skipped"] and report["skipped"][0]["reason"] == "untrunc-failed"
    assert victim.exists()
    assert not (victim.parent / (victim.name + "_fixed.mp4")).exists(), "부분 산출물 정리됨"


def test_scan_once_per_file_exception_does_not_kill_cycle(tmp_path):
    """한 파일의 예외가 사이클을 죽이지 않는다 — 다음 파일은 복구까지 완주."""
    # 서로 다른 폴더에 배치 — victim2의 참조 탐색이 victim1을 건드리지 않게
    victim1, probes = _plant_victim(tmp_path, name="20260101_a.mp4", probe=None, folder="suki")
    victim2, probes2 = _plant_victim(tmp_path, name="20260102_b.mp4", probe=None, folder="yuna")
    probes.update(probes2)
    # victim2 폴더에 건강한 참조 심기
    ref = victim2.parent / "ref_ok.mp4"
    ref.write_bytes(b"r")
    _old_mtime(ref)
    probes[str(ref)] = {"ok": True, "duration": 300.0, "v": 300.0, "a": 300.0}

    def exploding_ffprobe(path):
        p = str(Path(path))
        if p == str(victim1):
            raise RuntimeError("probe boom")
        if p in probes:
            return probes[p]
        # 중간/최종 산출물은 정상으로 간주
        if any(marker in p for marker in ("_fixed", "_recovered", "_sync", "_normalized")):
            return {"ok": True, "duration": 300.0, "v": 300.0, "a": 300.0}
        return None

    def fake_runner(cmd):
        if cmd[0] == "untrunc":
            Path(cmd[2] + "_fixed.mp4").write_bytes(b"recovered")
            return 0
        return 0

    w = RecoveryWorker(
        output_dir=str(tmp_path / "output"),
        active_pids_path=str(tmp_path / "data" / "active_pids.json"),
        ffprobe=exploding_ffprobe,
        runner=fake_runner,
    )
    report = w.scan_once({})

    # victim1은 예외로 스킵 — 사이클은 죽지 않고 victim2는 복구까지 완주
    reasons = [s["reason"] for s in report["skipped"]]
    assert any("probe boom" in r for r in reasons)
    expected2 = str(victim2.with_name(victim2.stem + "_recovered.mp4"))
    assert report["recovered"] == [expected2]
    assert Path(expected2).exists()
    assert victim1.exists() and victim2.exists()


def test_scan_once_untrunc_success_with_cleanup(tmp_path):
    """broken → untrunc 성공 → finalize 전 체인 + _fixed 중간산출물 정리."""
    victim, probes = _plant_victim(tmp_path, probe=None)
    ref = victim.parent / "ref_ok.mp4"
    ref.write_bytes(b"r")
    _old_mtime(ref)
    probes[str(ref)] = {"ok": True, "duration": 300.0, "v": 300.0, "a": 300.0}

    def fake_runner(cmd):
        if cmd[0] == "untrunc":
            Path(cmd[2] + "_fixed.mp4").write_bytes(b"recovered")
            return 0
        if cmd[0] == "ffmpeg":
            Path(cmd[-2]).write_bytes(b"out")
            return 0
        return 0

    w = _make_orchestration_worker(tmp_path, probes, fake_runner)
    report = w.scan_once({})

    expected = str(victim.with_name(victim.stem + "_recovered.mp4"))
    assert report["recovered"] == [expected]
    assert Path(expected).exists()
    assert victim.exists()
    # 중간 산출물은 정리되어 있어야 한다 (리뷰 #3)
    assert not (victim.parent / (victim.name + "_fixed.mp4")).exists()


# ── 복구 결과 텔레그램 통지 (P2 리뷰 Important ① 잔여분 — 2026-11-13) ─────


def test_scan_once_notifies_recovery(tmp_path):
    """복구 성공 → notifier 1회 호출, 메시지에 파일명 포함."""
    victim, probes = _plant_victim(
        tmp_path, probe={"ok": True, "duration": None, "v": None, "a": None}
    )
    sent: list[str] = []

    def fake_runner(cmd):
        if cmd[0] == "ffmpeg":
            Path(cmd[-2]).write_bytes(b"n")
            return 0
        return 0

    w = _make_orchestration_worker(
        tmp_path, probes, fake_runner, notifier=lambda msg: sent.append(msg) or True
    )
    w.scan_once({})

    assert len(sent) == 1
    assert "복구 완료" in sent[0]
    assert victim.stem in sent[0]


def test_scan_once_notifies_failure_with_reason(tmp_path):
    """복구 보류/실패 → notifier에 사유(no-reference 등) 포함."""
    victim, probes = _plant_victim(
        tmp_path, probe={"ok": False, "duration": None, "v": None, "a": None}
    )
    sent: list[str] = []
    w = _make_orchestration_worker(
        tmp_path, probes, lambda cmd: 1, notifier=lambda msg: sent.append(msg) or True
    )
    report = w.scan_once({})

    assert report["skipped"]
    assert len(sent) == 1
    assert "보류" in sent[0] or "실패" in sent[0]
    assert report["skipped"][0]["reason"] in sent[0]


def test_finalize_race_postpones_without_consuming_budget(tmp_path):
    victim, probes = _plant_victim(tmp_path, probe={"ok": True, "duration": None})
    sent = []

    def write_during_recovery(cmd):
        Path(cmd[-2]).write_bytes(b"normalized")
        victim.touch()
        return 0

    worker = _make_orchestration_worker(
        tmp_path, probes, write_during_recovery, notifier=sent.append
    )
    for _ in range(10):
        _old_mtime(victim)
        result = worker.scan_once({})
        assert "최근" in result["skipped"][0]["reason"]
        assert not worker._attempts and not result["exhausted"]
    assert victim.read_bytes() == b"x"
    assert "보류" in sent[-1]


def test_failure_cap_notifies_once_even_across_restart(tmp_path):
    victim, probes = _plant_victim(tmp_path, probe={"ok": True, "duration": None})
    sent = []
    for _ in range(5):
        worker = _make_orchestration_worker(tmp_path, probes, lambda cmd: 1, notifier=sent.append)
        worker.scan_once({})
    assert "3/5" in sent[2]
    assert "자동 복구 중단" in sent[4] and "수동" in sent[4]
    assert "자동 재시도" not in sent[4]
    again = _make_orchestration_worker(tmp_path, probes, lambda cmd: 1, notifier=sent.append)
    assert again.scan_once({})["exhausted"] == [str(victim)]
    assert len(sent) == 5


def test_no_notify_when_all_healthy(tmp_path):
    """healthy뿐이면 notifier 미호출 — 노이즈 금지."""
    victim, probes = _plant_victim(
        tmp_path,
        probe={"ok": True, "duration": 100.0, "v": 100.0, "a": 100.0},
    )
    sent: list[str] = []
    w = _make_orchestration_worker(
        tmp_path, probes, lambda cmd: 0, notifier=lambda msg: sent.append(msg) or True
    )
    report = w.scan_once({})

    assert report["recovered"] == []
    assert sent == []


def test_notifier_error_absorbed(tmp_path):
    """notifier 예외가 복구 사이클을 죽이지 않는다."""
    victim, probes = _plant_victim(
        tmp_path, probe={"ok": True, "duration": None, "v": None, "a": None}
    )

    def boom(msg):
        raise RuntimeError("network down")

    def fake_runner(cmd):
        if cmd[0] == "ffmpeg":
            Path(cmd[-2]).write_bytes(b"n")
            return 0
        return 0

    w = _make_orchestration_worker(tmp_path, probes, fake_runner, notifier=boom)
    report = w.scan_once({})

    assert report["recovered"]  # 복구 자체는 정상 완료


# ── 시도 상태 영속 (2026-11-17 — P2 리뷰 Important ① 잔여분) ────────────────


def _attempts_file(tmp_path):
    return tmp_path / "output" / ".recovery_attempts.json"


def test_failure_persists_attempt(tmp_path):
    """복구 실패 → 시도 상태가 파일로 영속된다 (재시작 후에도 보존)."""
    import json

    victim, probes = _plant_victim(
        tmp_path, probe={"ok": False, "duration": None, "v": None, "a": None}
    )
    ref = victim.parent / "ref.mp4"
    ref.write_bytes(b"r" * 100)
    _old_mtime(ref)
    probes[str(ref)] = {"ok": True, "duration": 100.0, "v": 100.0, "a": 100.0}

    w = _make_orchestration_worker(tmp_path, probes, lambda cmd: 1)  # untrunc 실패
    report = w.scan_once({})

    assert report["skipped"]
    af = _attempts_file(tmp_path)
    assert af.exists(), "시도 상태 파일이 영속되어야 한다"
    data = json.loads(af.read_text(encoding="utf-8"))
    entry = next(e for e in data.values() if e["retries"] >= 1)
    assert "untrunc-failed" in entry["last_error"] or "error" in entry["last_error"]


def test_attempts_survive_restart(tmp_path):
    """워커 재시작(새 인스턴스) 후에도 시도 횟수가 보존·누적된다."""
    victim, probes = _plant_victim(
        tmp_path, probe={"ok": False, "duration": None, "v": None, "a": None}
    )
    ref = victim.parent / "ref.mp4"
    ref.write_bytes(b"r" * 100)
    _old_mtime(ref)
    probes[str(ref)] = {"ok": True, "duration": 100.0, "v": 100.0, "a": 100.0}

    w1 = _make_orchestration_worker(tmp_path, probes, lambda cmd: 1)
    w1.scan_once({})

    w2 = _make_orchestration_worker(tmp_path, probes, lambda cmd: 1)
    report = w2.scan_once({})

    assert report["skipped"]
    data = json.loads(_attempts_file(tmp_path).read_text(encoding="utf-8"))
    entry = next(e for e in data.values())
    assert entry["retries"] == 2  # 재시작 전 1회 + 재시작 후 1회


def test_recovered_clears_attempt(tmp_path):
    """복구 성공 → 시도 상태 항목이 제거된다(정상 복구 완료)."""
    victim, probes = _plant_victim(
        tmp_path, probe={"ok": False, "duration": None, "v": None, "a": None}
    )
    ref = victim.parent / "ref.mp4"
    ref.write_bytes(b"r" * 100)
    _old_mtime(ref)
    probes[str(ref)] = {"ok": True, "duration": 100.0, "v": 100.0, "a": 100.0}

    w = _make_orchestration_worker(tmp_path, probes, lambda cmd: 1)
    w.scan_once({})  # 1회 실패

    # 두 번째 사이클: untrunc 성공으로 전환
    w.runner = lambda cmd: (
        (Path(cmd[2] + "_fixed.mp4").write_bytes(b"f"), 0)[1] if cmd[0] == "untrunc" else 0
    )
    report = w.scan_once({})

    assert report["recovered"]
    data = json.loads(_attempts_file(tmp_path).read_text(encoding="utf-8"))
    # 성공한 파일의 항목은 제거되어야 한다
    assert str(victim) not in data


def test_no_reference_not_counted_as_attempt(tmp_path):
    """no-reference 보류는 시도 자체가 아니므로 시도 상태에 기록하지 않는다."""
    victim, probes = _plant_victim(
        tmp_path, probe={"ok": False, "duration": None, "v": None, "a": None}
    )
    sent = []
    w = _make_orchestration_worker(
        tmp_path, probes, lambda cmd: 1, notifier=lambda msg: sent.append(msg) or True
    )
    report = w.scan_once({})

    assert any(s["reason"] == "no-reference" for s in report["skipped"])
    af = _attempts_file(tmp_path)
    if af.exists():
        data = json.loads(af.read_text(encoding="utf-8"))
        assert all("no-reference" not in str(e) for e in data.values())
