import asyncio
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import monotonic

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.endpoints import router as api_router
from app.core.config import settings
from app.core.logger import get_trace_id, logger, reset_trace_id, set_trace_id
from app.services.monitor_service import init_monitor_scheduler, set_startup_time
from app.services.scheduler import init_scheduler, shutdown_scheduler
from app.services.worker_monitor import CeleryWorkerMonitor
from app.utils.event_bus import ws_manager


@asynccontextmanager
async def lifespan(app: FastAPI):
    await _lifespan_startup(app)
    yield
    await _lifespan_shutdown(app)


async def _lifespan_startup(app: FastAPI):
    logger.info(f"{settings.APP_NAME} {settings.VERSION} 가 시작되었습니다.")
    set_startup_time()
    app.state.startup_time = datetime.now(UTC).replace(tzinfo=None)

    from app.utils.runtime_guard import RuntimeAlreadyRunningError, RuntimeGuard

    guard = RuntimeGuard(mode="app")
    try:
        guard.acquire()
    except RuntimeAlreadyRunningError as exc:
        logger.error(f"중복 실행 차단: {exc}")
        raise SystemExit(1) from exc
    app.state.runtime_guard = guard

    from app.db.session import init_db

    init_db()

    # asyncio.run을 내부에서 쓰는 validator는 실행 중 루프에서 to_thread로 호출해야 한다.
    from app.core.config_validator import validate_runtime_environment

    validation = await asyncio.to_thread(validate_runtime_environment, mode="app")
    if not validation["ok"]:
        raise SystemExit(1)

    from app.utils.dependency_manager import check_all_dependencies

    check_all_dependencies()
    from app.utils.dependency_manager import schedule_background_updates_async

    await schedule_background_updates_async()

    from app.services import recording_history
    from app.services.post_processing import resume_preserved
    from app.services.recorder import RecorderManager
    from app.services.recording_dashboard import maintain_history, restore_recovery
    from app.utils.async_tasks import spawn_background_task
    from scripts import preserved
    from scripts.recovery_job import resume_pending

    try:
        RecorderManager.restore_active_processes()
        active = {
            m.recording_id for m in RecorderManager.get_all_instances().values() if m.is_recording
        }
        await asyncio.to_thread(recording_history.initialize)
        await asyncio.to_thread(restore_recovery, settings.OUTPUT_DIR, active)
        app.state.history_task = asyncio.create_task(maintain_history())
        await asyncio.to_thread(preserved.restore, settings.OUTPUT_DIR, active)
        if not settings.REMUXER_ENABLED:
            spawn_background_task(resume_preserved(), name="resume-preserved")
            spawn_background_task(
                asyncio.to_thread(resume_pending, settings.OUTPUT_DIR), name="resume-recovery"
            )
    except Exception as e:
        logger.error(f"프로세스 복구 실패: {e}")

    from app.services.session_manager import SessionManager

    try:
        SessionManager.restore_all_sessions()
        active_sessions = SessionManager.get_all_active_sessions()
        for ch_id, session in list(active_sessions.items()):
            recorder = RecorderManager.get_instance(ch_id)
            if not recorder.is_recording:
                logger.warning(
                    f"[{session.channel_name}] 프로세스 없는 좀비 세션 발견. 강제 파기합니다."
                )
                SessionManager.end_session(ch_id)
    except Exception as e:
        logger.error(f"세션 복구 실패: {e}")

    init_scheduler()
    from app.services.scheduler import scheduler as aps_scheduler

    CeleryWorkerMonitor.start_watchdog(aps_scheduler)
    init_monitor_scheduler(aps_scheduler)
    await ws_manager.start_heartbeat(interval=30)


