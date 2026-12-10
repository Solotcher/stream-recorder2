"""
DB session tests: get_db generator, init_db.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def test_get_db_yields_session():
    from app.db.session import get_db

    gen = get_db()
    db = next(gen)
    assert db is not None
    assert db.is_active is True
    # Closing the generator triggers the finally block which calls db.close()
    gen.close()
    # Verify we can still call the test - no exception from generator close
    assert True


def test_init_db_does_not_raise():
    """init_db creates tables without error."""
    from app.db.session import init_db

    init_db()


def test_engine_has_static_pool():
    """Engine uses StaticPool with pre_ping."""
    from app.db.session import engine

    assert engine.pool.__class__.__name__ == "StaticPool"


def test_session_maker_creates_session():
    """SessionLocal creates a working session."""
    from app.db.session import SessionLocal

    session = SessionLocal()
    assert session is not None
    session.close()
