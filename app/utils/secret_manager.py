"""
Fernet Symmetric Encryption for sensitive .env values.
data/.key 파일에 Fernet 키 저장, 0o600 권한.

순환 import 회피: app.core.logger/config는 모듈 import 시 import하지 않고
함수 호출 시점에 lazy import 한다.
"""

import contextlib
import os

from cryptography.fernet import Fernet, InvalidToken

KEY_FILE_DEFAULT = "data/.key"
_ENCRYPTED_PREFIX = "enc:"


def _log(level: str, msg: str):
    """Lazy logger - startup 순서 무관하게 안전."""
    try:
        from app.core.logger import logger

        getattr(logger, level)(msg)
    except Exception:
        pass


def _get_data_dir() -> str:
    """DATA_DIR lazy lookup - circular import 회피용."""
    from app.core.config import settings

    return settings.DATA_DIR


def _get_or_create_key(data_dir: str | None = None) -> bytes:
    """Fernet 키를 (data_dir 또는 DATA_DIR)/.key에서 로드, 없으면 생성하여 저장.

    data_dir: Settings 생성 시점처럼 settings 싱글턴이 없을 때 호출부가
    명시적으로 전달한다 (치킨앤에그 회피).
    """
    if not data_dir:
        data_dir = _get_data_dir()
    key_file = os.path.join(data_dir, ".key")
    if os.path.exists(key_file):
        try:
            with open(key_file, "rb") as f:
                return f.read()
        except Exception as e:
            _log("error", f"Fernet key read failed: {e}")
            raise

    new_key = Fernet.generate_key()
    try:
        os.makedirs(os.path.dirname(key_file) or ".", exist_ok=True)
        with open(key_file, "wb") as f:
            f.write(new_key)
        with contextlib.suppress(OSError, NotImplementedError):
            os.chmod(key_file, 0o600)
        _log("info", "새 Fernet 키 생성됨 (data/.key)")
        return new_key
    except Exception as e:
        _log("error", f"Fernet key write failed: {e}")
        raise


def encrypt_secret_value(plaintext: str, data_dir: str | None = None) -> str:
    """
    평문 secret 값을 Fernet으로 암호화.
    Returns:
        "enc:<base64-ciphertext>" 형식 마커로 wrap된 결과.
        빈 문자열이나 None은 그대로 빈 값을 반환.
    """
    if not plaintext:
        return plaintext or ""
    fernet = Fernet(_get_or_create_key(data_dir))
    token = fernet.encrypt(plaintext.encode("utf-8"))
    return f"{_ENCRYPTED_PREFIX}{token.decode('ascii')}"


def decrypt_secret_value(encrypted: str, data_dir: str | None = None) -> str:
    """
    Fernet 암호화된 값을 복호화.
    encrypted가 "enc:" 접두사가 없으면 평문 그대로 반환.
    암호화 키가 잘못된 경우 원본 반환 + 경고 로깅.
    """
    if not encrypted or not isinstance(encrypted, str):
        return encrypted or ""

    if not encrypted.startswith(_ENCRYPTED_PREFIX):
        # 평문으로 저장된 기존 값 그대로 반환
        return encrypted

    token = encrypted[len(_ENCRYPTED_PREFIX) :]
    try:
        fernet = Fernet(_get_or_create_key(data_dir))
        return fernet.decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        _log("warning", "Fernet 복호화 실패 - 다른 키로 암호화된 값일 가능성")
        return encrypted
    except Exception as e:
        _log("error", f"Fernet 복호화 예외: {e}")
        return encrypted


def is_encrypted(value: str) -> bool:
    """값이 Fernet으로 암호화되어 저장된 형식인지 확인."""
    return bool(value) and isinstance(value, str) and value.startswith(_ENCRYPTED_PREFIX)


def rotate_key(new_key: bytes = None) -> bytes:
    """
    키 회전. 모든 .env의 enc: 값을 새 키로 재암호화해야 한다.
    Returns:
        새 Fernet 키.
    """
    key_file = os.path.join(_get_data_dir(), ".key")
    new_key = new_key or Fernet.generate_key()
    try:
        os.makedirs(os.path.dirname(key_file) or ".", exist_ok=True)
        with open(key_file, "wb") as f:
            f.write(new_key)
        with contextlib.suppress(OSError, NotImplementedError):
            os.chmod(key_file, 0o600)
        _log("warning", "Fernet 키 회전됨 - data/.env의 enc: 값 재암호화 필요")
        return new_key
    except Exception as e:
        _log("error", f"Fernet 키 회전 실패: {e}")
        raise