async def _lifespan_shutdown(app: FastAPI):
    if task := getattr(app.state, "history_task", None):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    logger.info(f"{settings.APP_NAME} 종료 중...")
    await ws_manager.stop_heartbeat()

    from app.services.scheduler import scheduler as aps_scheduler

    CeleryWorkerMonitor.stop_watchdog(aps_scheduler)
    shutdown_scheduler()

    from app.services.recorder import RecorderManager

    # 진행 중 녹화의 정상 마감 drain — stop_record가 SIGTERM 우선이므로
    # docker stop/재배포에서도 ffmpeg이 mp4 trailer를 기록하고 종료한다.
    # 병렬 drain: 여러 채널 동시 녹화 중에도 grace 시간이 순차 누적되지 않게.
    stopping = []
    for ch_id in RecorderManager.get_all_instances():
        recorder = RecorderManager.get_instance(ch_id)
        if recorder.is_recording:
            ch_name = recorder.session_channel_name or ch_id
            logger.info(f"[{ch_name}] 서버 종료: 녹화 프로세스 정상 마감(SIGTERM) 대기...")
            stopping.append(recorder.stop_record(ch_name))
    if stopping:
        await asyncio.gather(*stopping)

    from app.extractors.base_extractor import _global_session

    if _global_session and not _global_session.closed:
        await _global_session.close()
        logger.info("aiohttp 글로벌 세션이 안전하게 종료되었습니다.")

    from app.utils.async_tasks import drain_background_tasks

    await drain_background_tasks(timeout=10.0)

    guard = getattr(app.state, "runtime_guard", None)
    if guard:
        guard.release()

    for handler in logger.handlers:
        handler.flush()


# 데이터 엔드포인트가 아닌 공개 경로 (ADR-006 참조)
# 정적 셸과 브라우저 자동 요청(/favicon.ico)은 키 없이 공개 — 401 노이즈 방지(deferred #20)
_PUBLIC_PATHS = frozenset({"/", "/api/health", "/api/health/ready", "/favicon.ico"})


async def _api_key_auth(request: Request, call_next):
    """X-API-Key 기반 인증. /api(health 제외)·/metrics 전 보호, 정적 셸은 공개."""
    api_key = getattr(settings, "API_KEY", "")
    path = request.url.path
    if api_key and not path.startswith("/static") and path not in _PUBLIC_PATHS:
        req_key = request.headers.get("X-API-Key", "")
        if not secrets.compare_digest(req_key.encode(), api_key.encode()):
            return JSONResponse(
                status_code=401,
                content={
                    "code": "AUTH_REQUIRED",
                    "message": "Invalid or missing API Key",
                    "traceId": get_trace_id(),
                },
            )
    return await call_next(request)


async def _trace_id_middleware(request: Request, call_next):
    req_trace_id = request.headers.get("X-Trace-Id", f"API-{str(uuid.uuid4())}")
    token = set_trace_id(req_trace_id)
    try:
        response = await call_next(request)
        response.headers["X-Trace-Id"] = req_trace_id
        return response
    finally:
        reset_trace_id(token)


async def _global_exception_handler(request: Request, exc: Exception):
    err_msg = str(exc)
    logger.error(f"[Trace: {get_trace_id()}] 전역 예외 발생: {err_msg}")
    display_message = err_msg if settings.DEBUG else "내부 서버 오류가 발생했습니다."
    return JSONResponse(
        status_code=500,
        content={
            "code": "INTERNAL_SERVER_ERROR",
            "message": display_message,
            "traceId": get_trace_id(),
        },
    )


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.APP_NAME,
        version=settings.VERSION,
        description="통합 스트림 레코더 시스템 API (치지직, 숲, 유튜브, 트위치 지원)",
        lifespan=lifespan,
    )
    _setup_cors(app)
    _register_middlewares(app)
    _register_routes(app)
    return app


def _setup_cors(app: FastAPI):
    raw_origins = settings.ALLOWED_ORIGINS
    if raw_origins.strip() == "*":
        allowed_origins = ["*"]
    else:
        allowed_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


