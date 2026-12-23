import os
from collections.abc import Generator
from typing import Any

from sqlalchemy import StaticPool, create_engine, event
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from app.core.config import settings

# 데이터베이스 디렉토리 보장
# STREAMREC_DB_DIR: 테스트가 프로덕션 data/stream_record.db를 겸어쓰지 않도록
# 하는 격리 스위치 (tests/conftest.py가 테스트 세션 전에 설정한다).
DB_DIR = os.environ.get("STREAMREC_DB_DIR") or os.path.join(settings.BASE_DIR, "data")
os.makedirs(DB_DIR, exist_ok=True)

DB_PATH = os.path.join(DB_DIR, "stream_record.db")
SQLALCHEMY_DATABASE_URL = f"sqlite:///{DB_PATH}"

# SQLite는 멀티 스레드 접속을 허용하려면 check_same_thread=False가 필요
# StaticPool: SQLite는 단일 connection만 write가 가능하므로 thread-safe 단일 pool 사용
# pool_pre_ping: 연결이 살아있는지 각 획득 시 ping 확인 (죽은 연결 자동 회복)
# pool_recycle: 300초마다 연결 재생성 (장시간 유휴 연결 끊김 방지)
engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
    pool_pre_ping=True,
    pool_recycle=300,
)


# WAL 모드 + busy_timeout: FastAPI async + Celery sync 동시 접근 시 DB Lock 방지
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection: Any, connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def _migrate_channel_columns() -> None:
    """기존 SQLite 테이블에 신규 컬럼을 idempotent하게 추가한다 (create_all은 ALTER 불가)."""
    from sqlalchemy import text

    additions = {
        "scheduled_check": "ALTER TABLE channels ADD COLUMN scheduled_check BOOLEAN DEFAULT 0",
        "check_interval_minutes": (
            "ALTER TABLE channels ADD COLUMN check_interval_minutes INTEGER DEFAULT 10"
        ),
        "duration_seconds": "ALTER TABLE channels ADD COLUMN duration_seconds INTEGER",
    }
    with engine.begin() as conn:
        existing = {row[1] for row in conn.execute(text("PRAGMA table_info(channels)"))}
        for column, ddl in additions.items():
            if column not in existing:
                conn.execute(text(ddl))


def init_db() -> None:

    Base.metadata.create_all(bind=engine)
    _migrate_channel_columns()


def get_db() -> Generator[Session, None, None]:
    """FastAPI Dependency Injection용"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
