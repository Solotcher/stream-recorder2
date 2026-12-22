"""SOOP 브라우저 워커 Redis 디스패치 (Task 6 통합 계층).

앱 → 워커 녹화 요청 발행과 워커 → 앱 완료 결과 회수를 담당한다:

    dispatch_soop_recording    요청 큐(REQUEST_QUEUE)에 JSON 메시지 발행
    get_soop_recording_status  녹화별 결과 키 또는 구형 결과 큐에서 1건 회수·일치 검사
    await_soop_completion      완료 결과 도착까지 폴링 (최대 대기 초과 시 None)
    declare/get_status/try_cancel/await_soop_acceptance
                               요청 상태(pending) 선점·조회·원자 취소·수락 확인 (티켓 B2)

계약 (Controller Ruling T6-1):
    - 큐 이름은 T5 워커(scripts/soop_browser_worker.py) 상수를 임포트해 재사용한다.
    - 발행 메시지: {platform: "soop", id, output_dir, duration_seconds}. split_size_mb는
      발행하지 않는다 — 워커 compose env(SOOP_SPLIT_SIZE_MB)이 분할 크기의 진실이다.
      recording_id는 선택 필드로, 주어지면 결과 소유 판별 근거가 된다(티켓 B1).
    - 결과 스키마: {status: "completed", bj_id, parts} / {status: "error", bj_id, reason}.
      워커가 recording_id를 알 때(티켓 B1 이후) 결과에 동일 값이 실린다.

Redis 연결 수명은 호출마다 짧게 얻는다(기존 config_validator의 from_url → 즉시 close
패턴과 동일). redis.asyncio는 함수 내부 지연 임포트로 호스트 단위 테스트가
redis 서버와 무관하게 동작하도록 한다.
"""

import asyncio
import contextlib
import json
import time

from app.core.config import settings
from app.core.logger import logger

# T5 워커와 공유하는 큐 이름·상태 전이 상수 — 문자열 중복 금지 (Ruling T6-1)
from app.utils.cookie_manager import get_platform_cookies
from scripts.soop_browser_worker import (
    REQUEST_QUEUE,
    RESULT_QUEUE,
    SOOP_STATE_KEY_PREFIX,
    STATE_TRANSITION_LUA,
    build_playwright_cookies,
    recording_result_key,
)

# 티켓 B2 — 워커 수락 제한(초). 스테이징 시작값 10초이며 테스트는 짧은 값을
# 주입한다. 제한 경과 시 앱은 pending → cancelled 원자 전이로 폴백을 확정한다.
SOOP_ACCEPT_LIMIT_SECONDS = 10
# 요청 상태 키 수명(초) — 최장 위임 대기(24시간 상한 + 300초 버퍼)보다 길게.
# 큐 대기로 오래 묵힌 요청도 워커 인수 판정에 상태를 제공하기 위함이다.
SOOP_STATE_TTL_SECONDS = 25 * 3600


def _soop_state_key(recording_id: str) -> str:
    """녹화 ID별 요청 상태 키 — 워커의 SOOP_STATE_KEY_PREFIX와 같은 계약이다."""
    return f"{SOOP_STATE_KEY_PREFIX}{recording_id}"


def _decode_eval_result(result: object) -> str:
    """Lua eval 반환값 정규화 — 실 Redis 클라이언트는 bytes로 돌려준다."""
    if isinstance(result, bytes):
        return result.decode("utf-8")
    return result if isinstance(result, str) else str(result)


