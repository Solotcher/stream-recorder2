"""
녹화 세션의 생명주기를 관리하는 전담 서비스.
RecorderManager의 session_* 속성들을 SessionManager로 이관하여 SRP를 준수합니다.

RecorderManager는 프로세스 관리(PID, is_recording)만 담당하고,
SessionManager는 세션 메타데이터(started_at, part, platform 등) 관리를 전담합니다.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass
class RecordingSession:
    """단일 녹화 세션의 상태를 표현하는 데이터 클래스"""

    channel_id: str
    platform: str
    channel_name: str
    title: str = ""
    category: str = ""
    record_type: str = "scheduled"
    started_at: datetime | None = None
    part: int = 0


class SessionManager:
    """채널별 녹화 세션을 추적·관리하는 싱글턴 서비스"""

    _sessions: dict[str, RecordingSession] = {}

    @classmethod
    def start_session(
        cls,
        channel_id: str,
        platform: str,
        channel_name: str,
        meta: dict[str, Any],
        record_type: str = "scheduled",
    ) -> RecordingSession:
        if channel_id not in cls._sessions:
            session = cls._create_new_session(channel_id, platform, channel_name, meta, record_type)
            cls._sessions[channel_id] = session
        else:
            session = cls._update_existing_session(channel_id, meta)
        cls._persist_session(session)
        return session

    @classmethod
    def _create_new_session(
        cls,
        channel_id: str,
        platform: str,
        channel_name: str,
        meta: dict[str, Any],
        record_type: str,
    ) -> RecordingSession:
        return RecordingSession(
            channel_id=channel_id,
            platform=platform,
            channel_name=channel_name,
            title=meta.get("title", ""),
            category=meta.get("category", ""),
            record_type=record_type,
            started_at=datetime.now(),
            part=1,
        )

    @classmethod
    def _update_existing_session(cls, channel_id: str, meta: dict[str, Any]) -> RecordingSession:
        session = cls._sessions[channel_id]
        session.part += 1
        session.title = meta.get("title", session.title)
        session.category = meta.get("category", session.category)
        return session

    @classmethod
    def end_session(cls, channel_id: str) -> RecordingSession | None:
        """세션을 종료하고 제거합니다. 종료된 세션 정보를 반환합니다."""
        cls._remove_persisted_session(channel_id)
        return cls._sessions.pop(channel_id, None)

    @classmethod
    def get_session(cls, channel_id: str) -> RecordingSession | None:
        """현재 활성 세션을 조회합니다."""
        return cls._sessions.get(channel_id)

    @classmethod
    def get_all_active_sessions(cls) -> dict[str, RecordingSession]:
        """모든 활성 세션 목록을 반환합니다. (API 응답용)"""
        return dict(cls._sessions)

    @classmethod
    def restore_session(
        cls,
        channel_id: str,
        platform: str,
        channel_name: str,
        title: str = "",
        record_type: str = "scheduled",
        part: int = 0,
    ) -> RecordingSession:
        """서버 재시작 시 세션 상태를 복구합니다."""
        session = RecordingSession(
            channel_id=channel_id,
            platform=platform,
            channel_name=channel_name,
            title=title,
            record_type=record_type,
            started_at=datetime.now(),
            part=part,
        )
        cls._sessions[channel_id] = session
        return session

    @classmethod
    def _persist_session(cls, session: RecordingSession) -> None:
        try:
            from app.db.session import SessionLocal

            db = SessionLocal()
            try:
                cls._upsert_session_record(db, session)
                db.commit()
            finally:
                db.close()
        except Exception as e:
            from app.core.logger import logger

            logger.warning(f"세션 영속화 실패 (무시): {e}")

    @classmethod
    def _upsert_session_record(cls, db: Any, session: RecordingSession) -> None:
        from app.db.models import ActiveSession

        record = db.query(ActiveSession).filter_by(channel_id=session.channel_id).first()
        if record:
            record.part = session.part
            record.title = session.title
            record.category = session.category
        else:
            record = ActiveSession(
                channel_id=session.channel_id,
                platform=session.platform,
                channel_name=session.channel_name,
                title=session.title,
                category=session.category,
                record_type=session.record_type,
                started_at=session.started_at,
                part=session.part,
            )
            db.add(record)

    @classmethod
    def _remove_persisted_session(cls, channel_id: str) -> None:
        """DB에서 세션 레코드를 삭제합니다."""
        try:
            from app.db.models import ActiveSession
            from app.db.session import SessionLocal

            db = SessionLocal()
            try:
                db.query(ActiveSession).filter_by(channel_id=channel_id).delete()
                db.commit()
            finally:
                db.close()
        except Exception as e:
            from app.core.logger import logger

            logger.warning(f"세션 삭제 실패 (무시): {e}")

    @classmethod
    def restore_all_sessions(cls) -> None:
        """서버 재시작 시 DB에서 세션을 복구합니다."""
        try:
            from app.db.models import ActiveSession
            from app.db.session import SessionLocal

            db = SessionLocal()
            try:
                records = db.query(ActiveSession).all()
                for r in records:
                    cls._sessions[r.channel_id] = RecordingSession(
                        channel_id=r.channel_id,
                        platform=r.platform,
                        channel_name=r.channel_name,
                        title=r.title,
                        category=r.category,
                        record_type=r.record_type,
                        started_at=r.started_at,
                        part=r.part,
                    )
                if records:
                    from app.core.logger import logger

                    logger.info(f"{len(records)}개 세션 DB에서 복구 완료")
            finally:
                db.close()
        except Exception as e:
            from app.core.logger import logger

            logger.warning(f"세션 복구 실패 (무시): {e}")
