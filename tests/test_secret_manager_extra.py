"""
Extended secret manager tests: rotate_key, empty values, lazy logger.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from cryptography.fernet import Fernet


@pytest.fixture(autouse=True)
def _isolate_key(monkeypatch, tmp_path):
    """Override DATA_DIR for each test."""
    from app.core.config import settings

    old = settings.DATA_DIR
    settings.DATA_DIR = str(tmp_path)
    yield
    settings.DATA_DIR = old


def test_encrypt_empty_string():
    """Empty string should return empty string."""
    from app.utils.secret_manager import encrypt_secret_value

    assert encrypt_secret_value("") == ""
    assert encrypt_secret_value(None) == ""


def test_decrypt_empty_string():
    """Empty string should return empty string."""
    from app.utils.secret_manager import decrypt_secret_value

    assert decrypt_secret_value("") == ""
    assert decrypt_secret_value(None) == ""


def test_rotate_key_creates_new_key():
    """rotate_key writes a new key to data/.key."""
    from app.core.config import settings
    from app.utils.secret_manager import _get_or_create_key, rotate_key

    key_dir = os.path.join(settings.DATA_DIR, ".key")
    # Create initial key
    old_key = _get_or_create_key()
    assert os.path.exists(key_dir)

    # Rotate
    new_key = Fernet.generate_key()
    result = rotate_key(new_key)
    assert result == new_key

    # Verify the file was updated
    with open(key_dir, "rb") as f:
        on_disk = f.read()
    assert on_disk == new_key
    assert on_disk != old_key


def test_rotate_key_default_generates():
    """rotate_key() without args generates a new key."""
    from app.utils.secret_manager import _get_or_create_key, rotate_key

    _get_or_create_key()
    new_key = rotate_key()
    assert isinstance(new_key, bytes)
    assert len(new_key) > 0


def test_get_or_create_key_creates_dir():
    """Key creation should create the data dir if missing."""
    from app.utils.secret_manager import _get_or_create_key

    key = _get_or_create_key()
    assert isinstance(key, bytes)
    assert len(key) > 0


def test_encrypt_with_wrong_key(monkeypatch):
    """Decrypting with different key returns original + warning."""
    from app.utils.secret_manager import decrypt_secret_value, encrypt_secret_value, rotate_key

    val = encrypt_secret_value("secret123")
    assert val.startswith("enc:")

    # Rotate key so decryption with new key fails
    new_key = Fernet.generate_key()
    rotate_key(new_key)

    result = decrypt_secret_value(val)
    # Should return the original encrypted value on decrypt failure
    assert result == val


def test_non_string_decrypt():
    """Non-string input to decrypt returns empty string."""
    from app.utils.secret_manager import decrypt_secret_value

    assert decrypt_secret_value(None) == ""
    assert decrypt_secret_value(123) == 123  # non-str returns as-is