async def dispatch_soop_recording(
    bj_id: str,
    output_dir: str,
    duration_seconds: float,
    recording_id: str | None = None,
) -> bool:
    """브라우저 워커에 녹화 요청을 발행한다. 성공 True / 실패 False (폴백 기회 제공).

    recording_id가 주어지면 메시지에 실어 결과 소유 판별 근거로 삼는다
    (티켓 B1 — 같은 채널의 이전 결과가 새 녹화를 닫는 사고 차단).

    Redis가 죽었거나 발행에 실패하면 예외를 삼키고 False를 반환한다 —
    호출부(scheduler)는 기존 streamlink 경로로 폴백한다.
    """
    message = {
        "platform": "soop",
        "id": bj_id,
        "output_dir": output_dir,
        "duration_seconds": duration_seconds,
    }
    if recording_id:
        message["recording_id"] = recording_id
        message["keyed_result"] = True
    # 19+ 성인 인증 방송용 쿠키 — 앱이 cookies.json을 읽어 Playwright 형식으로
    # 전달한다(워커 컨테이너는 data 미마운트). 빈 저장소면 필드를 생략한다.
    cookies = build_playwright_cookies(get_platform_cookies("soop"))
    if cookies:
        message["cookies"] = cookies
    try:
        return bool(await _publish(REQUEST_QUEUE, message))
    except Exception as exc:
        logger.warning(f"[{bj_id}] SOOP 워커 디스패치 실패 — 기존 경로 폴백: {exc}")
        return False


async def declare_soop_request_pending(bj_id: str, recording_id: str) -> bool:
    """녹화 ID별 요청 상태를 pending으로 선점한다(티켓 B2).

    발행보다 먼저 호출해야 한다 — 상태 없는 요청은 워커가 폐기하므로, 선점
    실패 시 발행 자체를 하지 않는 것이 안전하다(호출부가 폴백한다). 큐 등록
    성공은 수락이 아니며, 수락 확인은 await_soop_acceptance가 담당한다.
    Redis 오류 시 False — 이 경우에도 취소를 단정하지 않는다(발행이 없으므로
    폴백해도 중복 위험은 없다).
    """
    import redis.asyncio as aioredis  # 지연 임포트 (호스트 테스트 격리)

    state = {"recording_id": recording_id, "bj_id": bj_id, "status": "pending"}
    try:
        client = aioredis.from_url(settings.REDIS_URL, socket_connect_timeout=3)
    except Exception as exc:
        logger.warning(f"[{bj_id}] Redis 클라이언트 생성 실패(요청 상태 선점): {exc}")
        return False
    try:
        await client.set(
            _soop_state_key(recording_id),
            json.dumps(state, ensure_ascii=False),
            ex=SOOP_STATE_TTL_SECONDS,
        )
        return True
    except Exception as exc:
        logger.warning(f"[{bj_id}] 요청 상태(pending) 선점 실패: {exc}")
        return False
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


async def get_soop_request_status(bj_id: str, recording_id: str) -> str | None:
    """요청 상태를 조회한다 — pending/accepted/cancelled, 판정 불가면 None.

    키 부재·불량 페이로드·Redis 오류를 모두 None으로 통합한다. None은
    '상태 없음'이지 '취소됨'이 아니다 — 호출부는 None만으로 취소를
    단정해서는 안 된다(티켓 B2).
    """
    import redis.asyncio as aioredis  # 지연 임포트 (호스트 테스트 격리)

    try:
        client = aioredis.from_url(settings.REDIS_URL, socket_connect_timeout=3)
    except Exception as exc:
        logger.warning(f"[{bj_id}] Redis 클라이언트 생성 실패(상태 조회): {exc}")
        return None
    try:
        raw = await client.get(_soop_state_key(recording_id))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        state = json.loads(raw)
        status = state.get("status") if isinstance(state, dict) else None
        return status if status in ("pending", "accepted", "cancelled") else None
    except Exception as exc:
        logger.warning(f"[{bj_id}] 요청 상태 조회 실패: {exc}")
        return None
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


