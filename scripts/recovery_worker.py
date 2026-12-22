"""녹화 파일 자동 복구 워커 (2026-10-20 — 사용자 요청 컨테이너 워커).

손상 녹화 파일을 주기적으로 검사해 자동 복구한다:
  1. 안전 장치 3중으로 녹화 중인 파일은 절대 손대지 않는다
     - active_pids.json(진행 중 녹화)의 output_path 제외
     - 최근 수정(stale_minutes 이내) 파일 제외 — 녹화 중엔 mtime가 계산 갱신됨
     - 연속 스캔 간 크기가 변한 파일 제외 (벨트&서스펜더스)
  2. 건강 분류 (ffprobe)
     - broken: ffprobe 실패(moov 없음 등) → untrunc 인덱스 재구축
     - needs_normalize: 재생은 되나 duration 미상(강제종료된 fragmented mp4)
       → 무손실 리먹스로 정규화
     - healthy: 스킵
  3. untrunc 복구 후 A/V 싱크 검사 — 비디오/오디오 duration이 2% 이상
     어긋나면 오디오(실제 시간과 일치하는 ground truth)에 맞춰
     -itsscale 무손실 리타이밍(-c copy, 재인코딩 없음)한다.
  4. 복구 성공: <base>_recovered.mp4 저장 + 깨진 원본은 같은 폴더의
     _손상원본/으로 이동 (사용자 선택 B).

독립 컨테이너에서 실행된다 — app 임포트 없이 순수 표준 라이브러리만 사용.
복구 결과는 텔레그램으로 통지된다(옵트인 — enc: 토큰 복호화 불가 컨테이너
특성상 평문 토큰을 환경변수로 줄 때만 발송; P2 리뷰 Important ①).
ffprobe/서브프로세스 실행부는 주입형이어서 단위 테스트가 가짜로 교체한다.
"""

import argparse
import html
import json
import logging
import os

if __package__:
    from scripts import media_integrity as integrity
else:
    import media_integrity as integrity
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

logger = logging.getLogger("recovery_worker")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)

# 스캔에서 제외하는 폴더명 (상대경로의 임의 깊이 구성 요소와 비교)
# f/는 사용자 수동 아카이브, _손상원본/복구완료/중간산출물은 복구 작업 산출물 폴더.
DEFAULT_EXCLUDE_DIRS = frozenset({"f", "_손상원본", "손상원본", "복구완료", "중간산출물"})

# 참조 후보의 최소 길이(초) — 너무 짧은 파일은 untrunc 참조로 부적합
MIN_REFERENCE_SECONDS = 60.0
# A/V 싱크 허용 오차 (이 비율 이상 어긋나면 리타이밍)
AV_SYNC_TOLERANCE = 0.02
# 전역 참조 탐색 시 ffprobe로 조사하는 최대 파일 수 (스캔 비용 상한)
MAX_GLOBAL_REFERENCE_PROBES = 20
# 실행 인스턴스 상호 배제 잠금 파일 (데몬/--once 동시 실행 방지)
LOCK_FILENAME = ".recovery_worker.lock"
# 알림 목록의 항목 표시 상한 (메시지 폭주 방지)
_NOTIFY_MAX_ITEMS = 10

_MISSING = object()