def _register_middlewares(app: FastAPI):
    """미들웨어 등록. 실행 순서는 등록의 역순: trace → rate-limit → auth → CORS."""
    from app.utils.rate_limiter import RateLimitMiddleware

    app.middleware("http")(_static_no_cache)
    app.middleware("http")(_api_key_auth)
    app.add_middleware(RateLimitMiddleware)
    app.middleware("http")(_trace_id_middleware)
    app.exception_handler(Exception)(_global_exception_handler)


async def _static_no_cache(request: Request, call_next):
    """정적 자산/대시보드는 매번 ETag 재검증하게 한다 (no-cache).

    StaticFiles는 Cache-Control을 보내지 않아 브라우저가 휴리스틱 캐시로
    구버전 JS를 재검증 없이 재사용한다 — 배포 후 '버튼 무반응' 사고(2026-09-26)의
    근본 원인. no-cache는 캐시 삭제가 아니라 재검증 강제로, 미변경 시 304로 효율적이다.
    """
    response = await call_next(request)
    content_type = response.headers.get("content-type", "")
    if request.url.path.startswith("/static") or "text/html" in content_type:
        response.headers["Cache-Control"] = "no-cache"
    return response


def _ws_origin_allowed(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    scheme = "https" if websocket.url.scheme == "wss" else "http"
    if origin == f"{scheme}://{websocket.url.netloc}":
        return True
    return bool(
        origin
        and origin not in {"*", "null"}
        and origin in {value.strip() for value in settings.ALLOWED_ORIGINS.split(",")}
    )


def _register_ws(app: FastAPI) -> None:
    # RuntimeGuard로 단일 서버가 동작한다. 발급·소비 사이에 await 없이 처리한다.
    tickets: dict[str, float] = {}

    @app.post("/api/ws-ticket", include_in_schema=False)
    async def issue_ticket():
        if not settings.API_KEY:
            return JSONResponse({"detail": "인증 설정 필요"}, status_code=401)
        now = monotonic()
        for key in [key for key, expiry in tickets.items() if expiry <= now]:
            del tickets[key]
        if len(tickets) >= 256:
            return JSONResponse({"detail": "잠시 후 다시 시도하세요"}, status_code=429)
        ticket = secrets.token_urlsafe(32)
        tickets[ticket] = now + 30
        return JSONResponse({"ticket": ticket}, headers={"Cache-Control": "no-store"})

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        if not _ws_origin_allowed(websocket) or websocket.query_params:
            await websocket.close(code=4403)
            return
        token = set_trace_id(f"WS-{str(uuid.uuid4())[:8]}")
        try:
            await websocket.accept()
            ticket = await asyncio.wait_for(websocket.receive_text(), timeout=5)
            if tickets.pop(ticket, 0) <= monotonic():
                await websocket.close(code=4401)
                return
            ws_manager.register(websocket)
            await websocket.send_json({"event": "ready"})
            while True:
                await websocket.receive_text()
                ws_manager.mark_activity(websocket)
        except TimeoutError:
            await websocket.close(code=4401)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.warning("WebSocket 연결 오류: %s", type(exc).__name__)
        finally:
            ws_manager.disconnect(websocket)
            reset_trace_id(token)


def _register_routes(app: FastAPI):
    app.include_router(api_router, prefix="/api", tags=["API"])
    _register_ws(app)

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics():
        from app.services.prom_exporter import get_metrics_response

        return await get_metrics_response()

    frontend_dir = os.path.join(settings.BASE_DIR, "frontend")
    if os.path.exists(frontend_dir):
        app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

        @app.get("/")
        async def root_html():
            return FileResponse(os.path.join(frontend_dir, "index.html"))
    else:
        logger.warning("Frontend directory not found. Static GUI serving disabled.")

        @app.get("/")
        async def root():
            return {"message": f"Welcome to {settings.APP_NAME} API. (Frontend missing)"}


app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
