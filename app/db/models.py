from sqlalchemy import Boolean, Column, DateTime, Integer, String

from app.db.session import Base


class Channel(Base):
    __tablename__ = "channels"

    id = Column(
        String, primary_key=True, index=True, doc="플랫폼별 스트리머 고유 ID (예: 111111 등)"
    )
    platform = Column(String, nullable=False, doc="chzzk, twitch, soop 등")
    name = Column(String, nullable=False, doc="스트리머 표시 닉네임")
    resolution = Column(String, default="best", doc="녹화 화질 선호도")
    is_active = Column(Boolean, default=True, doc="True일 때만 스케줄러가 모니터링 수행")
    scheduled_check = Column(
        Boolean, default=False, doc="True면 앱 내 예약 체크로 녹화 (30초 폴러에서 제외)"
    )
    check_interval_minutes = Column(Integer, default=10, doc="예약 체크 주기(분)")
    duration_seconds = Column(
        Integer, nullable=True, doc="예약 녹화 자동 종료 시간(초), None이면 무제한"
    )


class ActiveSession(Base):
    __tablename__ = "active_sessions"

    channel_id = Column(String, primary_key=True)
    platform = Column(String, nullable=False)
    channel_name = Column(String, nullable=False)
    title = Column(String, default="")
    category = Column(String, default="")
    record_type = Column(String, default="scheduled")
    started_at = Column(DateTime, nullable=True)
    part = Column(Integer, default=0)