async def try_cancel_soop_request(bj_id: str, recording_id: str) -> str:
    """pending → cancelled 원자 시도(티켓 B2) — 전이 결과 문자열을 반환한다.

    'cancelled'는 확정 취소(폴백 가능), 'accepted'는 워커가 먼저 인수해 취소가
    패한 것(위임 유지), 'missing'·'corrupt'·'mismatch'는 판정 불가, 'error'는
    Redis 오류다. 확정 취소 외에는 취소를 단정하지 않는다 — 호출부가
    상태를 재확인해야 한다.
    """
    import redis.asyncio as aioredis  # 지연 임포트 (호스트 테스트 격리)

    try:
        client = aioredis.from_url(settings.REDIS_URL, socket_connect_timeout=3)
    except Exception as exc:
        logger.error(f"[{bj_id}] Redis 클라이언트 생성 실패(취소 시도): {exc}")
        return "error"
    try:
        result = await client.eval(
            STATE_TRANSITION_LUA,
            1,
            _soop_state_key(recording_id),
            recording_id,
            "cancelled",
        )
        return _decode_eval_result(result)
    except Exception as exc:
        logger.error(f"[{bj_id}] 요청 취소 원자 시도 오류 — 상태 재확인 필요: {exc}")
        return "error"
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


async def await_soop_acceptance(
    bj_id: str,
    recording_id: str,
    accept_limit_seconds: float = SOOP_ACCEPT_LIMIT_SECONDS,
    poll_seconds: float = 0.5,
) -> str:
    """워커의 녹화 수락을 확인한다 — 'accepted' | 'cancelled' | 'uncertain'.

    제한 내 accepted면 위임 유지. 제한 경과 시 pending → cancelled를 Redis에서
    원자적으로 시도하고 성공하면 'cancelled'(확정 취소 → 호출부가 기존 경로로
    폴백). 취소 시도가 불확실하면(missing/corrupt/mismatch/error) 오류를
    기록하고 상태를 1회 재확인한다 — 재확인에서 accepted면 위임, cancelled면
    폴백. 그래도 불명확하면 'uncertain'을 반환하고 호출부는 두 번째 녹화를
    시작해서는 안 된다(티켓 B2 계약).
    """
    deadline = time.monotonic() + accept_limit_seconds
    while True:
        status = await get_soop_request_status(bj_id, recording_id)
        if status in ("accepted", "cancelled"):
            return status
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(poll_seconds)
    outcome = await try_cancel_soop_request(bj_id, recording_id)
    if outcome in ("cancelled", "accepted"):
        return outcome
    # 취소 단정 금지 — 상태 재확인 1회
    logger.warning(f"[{bj_id}] SOOP 워커 수락 확인 불가({outcome}) — 요청 상태 재확인")
    status = await get_soop_request_status(bj_id, recording_id)
    if status in ("accepted", "cancelled"):
        return status
    return "uncertain"


async def dispatch_soop_stop(bj_id: str, recording_id: str | None = None) -> bool:
    """브라우저 워커에 정지 제어 메시지를 발행한다 (P2 — 앱→워커 정지 프로토콜).

    recording_id가 주어지면 정지 대상 녹화를 특정한다(티켓 B1 — 이전
    녹화의 늦은 정지가 새 녹화를 끄는 사고 차단).

    메시지: {platform: "soop", action: "stop", id} — 워커의 BLPOP 루프가
    stop 지시로 파싱해 녹화 세션에 마감을 요청한다. 발행은 비동기 요청일
    뿐 완료를 보증하지 않는다 — 워커가 응답하지 못해도 세션은 기존
    타임아웃(duration+300초)이 회수한다.
    """
    message = {"platform": "soop", "action": "stop", "id": bj_id}
    if recording_id:
        message["recording_id"] = recording_id
    try:
        return bool(await _publish(REQUEST_QUEUE, message))
    except Exception as exc:
        logger.warning(f"[{bj_id}] SOOP 워커 정지 요청 발행 실패: {exc}")
        return False


