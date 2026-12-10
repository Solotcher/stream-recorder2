"""
Secret Manager tests - Fernet encryption round-trip.
Run: python test_secret_manager.py
"""

import contextlib
import os
import shutil
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


# Windows tempfile 정리를 위한 글로벌 cleanup
_LAST_TMPDIR = None


def _make_tmpdir():
    """테스트용 임시 DATA_DIR 생성. Project 디렉터리 안에 보관하여 권한 문제 회피."""
    global _LAST_TMPDIR
    if _LAST_TMPDIR and os.path.exists(_LAST_TMPDIR):
        with contextlib.suppress(Exception):
            shutil.rmtree(_LAST_TMPDIR, ignore_errors=True)
    tmpdir = os.path.join(os.path.dirname(__file__), "_test_tmpdir")
    shutil.rmtree(tmpdir, ignore_errors=True)
    os.makedirs(tmpdir, exist_ok=True)
    _LAST_TMPDIR = tmpdir
    return tmpdir


def _cleanup():
    """전역 임시 디렉터리 cleanup (Windows file lock 회피)."""
    if _LAST_TMPDIR and os.path.exists(_LAST_TMPDIR):
        with contextlib.suppress(Exception):
            shutil.rmtree(_LAST_TMPDIR, ignore_errors=True)


def test_encrypt_decrypt_roundtrip():
    """Encrypt then decrypt returns original."""
    tmpdir = _make_tmpdir()
    os.environ["DATA_DIR"] = tmpdir

    from app.utils import secret_manager

    plaintext = "test-secret-token-12345"
    encrypted = secret_manager.encrypt_secret_value(plaintext)
    assert encrypted.startswith("enc:"), "should have enc: prefix"
    assert plaintext not in encrypted, "plaintext should not appear"

    decrypted = secret_manager.decrypt_secret_value(encrypted)
    assert decrypted == plaintext, "round-trip failed"
    print("[PASS] encrypt/decrypt roundtrip")


def test_decrypt_plaintext_passthrough():
    """Values without enc: prefix are returned as-is."""
    from app.utils import secret_manager

    plain = "not-encrypted-token"
    result = secret_manager.decrypt_secret_value(plain)
    assert result == plain
    print("[PASS] plaintext passthrough")


def test_is_encrypted():
    """is_encrypted correctly identifies encrypted values."""
    from app.utils import secret_manager

    assert secret_manager.is_encrypted("enc:abc")
    assert not secret_manager.is_encrypted("plain")
    assert not secret_manager.is_encrypted("")
    print("[PASS] is_encrypted detection")


def test_decrypt_invalid_fernet_returns_as_is():
    """Invalid Fernet token returns original + logs warning."""
    from app.utils import secret_manager

    bad = "enc:not-a-real-token"
    result = secret_manager.decrypt_secret_value(bad)
    assert result == bad, "should return original on decryption failure"
    print("[PASS] invalid Fernet returns as-is")


def test_env_manager_auto_encrypt():
    """env_manager.update_env_file auto-encrypts secret fields."""
    tmpdir = _make_tmpdir()
    from app.core.config import settings as cfg

    old_data = cfg.DATA_DIR
    cfg.DATA_DIR = tmpdir
    from app.utils import env_manager

    updates = {
        "TELEGRAM_BOT_TOKEN": "real-bot-token-123",
        "OUTPUT_DIR": "/tmp/output",
    }
    env_manager.update_env_file(updates)

    env_path = os.path.join(tmpdir, ".env")
    with open(env_path, encoding="utf-8") as f:
        content = f.read()

    assert "TELEGRAM_BOT_TOKEN=enc:" in content, "token should be encrypted in .env"
    assert "real-bot-token-123" not in content, "plaintext must NOT appear"
    assert "OUTPUT_DIR=/tmp/output" in content, "OUTPUT_DIR should be plain"

    decrypted = env_manager.load_env_decrypted()
    assert decrypted["TELEGRAM_BOT_TOKEN"] == "real-bot-token-123"
    assert decrypted["OUTPUT_DIR"] == "/tmp/output"
    cfg.DATA_DIR = old_data
    print("[PASS] env_manager auto-encrypts secrets")


def test_no_double_encryption():
    """Already-encrypted values are not re-encrypted."""
    tmpdir = _make_tmpdir()
    from app.core.config import settings as cfg

    old_data = cfg.DATA_DIR
    cfg.DATA_DIR = tmpdir
    from app.utils import env_manager

    env_manager.update_env_file({"API_KEY": "my-key"})
    env_manager.update_env_file({"OUTPUT_DIR": "/tmp/out"})

    env_path = os.path.join(tmpdir, ".env")
    with open(env_path, encoding="utf-8") as f:
        content = f.read()
    assert content.count("API_KEY=enc:") == 1, "must not double-encrypt"
    assert "enc:enc:" not in content
    cfg.DATA_DIR = old_data
    print("[PASS] no double-encryption")


if __name__ == "__main__":
    print("=" * 60)
    print("secret_manager.py Tests")
    print("=" * 60)

    try:
        test_encrypt_decrypt_roundtrip()
        test_decrypt_plaintext_passthrough()
        test_is_encrypted()
        test_decrypt_invalid_fernet_returns_as_is()
        test_env_manager_auto_encrypt()
        test_no_double_encryption()

        print("=" * 60)
        print("[DONE] All secret manager tests passed!")
        print("=" * 60)
    finally:
        _cleanup()


def test_settings_construction_decrypts_api_key(tmp_path, monkeypatch):
    """Settings 생성 시점(치킨앤에그)에도 API_KEY가 인스턴스 DATA_DIR의 키로 복호화된다.

    회귀(2026-09-24 실측): _get_data_dir()이 '아직 생성 중인' settings를 lazy import해
    실패 → 복호화 스킵 → 암호문 리터럴이 API 키로 동작하던 버그. 생성 경로의
    복호화는 반드시 인스턴스의 DATA_DIR 키를 사용해야 한다.
    """
    from cryptography.fernet import Fernet

    from app.core.config import Settings

    plain = "regress-key-123"
    fernet_key = Fernet.generate_key()
    (tmp_path / ".key").write_bytes(fernet_key)
    ciphertext = "enc:" + Fernet(fernet_key).encrypt(plain.encode()).decode()
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"API_KEY={ciphertext}\nOUTPUT_DIR={tmp_path}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    # CI가 내려놓은 API_KEY="" 환경변수는 env_file보다 우선한다 — 이 테스트는
    # env_file 계약을 검증하므로 환경변수를 제거해야 한다(2026-12-10 CI 실측).
    monkeypatch.delenv("API_KEY", raising=False)
    instance = Settings(_env_file=str(env_file))

    assert plain == instance.API_KEY, "생성 시점 복호화 실패 — 암호문 리터럴로 남았음"