def notify_telegram(message: str) -> bool:
    """복구 결과 텔레그램 통지 — 순수 표준 라이브러리(urllib)만 사용.

    P2 리뷰 Important ① 잔여분(복구 결과가 로그에만 존재해 사용자가
    인지하지 못함)을 닫는다. 환경변수 미설정 시 조용히 False —
    모든 예외는 흡수된다(복구 사이클 생존 우선).
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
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
            return resp.status == 200
    except (urllib.error.URLError, OSError) as exc:
        logger.warning(f"[복구알림] 전송 실패(무시): {exc}")
        return False


def classify_probe_result(probe: dict | None) -> str:
    """ffprobe 결과를 복구 분류로 바꾼다 (순수 함수).

    broken:          ffprobe 실패 — moov 없음 등 전체 파손 (untrunc 경로)
    needs_normalize: 재생은 되나 duration 미상 — 극초기(데이터 직전) 강제종료
                     등 드문 경우. 주의(2026-10-21 실측): 강제종료된
                     fragmented mp4는 fragment walk로 duration이 계산되어
                     healthy로 분류된다 — 복구 불필요한 정상 파일이며,
                     이것이 frag_mp4 도입의 의도다.
    healthy:         정상 — 아무것도 하지 않는다
    """
    if probe is None or not probe.get("ok"):
        return "broken"
    duration = probe.get("duration")
    if duration is None or duration <= 0:
        return "needs_normalize"
    return "healthy"


def load_active_paths(active_pids_path: str) -> set[str]:
    """active_pids.json에서 진행 중 녹화의 output_path 집합을 읽는다.

    파일이 없거나 파손돼도 빈 집합을 반환한다 (워커 크래시 금지) —
    이 경우 안전 장치는 stale/크기 가드가 담당한다.
    """
    try:
        with open(active_pids_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(data, dict):
        return set()
    paths: set[str] = set()
    for info in data.values():
        if not isinstance(info, dict):
            continue
        metadata = info.get("metadata")
        if isinstance(metadata, dict):
            path = metadata.get("output_path")
            if isinstance(path, str) and path:
                paths.add(path)
    return paths


def real_ffprobe(path: str) -> dict | None:
    """ffprobe로 재생 가능성/duration/A·V duration을 조사한다.

    반환: {"ok": bool, "duration": float|None, "v": float|None, "a": float|None}
    ffprobe가 실패하면 None (broken 분류).
    """

    def _dur(value) -> float | None:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_entries",
                "format=duration:stream=codec_type,duration",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return None
    fmt = payload.get("format") or {}
    v_duration: float | None = None
    a_duration: float | None = None
    for stream in payload.get("streams") or []:
        if stream.get("codec_type") == "video":
            v_duration = _dur(stream.get("duration")) or v_duration
        elif stream.get("codec_type") == "audio":
            a_duration = _dur(stream.get("duration")) or a_duration
    return {
        "ok": True,
        "duration": _dur(fmt.get("duration")),
        "v": v_duration,
        "a": a_duration,
    }


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


class RecoveryDeferredError(RuntimeError):
    """스캔 이후 원본이 변경되어 이번 작업만 보류한다."""


class RecoveryWorker:
    """손상 녹화 검사·복구 워커."""

    def __init__(
        self,
        output_dir: str,
        active_pids_path: str,
        *,
        stale_minutes: float = 15.0,
        interval: int = 1800,
        ffprobe=None,
        runner=None,
        exclude_dirs: frozenset[str] = DEFAULT_EXCLUDE_DIRS,
        notifier=None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.active_pids_path = active_pids_path
        self.stale_minutes = stale_minutes
        self.interval = interval
        self.ffprobe = ffprobe or real_ffprobe
        # runner(cmd: list[str]) -> int — 서브프로세스 실행 (테스트 주입용)
        self.runner = runner or self._run_cmd
        self.exclude_dirs = frozenset(exclude_dirs)
        # notifier(message: str) -> bool — 복구 결과 통지 (테스트 주입용)
        self.notifier = notifier or notify_telegram
        # 시도 상태 영속 (P2 리뷰 Important ①) — 재시작 후에도 재시도 횟수 보존
        self.attempts_path = Path(output_dir) / ".recovery_attempts.json"
        self._attempts: dict[str, dict] = self._load_attempts()
        # 재시도 상한 (검수 I6) — 초과 파일은 후보에서 제외하고 대장에 기록
        self.MAX_RECOVERY_RETRIES = 5
        self._last_exhausted: list[str] = []
        # 참조 탐색용 probe 캐시 (사이클당 1회 조사)
        self._probe_cache: dict[str, dict | None] = {}

    def _load_attempts(self) -> dict:
        """시도 상태 로드 — 파일 부재/손상 시 빈 상태 (워커 생존 우선)."""
        try:
            return json.loads(self.attempts_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_attempts(self) -> None:
        """시도 상태 영속 — 기록 실패는 경고만 (복구 사이클 생존 우선)."""
        try:
            self.attempts_path.write_text(
                json.dumps(self._attempts, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning(f"시도 상태 저장 실패(무시): {exc}")

    @staticmethod
    def _run_cmd(cmd: list[str], timeout: int = 7200) -> int:
        return subprocess.run(cmd, timeout=timeout).returncode

    # ── 탐색 ────────────────────────────────────────────────────────────

    def _probe(self, path: str) -> dict | None:
        cached = self._probe_cache.get(path, _MISSING)
        if cached is not _MISSING:
            return cached
        result = self.ffprobe(path)
        self._probe_cache[path] = result
        return result

    @staticmethod
    def _is_intermediate_name(name: str) -> bool:
        """중간 산출물 판별 — 스캔 제외용 (숨김 접두/_fixed 접미)."""
        return name.startswith(".") or name.endswith("_fixed.mp4")

    def _cleanup_workfiles(self, original: str) -> None:
        """복구 시도의 중간 산출물 정리 — 성공/실패 모든 경로에서 호출.

        untrunc의 <원본>_fixed.mp4와 retime의 숨김 산출물은 스캔 제외
        대상이라 자가 소멸되지 않으므로(리뷰 #3), 여기서 명시적으로 지운다.
        """
        for candidate in (
            original + "_fixed.mp4",
            str(Path(original).with_name("." + Path(original).stem + "_sync.mp4")),
            str(Path(original).with_name("." + Path(original).stem + "_vpart.mp4")),
            str(Path(original).with_name("." + Path(original).stem + "_normalized.mp4")),
        ):
            Path(candidate).unlink(missing_ok=True)

    def scan_candidates(self, state: dict) -> list[str]:
        """복구 검사 후보를 수집한다 (안전 장치 3중 적용).

        state: {경로: 크기} — 이전 스캔 크기. 크기가 변한 파일은 녹화 중
        가능성이 있으므로 이번 사이클에서 제외하고 크기만 갱신한다.
        """
        if not self.output_dir.exists():
            return []
        active = load_active_paths(self.active_pids_path)
        now = time.time()
        stale_seconds = self.stale_minutes * 60
        candidates: list[str] = []
        self._last_exhausted = []
        for path in sorted(self.output_dir.rglob("*.mp4")):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(self.output_dir).parts[:-1]
            if (
                ".integrity" in rel_parts
                or path.name.endswith(".tmp.mp4")
                or any(part in self.exclude_dirs for part in rel_parts)
            ):
                continue
            if self._is_intermediate_name(path.name):
                continue
            if path.name.endswith("_recovered.mp4"):
                continue  # 복구 완료본
            if str(path) in active:
                continue  # 진행 중 녹화 — 절대 금지
            # 재시도 상한 (검수 I6) — 영구 고장 파일을 30분마다 무기한 재시도하지 않는다
            if (
                int((self._attempts.get(str(path)) or {}).get("retries", 0))
                >= self.MAX_RECOVERY_RETRIES
            ):
                self._last_exhausted.append(str(path))
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if now - stat.st_mtime < stale_seconds:
                continue  # 최근 수정 — 녹화 중 가능성
            previous = state.get(str(path))
            state[str(path)] = stat.st_size
            if previous is not None and previous != stat.st_size:
                continue  # 아직 쓰이고 있다 — 다음 사이클에 재확인
            # 복구본이 이미 옆에 있으면 처리 완료로 간주
            sibling = path.with_name(path.stem + "_recovered.mp4")
            if sibling.exists():
                continue
            candidates.append(str(path))
        return candidates

    def pick_reference(self, broken_path: str) -> str | None:
        """untrunc 참조 파일 선정 — 같은 폴더 정상본 우선, 전역 최신 정상본 차선."""
        broken = Path(broken_path)
        broken_key = str(broken)
        same_dir = [
            cand
            for cand in sorted(broken.parent.glob("*.mp4"))
            if str(cand) != broken_key and not self._is_intermediate_name(cand.name)
        ]
        for cand in sorted(same_dir, key=_safe_mtime, reverse=True):
            if self._probe_is_reference(str(cand)):
                return str(cand)
        # 전역 탐색: 최신 순으로 유한 개만 조사 (스캔 비용 상한)
        global_cands: list[Path] = []
        for cand in self.output_dir.rglob("*.mp4"):
            rel_parts = cand.relative_to(self.output_dir).parts[:-1]
            if any(part in self.exclude_dirs for part in rel_parts):
                continue
            if self._is_intermediate_name(cand.name):
                continue
            if str(cand) == broken_key:
                continue
            global_cands.append(cand)
        global_cands.sort(key=_safe_mtime, reverse=True)
        for cand in global_cands[:MAX_GLOBAL_REFERENCE_PROBES]:
            if self._probe_is_reference(str(cand)):
                return str(cand)
        return None

    def _probe_is_reference(self, path: str) -> bool:
        probe = self._probe(path)
        if probe is None or not probe.get("ok"):
            return False
        duration = probe.get("duration")
        return duration is not None and duration >= MIN_REFERENCE_SECONDS

    # ── 복구 수단 ────────────────────────────────────────────────────────

    def av_sync_factor(self, v_duration: float | None, a_duration: float | None) -> float | None:
        """A/V 리타이밍 factor — 오디오(실제 시간 ground truth)에 맞춘다.

        2% 이내 어긋남이면 None (리타이밍 불필요).
        """
        if not v_duration or not a_duration:
            return None
        ratio = v_duration / a_duration
        if abs(ratio - 1.0) <= AV_SYNC_TOLERANCE:
            return None
        return a_duration / v_duration

    def run_untrunc(self, reference: str, broken: str) -> str | None:
        """untrunc로 인덱스를 재구축한다 — <broken>_fixed.mp4 생성."""
        fixed = broken + "_fixed.mp4"
        # 이전 실패 실행의 부분 산출물이 성공으로 오인되지 않게 먼저 제거
        Path(fixed).unlink(missing_ok=True)
        rc = self.runner(["untrunc", reference, broken])
        if rc != 0 or not Path(fixed).exists():
            logger.error(f"untrunc 실패(rc={rc}): {broken}")
            Path(fixed).unlink(missing_ok=True)  # 부분 산출물 방치 금지 (리뷰 #3)
            return None
        return fixed

    def retime_video(self, path: str, factor: float) -> str | None:
        """비디오 타임스탬프를 factor로 조정해 A/V를 정렬한다 (-c copy 무손실)."""
        src = Path(path)
        video_only = src.with_name("." + src.stem + "_vpart.mp4")
        merged = src.with_name("." + src.stem + "_sync.mp4")
        try:
            rc1 = self.runner(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-itsscale",
                    f"{factor:.6f}",
                    "-i",
                    path,
                    "-map",
                    "0:v",
                    "-c",
                    "copy",
                    str(video_only),
                    "-y",
                ]
            )
            if rc1 != 0:
                return None
            rc2 = self.runner(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-i",
                    str(video_only),
                    "-i",
                    path,
                    "-map",
                    "0:v",
                    "-map",
                    "1:a",
                    "-c",
                    "copy",
                    str(merged),
                    "-y",
                ]
            )
            if rc2 != 0:
                merged.unlink(missing_ok=True)  # 부분 산출물 방치 금지 (리뷰 #3)
                return None
            return str(merged)
        finally:
            video_only.unlink(missing_ok=True)

    def normalize_fragmented(self, path: str) -> str | None:
        """duration 미상(fragmented 강제종료) 파일의 무손실 리먹스."""
        src = Path(path)
        out = src.with_name("." + src.stem + "_normalized.mp4")
        rc = self.runner(["ffmpeg", "-v", "error", "-i", path, "-c", "copy", str(out), "-y"])
        if rc != 0:
            out.unlink(missing_ok=True)
            return None
        return str(out)

    # ── 마무리 ──────────────────────────────────────────────────────────

    def finalize(self, original: str, recovered_tmp: str, state: dict | None = None) -> str:
        """복구본 검증·이동 + 원본을 _손상원본/으로 이동 (사용자 선택 B).

        스캔-처리 TOCTOU 방어 (리뷰 #6): 후보열 처리에 수 시간이 걸릴 수
        있으므로 파괴 이동 직전에 원본을 재검증한다 — 활성 등록/최근
        수정/크기 변동 중 하나라도 위반하면 중단하고 다음 사이클로 넘긴다.
        """
        # 직전 재검증 — 위반 시 원본은 그대로, 복구본 산출물만 폐기
        active = load_active_paths(self.active_pids_path)
        if original in active:
            self._discard_tmp(recovered_tmp)
            raise RecoveryDeferredError("원본이 진행 중 녹화로 등록됨 — 이동 중단")
        try:
            stat = Path(original).stat()
        except OSError:
            self._discard_tmp(recovered_tmp)
            raise
        if time.time() - stat.st_mtime < self.stale_minutes * 60:
            self._discard_tmp(recovered_tmp)
            raise RecoveryDeferredError("원본이 최근에 수정됨 — 이동 중단")
        if state is not None and state.get(original, stat.st_size) != stat.st_size:
            self._discard_tmp(recovered_tmp)
            raise RecoveryDeferredError("원본 크기가 스캔 이후 변동됨 — 이동 중단")

        probe = self.ffprobe(recovered_tmp)
        if probe is None or not probe.get("ok") or not (probe.get("duration") or 0) > 0:
            logger.error(f"복구본 검증 실패 — 폐기: {recovered_tmp}")
            self._discard_tmp(recovered_tmp)
            raise ValueError("recovered file failed verification")

        orig = Path(original)
        recovered = orig.with_name(orig.stem + "_recovered.mp4")
        with integrity.claim(self.output_dir, orig) as held:
            if not held or not integrity.recoverable(self.output_dir, orig):
                raise RecoveryDeferredError("원본 보호 중")
            audio = bool((self._probe(original) or {}).get("a"))
            os.link(recovered_tmp, recovered)
            if not integrity.finish_generated(self.output_dir, [], recovered, require_audio=audio):
                raise ValueError("복구본 검사 실패")
            Path(recovered_tmp).unlink()
        logger.info(f"복구 확정: {recovered.name} (원본 보존)")
        return str(recovered)

    @staticmethod
    def _discard_tmp(recovered_tmp: str) -> None:
        Path(recovered_tmp).unlink(missing_ok=True)

    # ── 사이클 오케스트레이션 ─────────────────────────────────────────────

    def scan_once(self, state: dict) -> dict:
        """1회 검사·복구 사이클 — 결과 리포트를 반환한다."""
        report: dict = {"scanned": 0, "recovered": [], "skipped": []}
        self._probe_cache.clear()
        candidates = self.scan_candidates(state)
        report["scanned"] = len(candidates)
        report["exhausted"] = list(self._last_exhausted)
        succeeded: list[str] = []
        attempted: dict[str, str] = {}
        for path in candidates:
            try:
                if not integrity.recoverable(self.output_dir, path):
                    continue
                verdict = classify_probe_result(self._probe(path))
                if verdict == "healthy":
                    continue
                logger.info(f"손상 감지({verdict}): {path}")
                if verdict == "needs_normalize":
                    tmp = self.normalize_fragmented(path)
                    if tmp:
                        report["recovered"].append(self.finalize(path, tmp, state=state))
                        # finalize 성공 후에만 카운터 제거 — 실패 시 누적 보존(검수 Minor)
                        succeeded.append(path)
                    else:
                        attempted[path] = "normalize-failed"
                        report["skipped"].append({"path": path, "reason": "normalize-failed"})
                    continue
                # broken — untrunc 경로
                reference = self.pick_reference(path)
                if reference is None:
                    # 시도 자체가 없던 보류 — 시도 상태에 기록하지 않는다
                    report["skipped"].append({"path": path, "reason": "no-reference"})
                    logger.warning(f"정상 참조 파일 없음 — 복구 보류: {path}")
                    continue
                fixed = self.run_untrunc(reference, path)
                if fixed is None:
                    attempted[path] = "untrunc-failed"
                    report["skipped"].append({"path": path, "reason": "untrunc-failed"})
                    continue
                probe = self._probe(fixed)
                factor = self.av_sync_factor((probe or {}).get("v"), (probe or {}).get("a"))
                if factor is not None:
                    logger.info(f"A/V 싱크 정렬 필요(factor={factor:.6f}): {fixed}")
                    retimed = self.retime_video(fixed, factor)
                    if retimed:
                        fixed = retimed
                # finalize 성공 후에만 카운터 제거 — 실패 시 누적 보존(검수 Minor)
                report["recovered"].append(self.finalize(path, fixed, state=state))
                succeeded.append(path)
            except RecoveryDeferredError as exc:
                report["skipped"].append({"path": path, "reason": str(exc), "deferred": True})
                logger.info(f"복구 보류({path}): {exc}")
            except Exception as exc:  # 개별 파일 실패가 사이클을 죽이지 않게
                attempted[path] = f"error: {exc}"
                logger.error(f"복구 중 예외({path}): {exc}")
                report["skipped"].append({"path": path, "reason": f"error: {exc}"})
            finally:
                # 중간 산출물 잔존 방지 — 성공/실패 모든 경로에서 정리 (리뷰 #3)
                self._cleanup_workfiles(path)
        # 시도 상태 영속 (P2 리뷰 Important ①) — 성공 항목 제거, 실패 항목 누적.
        # 파일로 영속되므로 워커 재시작 후에도 재시도 횟수가 보존된다.
        changed = False
        for path in succeeded:
            if self._attempts.pop(path, None) is not None:
                changed = True
        for path, reason in attempted.items():
            entry = self._attempts.get(path) or {"retries": 0}
            entry["retries"] = int(entry.get("retries", 0)) + 1
            entry["last_error"] = reason[:200]
            entry["last_attempt"] = time.time()
            self._attempts[path] = entry
            if entry["retries"] == self.MAX_RECOVERY_RETRIES:
                logger.error(f"자동 복구 중단 — 수동 확인 필요: {path}")
            changed = True
        if changed:
            self._save_attempts()
        try:
            self._notify_report(report)
        except Exception as exc:  # 통지 실패가 사이클을 죽이지 않게
            logger.warning(f"[복구알림] 리포트 통지 실패(무시): {exc}")
        return report

    def _notify_report(self, report: dict) -> None:
        """사이클 리포트를 notifier(기본: 텔레그램)로 통지한다.

        P2 리뷰 Important ① — 복구 결과가 로그에만 존재해 사용자가
        인지하지 못하던 갭을 닫는다. 복구 완료 또는 보류/실패가 있을 때만
        보낸다 — healthy뿐인 조용한 사이클은 노이즈가 되므로 침묵한다.
        메시지 항목은 basename으로 요약하며 HTML 이스케이프를 적용한다.
        """
        recovered: list[str] = report.get("recovered", [])
        skipped: list[dict] = report.get("skipped", [])
        if not recovered and not skipped:
            return
        lines = ["🔧 복구 워커 리포트"]
        if recovered:
            shown = [html.escape(Path(p).name) for p in recovered[:_NOTIFY_MAX_ITEMS]]
            more = len(recovered) - len(shown)
            lines.append(f"- ✅ 복구 완료 {len(recovered)}건: {', '.join(shown)}")
            if more > 0:
                lines.append(f"  (외 {more}건)")
        lines.extend(self._skip_notices(skipped))
        self.notifier("\n".join(lines))

    def _skip_notices(self, skipped: list[dict]) -> list[str]:
        """이번 사이클에서 한도에 도달한 파일만 최종 중단으로 알린다."""
        groups: dict[str, list[str]] = {}
        for item in skipped:
            path, reason = item["path"], item["reason"]
            retries = int(self._attempts.get(path, {}).get("retries", 0))
            detail = f"{html.escape(Path(path).name)} ({html.escape(reason)})"
            if item.get("deferred") or reason == "no-reference":
                label = "복구 보류 — 다음 주기에 확인"
            elif retries >= self.MAX_RECOVERY_RETRIES:
                label = "자동 복구 중단 — 수동 확인 필요"
            else:
                label = "복구 실패 — 다음 주기에 자동 재시도"
                detail += f" {retries}/{self.MAX_RECOVERY_RETRIES}회"
            groups.setdefault(label, []).append(detail)
        return [
            f"- ⚠️ {label} {len(items)}건: {'; '.join(items[:_NOTIFY_MAX_ITEMS])}"
            for label, items in groups.items()
        ]


def _acquire_lock(output_dir: Path):
    """실행 인스턴스 상호 배제 (리뷰 #2) — 데몬/--once 동시 실행 방지.

    Linux 전용 fcntl — 비 Linux(테스트 호스트)에서는 None을 반환해
    잠금 없이 진행한다(워커 컨테이너는 Linux). 획득 실패 시 None.
    """
    try:
        import fcntl
    except ImportError:
        return None, True
    lock_path = output_dir / LOCK_FILENAME
    try:
        # 의도적 비-컨텍스트 열기: 잠금 파일은 프로세스 종료까지 열어두어야
        # flock이 유지된다 (닫으면 잠금 해제).
        lock_file = open(lock_path, "w")  # noqa: SIM115
    except OSError:
        return None, True  # 잠금 파일을 못 열면 배타 없이 진행 (기능 > 잠금)
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_file.close()
        return None, False  # 이미 실행 중
    return lock_file, True  # 프로세스 종료까지 유지


def _check_active_pids_mount(active_pids_path: str) -> int:
    """Critical 방어(리뷰 #1): active_pids.json 경로가 디렉터리면 즉시 정지.

    Docker 바인드 마운트는 소스가 없으면 디렉터리를 자동 생성한다 — 이
    상태는 (a) 앱의 PID 영속성 기능을 영구 무력화하고 (b) 워커의 유일한
    확실 안전 가드를 조용히 비운다. compose의 recovery_init이 파일을
    사전 생성하지만, 방어막으로 워커 스스로도 검증한다.
    """
    if os.path.isdir(active_pids_path):
        logger.critical(
            f"활성 PID 경로가 디렉터리입니다: {active_pids_path} — "
            "Docker 마운트 자동 생성 오류. recovery_init이 실행됐는지 확인하세요. 종료."
        )
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="녹화 파일 자동 복구 워커")
    parser.add_argument("--once", action="store_true", help="1회 사이클만 실행 (테스트/수동 점검)")
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.getenv("RECOVERY_SCAN_INTERVAL", "1800")),
        help="스캔 간격(초)",
    )
    parser.add_argument(
        "--stale-minutes",
        type=float,
        default=float(os.getenv("RECOVERY_STALE_MINUTES", "15")),
        help="이 시간(분) 이내에 수정된 파일은 녹화 중 가능성 — 제외",
    )
    args = parser.parse_args()

    output_dir = Path(os.getenv("RECOVERY_OUTPUT_DIR", "/app/output"))
    active_pids_path = os.getenv("RECOVERY_ACTIVE_PIDS", "/app/data/active_pids.json")

    rc = _check_active_pids_mount(active_pids_path)
    if rc:
        return rc

    lock_file, lock_available = _acquire_lock(output_dir)
    if not lock_available:
        logger.critical("다른 복구 워커 인스턴스가 실행 중 — 종료 (flock 충돌).")
        return 0 if args.once else 1

    worker = RecoveryWorker(
        output_dir=str(output_dir),
        active_pids_path=active_pids_path,
        stale_minutes=args.stale_minutes,
        interval=args.interval,
    )
    logger.info(
        f"복구 워커 시작 — output={worker.output_dir}, 간격={args.interval}초, "
        f"stale={args.stale_minutes}분"
    )
    state: dict = {}
    while True:
        started = time.time()
        try:
            report = worker.scan_once(state)
            logger.info(
                f"사이클 완료 — 검사 {report['scanned']}건, 복구 {len(report['recovered'])}건, "
                f"보류 {len(report['skipped'])}건, 한도 소진 {len(report['exhausted'])}건 "
                f"({time.time() - started:.1f}초)"
            )
        except Exception as exc:
            logger.error(f"사이클 오류: {exc}")
            report = {"skipped": []}
        if args.once:
            # 보류 발생은 운영 점검 스크립트가 감지할 수 있게 비정상 종료 코드 (리뷰 #12)
            return 2 if report.get("skipped") else 0
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