async def _publish(queue: str, payload: dict) -> bool:
    """지정 큐에 JSON 메시지를 발행한다. 성공 True, Redis 장애 시 False."""
    import redis.asyncio as aioredis  # 지연 임포트 (호스트 테스트 격리)

    try:
        client = aioredis.from_url(settings.REDIS_URL, socket_connect_timeout=3)
    except Exception as exc:
        logger.warning(f"[SOOP디스패치] Redis 클라이언트 생성 실패({queue}): {exc}")
        return False
    try:
        await client.rpush(queue, json.dumps(payload, ensure_ascii=False))
        return True
    except Exception as exc:
        logger.warning(f"[SOOP디스패치] Redis 발행 실패({queue}): {exc}")
        return False
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


async def get_soop_recording_status(bj_id: str, recording_id: str | None = None) -> dict | None:
    """결과 큐에서 이 채널의 완료 결과 1건을 회수한다.

    recording_id가 주어지면 bj_id·recording_id가 둘 다 일치하는 결과만
    소비한다(티켓 B1 — 같은 채널의 이전 녹화 결과가 새 녹화를 닫는 사고
    차단). 불일치 결과는 bj_id 매칭과 동일하게 큐 끝으로 되돌려 소실하지
    않는다. recording_id가 없으면 기존 bj_id-only 계약을 유지한다(구형
    워커 결과와의 호환).

    녹화별 결과를 먼저 가져온다. 구형 큐는 원자적으로 회전시켜
    소유권 확인 전에 다른 녹화의 결과가 큐 밖에 놓이지 않게 한다.
    """
    import redis.asyncio as aioredis  # 지연 임포트 (호스트 테스트 격리)

    try:
        client = aioredis.from_url(settings.REDIS_URL, socket_connect_timeout=3)
    except Exception as exc:
        logger.warning(f"[SOOP디스패치] Redis 클라이언트 생성 실패(결과 조회): {exc}")
        return None
    try:
        raw = (
            await client.getdel(recording_result_key(bj_id, recording_id)) if recording_id else None
        )
        legacy = raw is None
        if legacy:
            raw = await client.lmove(RESULT_QUEUE, RESULT_QUEUE, "LEFT", "RIGHT")
        if raw is None:
            return None
        result = _parse_result(raw)
        if result is None:
            if legacy:
                await client.lrem(RESULT_QUEUE, 1, raw)
            return None
        if result.get("bj_id") != bj_id:
            return None
        if recording_id is not None and result.get("recording_id") != recording_id:
            return None
        if legacy and not await client.lrem(RESULT_QUEUE, 1, raw):
            # 다른 회수자가 먼저 처리했다.
            return None
        return result
    except Exception as exc:
        logger.warning(f"[SOOP디스패치] 결과 회수 실패({bj_id}): {exc}")
        return None
    finally:
        with contextlib.suppress(Exception):
            await client.aclose()


def _parse_result(raw: bytes | str) -> dict | None:
    """워커 결과 메시지 파싱 — 불량 페이로드는 None (회수자가 조용히 무시)."""
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        message = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return message if isinstance(message, dict) else None


async def await_soop_completion(
    bj_id: str,
    recording_id: str | None = None,
    poll_seconds: float = 15,
    max_wait_seconds: float | None = None,
) -> dict | None:
    """완료 결과를 폴링하며 기다린다 — 최대 대기 도달 시 None (타임아웃).

    recording_id가 주어지면 get_soop_recording_status의 소유 판별에 전달한다
    (티켓 B1 — 이전 녹화 결과가 새 녹화를 닫는 사고 차단).

    워커 크래시/무응답에도 앱 세션이 영구 유지되지 않도록 max_wait_seconds를
    반드시 한정해야 한다 (위임 러너는 duration + 300초 버퍼로 지정한다).
    """
    deadline = None if max_wait_seconds is None else time.monotonic() + max_wait_seconds
    while True:
        result = await get_soop_recording_status(bj_id, recording_id)
        if result is not None:
            return result
        if deadline is not None and time.monotonic() >= deadline:
            return None
        await asyncio.sleep(poll_seconds)
