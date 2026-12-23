"""
env_manager tests for remaining uncovered paths.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch, tmp_path):
    """Override DATA_DIR for each test."""
    from app.core.config import settings

    old = settings.DATA_DIR
    settings.DATA_DIR = str(tmp_path)
    yield
    settings.DATA_DIR = old


def test_data_dir_isolates_settings_and_log_level(tmp_path, monkeypatch):
    import runpy

    from app.api import log_level
    from app.core import config

    env = tmp_path / ".env"
    env.write_text("TELEGRAM_CHAT_ID=fixture_only\nLOG_LEVEL=INFO\n", encoding="utf-8")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setattr(config.settings, "BASE_DIR", str(tmp_path / "unused"))
    isolated = runpy.run_path(config.__file__)["settings"]
    assert isolated.TELEGRAM_CHAT_ID == "fixture_only"
    log_level._persist_log_level_to_env("WARNING")
    assert "LOG_LEVEL=WARNING" in env.read_text(encoding="utf-8")


def test_update_env_file_new_file():
    """update_env_file creates a new .env if none exists."""
    from app.utils.env_manager import update_env_file

    update_env_file({"FRESH_KEY": "fresh_value"})
    from app.core.config import settings

    env_path = os.path.join(settings.DATA_DIR, ".env")
    assert os.path.exists(env_path)
    with open(env_path, encoding="utf-8") as f:
        content = f.read()
    assert "FRESH_KEY=fresh_value" in content


def test_update_env_file_preserves_comments():
    """Comments in existing .env are preserved."""
    from app.core.config import settings

    env_path = os.path.join(settings.DATA_DIR, ".env")
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("# This is a comment\nEXISTING_KEY=old_value\n")
    from app.utils.env_manager import update_env_file

    update_env_file({"NEW_KEY": "new_value"})
    with open(env_path, encoding="utf-8") as f:
        content = f.read()
    assert "# This is a comment" in content
    assert "NEW_KEY=new_value" in content
    assert "EXISTING_KEY=old_value" in content


def test_load_env_decrypted_no_file():
    """load_env_decrypted returns {} when no .env exists."""
    from app.utils.env_manager import load_env_decrypted

    result = load_env_decrypted()
    assert result == {}


def test_load_env_decrypted_reads_plain():
    """Plain values are returned as-is."""
    from app.core.config import settings

    env_path = os.path.join(settings.DATA_DIR, ".env")
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("PLAIN_KEY=plain_value\n")
    from app.utils.env_manager import load_env_decrypted

    result = load_env_decrypted()
    assert result["PLAIN_KEY"] == "plain_value"


def test_load_env_decrypted_skips_blank_lines():
    """Blank lines and comments are skipped."""
    from app.core.config import settings

    env_path = os.path.join(settings.DATA_DIR, ".env")
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("\n# comment\n\nKEY=val\n")
    from app.utils.env_manager import load_env_decrypted

    result = load_env_decrypted()
    assert result == {"KEY": "val"}


def test_update_env_file_updates_existing_key():
    """Existing key in .env is updated in-place."""
    from app.core.config import settings

    env_path = os.path.join(settings.DATA_DIR, ".env")
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("ALPHA=first\nBETA=second\n")
    from app.utils.env_manager import update_env_file

    update_env_file({"ALPHA": "updated"})
    with open(env_path, encoding="utf-8") as f:
        content = f.read()
    assert "ALPHA=updated" in content
    assert "BETA=second" in content
