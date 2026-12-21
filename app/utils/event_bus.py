"""
WebSocket 연결 관리 및 이벤트 브로드캐스트 모듈

녹화 시작/종료, 채널 추가/삭제 등의 서버 이벤트를
연결된 모든 웹 클라이언트에 실시간으로 전파한다.
"""

import asyncio
import contextlib
import json
import time

from fastapi import WebSocket

from app.core.logger import logger


class ConnectionManager:
    """WebSocket 연결 풀을 관리하는 싱글턴 매니저"""

    def __init__(self) -> None:
        self._connections: list[WebSocket] = []
        self._last_activity: dict[int, float] = {}  # id(ws) -> timestamp
        self._heartbeat_task: asyncio.Task | None = None

    async def connect(self, websocket: WebSocket) -> None:
        """새 WebSocket 연결 수립"""
        await websocket.accept()
        self.register(websocket)

    def register(self, websocket: WebSocket) -> None:
        """인증이 끝난 연결만 방송 대상에 포함한다."""
        self._connections.append(websocket)
        self._last_activity[id(websocket)] = time.time()
        logger.debug(f"WebSocket 클라이언트 연결됨 (총 {len(self._connections)}개)")

    def disconnect(self, websocket: WebSocket) -> None:
        """WebSocket 연결 해제"""
        self._last_activity.pop(id(websocket), None)
        if websocket in self._connections:
            self._connections.remove(websocket)
        logger.debug(f"WebSocket 클라이언트 해제됨 (총 {len(self._connections)}개)")

    def mark_activity(self, websocket: WebSocket) -> None:
        """클라이언트 활동 시각을 갱신한다."""
        self._last_activity[id(websocket)] = time.time()

    async def start_heartbeat(self, interval: int = 30) -> None:
        """주기적으로 ping 메시지를 전송하는 heartbeat task를 시작한다."""
        if self._heartbeat_task is not None:
            return

        async def _heartbeat_loop() -> None:
            while True:
                await asyncio.sleep(interval)
                await self._broadcast_raw(json.dumps({"event": "ping"}))

        self._heartbeat_task = asyncio.create_task(_heartbeat_loop())
        logger.debug(f"WebSocket heartbeat 시작 (interval={interval}s)")

    async def stop_heartbeat(self) -> None:
        """heartbeat task를 중지한다."""
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            self._heartbeat_task = None
            logger.debug("WebSocket heartbeat 중지됨")

    async def disconnect_stale(self, timeout: int = 60) -> None:
        """
        마지막 활동으로부터 timeout 초 이상 지난 연결을 정리한다.
        """
        now = time.time()
        stale = []
        for ws in list(self._connections):
            last = self._last_activity.get(id(ws), 0)
            if now - last > timeout:
                stale.append(ws)

        for ws in stale:
            with contextlib.suppress(Exception):
                await ws.close(code=1000)
            self.disconnect(ws)

        if stale:
            logger.info(f"WebSocket stale 연결 {len(stale)}개 정리됨")

    async def _broadcast_raw(self, message: str) -> None:
        """내부용: 직렬화 없이 raw 메시지를 모든 연결에 전송한다."""
        stale_connections = []
        for ws in list(self._connections):
            try:
                await ws.send_text(message)
            except Exception:
                stale_connections.append(ws)
        for ws in stale_connections:
            self.disconnect(ws)

    async def broadcast(self, event_type: str, data: dict = None) -> None:
        """
        모든 연결된 클라이언트에 이벤트를 브로드캐스트한다.

        Args:
            event_type: 이벤트 식별자 (예: recording_started, channel_added)
            data: 이벤트와 함께 전달할 추가 데이터 (선택)
        """
        if not self._connections:
            return

        message = json.dumps({"event": event_type, "data": data or {}})

        stale_connections = []
        # snapshot copy: broadcast()와 disconnect() 간 race condition 방지
        for ws in list(self._connections):
            try:
                await ws.send_text(message)
            except Exception:
                stale_connections.append(ws)

        # 끊어진 연결 정리
        for ws in stale_connections:
            self.disconnect(ws)


# 전역 싱글턴 인스턴스
ws_manager = ConnectionManager()


async def broadcast_event(event_type: str, data: dict = None) -> None:
    """모듈 외부에서 간편하게 호출할 수 있는 브로드캐스트 헬퍼 함수"""
    await ws_manager.broadcast(event_type, data)
