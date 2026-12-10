"""
Session Manager 단위 테스트 (Mock 기반)

Run: pytest tests/test_session_manager.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from datetime import datetime
from unittest.mock import MagicMock, patch

from app.services.session_manager import RecordingSession, SessionManager


def _cleanup():
    SessionManager._sessions.clear()


# ═══════════════════════════════════════════════════════════════════════════
# RecordingSession dataclass
# ═══════════════════════════════════════════════════════════════════════════


class TestRecordingSession:
    def test_has_required_fields(self):
        now = datetime.now()
        s = RecordingSession(
            channel_id="ch1",
            platform="twitch",
            channel_name="Test",
            title="Live!",
            category="Gaming",
            record_type="scheduled",
            started_at=now,
            part=1,
        )
        assert s.channel_id == "ch1"
        assert s.part == 1
        assert s.started_at == now


# ═══════════════════════════════════════════════════════════════════════════
# start_session
# ═══════════════════════════════════════════════════════════════════════════


class TestStartSession:
    def setup_method(self):
        _cleanup()

    def test_creates_new_session(self):
        session = SessionManager.start_session(
            "ch1",
            "twitch",
            "Test",
            {"title": "Hello"},
        )
        assert session.channel_id == "ch1"
        assert session.platform == "twitch"
        assert session.channel_name == "Test"
        assert session.title == "Hello"
        assert session.part == 1

    def test_increments_part_for_existing_session(self):
        SessionManager.start_session("ch1", "twitch", "Test", {"title": "Hello"})
        session = SessionManager.start_session("ch1", "twitch", "Test", {"title": "Hi again"})
        assert session.part == 2
        assert session.title == "Hi again"

    def test_updates_title_and_category(self):
        SessionManager.start_session(
            "ch1", "twitch", "Test", {"title": "Hello", "category": "Gaming"}
        )
        session = SessionManager.start_session(
            "ch1", "twitch", "Test", {"title": "New Title", "category": "New Category"}
        )
        assert session.title == "New Title"
        assert session.category == "New Category"


# ═══════════════════════════════════════════════════════════════════════════
# end_session
# ═══════════════════════════════════════════════════════════════════════════


class TestEndSession:
    def setup_method(self):
        _cleanup()

    def test_removes_and_returns_session(self):
        SessionManager.start_session("ch1", "twitch", "Test", {})
        ended = SessionManager.end_session("ch1")
        assert ended is not None
        assert ended.channel_id == "ch1"
        assert SessionManager.get_session("ch1") is None

    def test_returns_none_for_unknown(self):
        assert SessionManager.end_session("nonexistent") is None


# ═══════════════════════════════════════════════════════════════════════════
# get_session / get_all_active_sessions
# ═══════════════════════════════════════════════════════════════════════════


class TestGetSessions:
    def setup_method(self):
        _cleanup()

    def test_get_session_returns_none_for_missing(self):
        assert SessionManager.get_session("ch_missing") is None

    def test_get_session_returns_active(self):
        SessionManager.start_session("ch1", "twitch", "Test", {})
        assert SessionManager.get_session("ch1") is not None

    def test_get_all_active_sessions_returns_copy(self):
        SessionManager.start_session("ch1", "twitch", "Test", {})
        SessionManager.start_session("ch2", "youtube", "YT", {})
        result = SessionManager.get_all_active_sessions()
        assert len(result) == 2
        result.pop("ch1")
        assert len(SessionManager.get_all_active_sessions()) == 2


# ═══════════════════════════════════════════════════════════════════════════
# restore_session
# ═══════════════════════════════════════════════════════════════════════════


class TestRestoreSession:
    def setup_method(self):
        _cleanup()

    def test_restores_session_with_given_values(self):
        session = SessionManager.restore_session(
            "ch1", "twitch", "Streamer", title="Old Title", part=3
        )
        assert session.channel_id == "ch1"
        assert session.channel_name == "Streamer"
        assert session.part == 3
        assert session.title == "Old Title"
        assert session.record_type == "scheduled"

    def test_adds_to_active_sessions(self):
        SessionManager.restore_session("ch1", "twitch", "Streamer")
        assert SessionManager.get_session("ch1") is not None

    def test_restore_defaults(self):
        session = SessionManager.restore_session("ch1", "twitch", "Streamer")
        assert session.part == 0
        assert session.title == ""


# ═══════════════════════════════════════════════════════════════════════════
# _persist_session (DB)
# ═══════════════════════════════════════════════════════════════════════════


class TestPersistSession:
    def setup_method(self):
        _cleanup()

    @patch("app.db.session.SessionLocal")
    def test_persist_creates_new_record(self, mock_db_cls):
        mock_db = MagicMock()
        mock_db_cls.return_value = mock_db
        mock_db.query.return_value.filter_by.return_value.first.return_value = None

        SessionManager.start_session("ch1", "twitch", "Test", {"title": "Live"})
        mock_db.add.assert_called_once()
        mock_db.commit.assert_called_once()

    @patch("app.db.session.SessionLocal")
    def test_persist_updates_existing_record(self, mock_db_cls):
        mock_db = MagicMock()
        mock_db_cls.return_value = mock_db
        mock_db.query.return_value.filter_by.return_value.first.return_value = MagicMock()

        SessionManager.start_session("ch1", "twitch", "Test", {"title": "Live"})
        mock_db.add.assert_not_called()
        mock_db.commit.assert_called_once()

    @patch("app.db.session.SessionLocal", side_effect=Exception("DB down"))
    def test_persist_failure_does_not_raise(self, _):
        session = SessionManager.start_session("ch1", "twitch", "Test", {"title": "Live"})
        assert session.channel_id == "ch1"


# ═══════════════════════════════════════════════════════════════════════════
# _remove_persisted_session (DB)
# ═══════════════════════════════════════════════════════════════════════════


class TestRemovePersistedSession:
    def setup_method(self):
        _cleanup()

    @patch("app.db.session.SessionLocal")
    def test_removes_record(self, mock_db_cls):
        mock_db = MagicMock()
        mock_db_cls.return_value = mock_db

        SessionManager.start_session("ch1", "twitch", "Test", {})
        SessionManager.end_session("ch1")

        mock_db.query.return_value.filter_by.return_value.delete.assert_called_once()
        assert mock_db.commit.call_count >= 1  # start_session + end_session 모두 commit

    @patch("app.db.session.SessionLocal", side_effect=Exception("DB down"))
    def test_remove_failure_does_not_raise(self, _):
        _cleanup()
        SessionManager.end_session("ch1")  # should not raise


# ═══════════════════════════════════════════════════════════════════════════
# restore_all_sessions (DB)
# ═══════════════════════════════════════════════════════════════════════════


class TestRestoreAllSessions:
    def setup_method(self):
        _cleanup()

    @patch("app.db.session.SessionLocal")
    def test_restores_from_db_records(self, mock_db_cls):
        mock_db = MagicMock()
        mock_db_cls.return_value = mock_db
        mock_records = [
            MagicMock(
                channel_id="ch1",
                platform="twitch",
                channel_name="TestA",
                title="",
                category="",
                record_type="scheduled",
                started_at=datetime.now(),
                part=1,
            ),
            MagicMock(
                channel_id="ch2",
                platform="youtube",
                channel_name="TestB",
                title="Stream",
                category="Gaming",
                record_type="scheduled",
                started_at=datetime.now(),
                part=2,
            ),
        ]
        mock_db.query.return_value.all.return_value = mock_records

        SessionManager.restore_all_sessions()
        assert len(SessionManager.get_all_active_sessions()) == 2
        assert SessionManager.get_session("ch2").part == 2

    @patch("app.db.session.SessionLocal")
    def test_empty_db_does_nothing(self, mock_db_cls):
        mock_db = MagicMock()
        mock_db_cls.return_value = mock_db
        mock_db.query.return_value.all.return_value = []

        SessionManager.restore_all_sessions()
        assert len(SessionManager.get_all_active_sessions()) == 0

    @patch("app.db.session.SessionLocal", side_effect=Exception("DB down"))
    def test_db_error_does_not_raise(self, _):
        SessionManager.restore_all_sessions()  # should not raise
