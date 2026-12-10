"""SOOP 브라우저 워커 Redis 디스패치 (Task 6 통합 계층).

앱 → 워커 녹화 요청 발행과 워커 → 앱 완료 결과 회수를 담당한다:

    dispatch_soop_recording    요청 큐(REQUEST_QUEUE)에 JSON 메시지 발행
    get_soop_recording_status  결과 큐(RESULT_QUEUE)에서 1건 회수·일치 검사
    await_soop_completion      완료 결과 도착까지 폴링 (최대 대기 초과 시 None)

계약 (Controller Ruling T6-1):
    - 큐 이름은 T5 워커(scripts/soop_browser_worker.py) 상수를 임포트해 재사용한다.
    - 발행 메시지: {platform: "soop", id, output_dir, duration_seconds}. split_size_mb는
      발행하지 않는다 — 워커 compose env(SOOP_SPLIT_SIZE_MB)이 분할 크기의 진실이다.
    - 결과 스키마: {status: "completed", bj_id, parts} / {status: "error", bj_id, reason}.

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

# T5 워커와 공유하는 큐 이름 상수 — 문자열 중복 금지 (Ruling T6-1)
from app.utils.cookie_manager import get_platform_cookies
from scripts.soop_browser_worker import (
    REQUEST_QUEUE,
    RESULT_QUEUE,
    build_playwright_cookies,
)


async def dispatch_soop_recording(bj_id: str, output_dir: str, duration_seconds: float) -> bool:
    """브라우저 워커에 녹화 요청을 발행한다. 성공 True / 실패 False (폴백 기회 제공).

    Redis가 죽었거나 발행에 실패하면 예외를 삼키고 False를 반환한다 —
    호출부(scheduler)는 기존 streamlink 경로로 폴백한다.
    """
    message = {
        "platform": "soop",
        "id": bj_id,
        "output_dir": output_dir,
        "duration_seconds": duration_seconds,
    }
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


async def dispatch_soop_stop(bj_id: str) -> bool:
    """브라우저 워커에 정지 제어 메시지를 발행한다 (P2 — 앱→워커 정지 프로토콜).

    메시지: {platform: "soop", action: "stop", id} — 워커의 BLPOP 루프가
    stop 지시로 파싱해 녹화 세션에 마감을 요청한다. 발행은 비동기 요청일
    뿐 완료를 보증하지 않는다 — 워커가 응답하지 못해도 세션은 기존
    타임아웃(duration+300초)이 회수한다.
    """
    message = {"platform": "soop", "action": "stop", "id": bj_id}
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


async def get_soop_recording_status(bj_id: str) -> dict | None:
    """결과 큐에서 이 채널의 완료 결과 1건을 회수한다.

    큐 헤드를 즉시 꺼내(LPOP) bj_id가 일치하면 파싱해 반환하고, 다른 채널의
    결과면 큐 끝으로 되돌려(RPUSH) 메시지 소실 없이 다른 회수자가 가져가게 한다.
    결과가 없거나 Redis 장애면 None — 호출부(폴링 루프)가 다음 기회를 시도한다.
    """
    import redis.asyncio as aioredis  # 지연 임포트 (호스트 테스트 격리)

    try:
        client = aioredis.from_url(settings.REDIS_URL, socket_connect_timeout=3)
    except Exception as exc:
        logger.warning(f"[SOOP디스패치] Redis 클라이언트 생성 실패(결과 조회): {exc}")
        return None
    try:
        raw = await client.lpop(RESULT_QUEUE)
        if raw is None:
            return None
        result = _parse_result(raw)
        if result is None:
            # 불량 메시지는 되돌리지 않고 버린다 — 재꺼내기 무한 반복 방지
            return None
        if result.get("bj_id") != bj_id:
            # 다른 채널의 결과 — 원본 그대로 큐 끝으로 되돌린다
            await client.rpush(RESULT_QUEUE, raw)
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
    poll_seconds: float = 15,
    max_wait_seconds: float | None = None,
) -> dict | None:
    """완료 결과를 폴링하며 기다린다 — 최대 대기 도달 시 None (타임아웃).

    워커 크래시/무응답에도 앱 세션이 영구 유지되지 않도록 max_wait_seconds를
    반드시 한정해야 한다 (위임 러너는 duration + 300초 버퍼로 지정한다).
    """
    deadline = None if max_wait_seconds is None else time.monotonic() + max_wait_seconds
    while True:
        result = await get_soop_recording_status(bj_id)
        if result is not None:
            return result
        if deadline is not None and time.monotonic() >= deadline:
            return None
        await asyncio.sleep(poll_seconds)
