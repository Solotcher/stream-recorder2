from __future__ import annotations

import os
from typing import Any

from app.core.config import settings

# Priority A2: .env 평문 secret 노출 방지. 이 키들은 자동 암호화 대상.
AUTOMATIC_SECRET_KEYS = {
    "TELEGRAM_BOT_TOKEN": True,
    "API_KEY": True,
    "RCLONE_REMOTE": True,
}


def update_env_file(updates: dict[str, str]) -> None:
    from app.utils.secret_manager import decrypt_secret_value, encrypt_secret_value, is_encrypted

    encrypted = _encrypt_updates(updates, is_encrypted, encrypt_secret_value)
    env_path = os.path.join(settings.DATA_DIR, ".env")
    lines = _read_env_lines(env_path)
    new_lines, updated_keys = _update_env_lines(lines, encrypted)
    _append_new_keys(new_lines, encrypted, updated_keys)
    _write_env_file(env_path, new_lines)
    _sync_settings(encrypted, decrypt_secret_value)


def _encrypt_updates(updates: dict, is_encrypted: Any, encrypt_secret_value: Any) -> dict:
    result = {}
    for key, value in updates.items():
        if AUTOMATIC_SECRET_KEYS.get(key) and value and not is_encrypted(value):
            result[key] = encrypt_secret_value(value)
        else:
            result[key] = value
    return result


def _read_env_lines(env_path: str) -> list[str]:
    if not os.path.exists(env_path):
        return []
    with open(env_path, encoding="utf-8") as f:
        return f.readlines()


def _update_env_lines(lines: list[str], encrypted: dict) -> tuple[list[str], set[str]]:
    updated_keys = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            new_lines.append(line)
            continue
        if "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in encrypted:
                new_lines.append(f"{key}={encrypted[key]}\n")
                updated_keys.add(key)
            else:
                new_lines.append(line)
        else:
            new_lines.append(line)
    return new_lines, updated_keys


def _append_new_keys(new_lines: list[str], encrypted: dict, updated_keys: set[str]) -> None:
    for key, value in encrypted.items():
        if key not in updated_keys:
            new_lines.append(f"{key}={value}\n")


def _write_env_file(env_path: str, new_lines: list[str]) -> None:
    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)


def _sync_settings(encrypted: dict, decrypt_secret_value: Any) -> None:
    for k, v in encrypted.items():
        if hasattr(settings, k):
            setattr(settings, k, decrypt_secret_value(v))


def load_env_decrypted() -> dict[str, str]:
    """
    .env 파일을 읽어서 자동 암호화된 키들을 평문으로 복호화한 dict 반환.
    진단·마이그레이션·UI 표시 등에서 사용.
    """
    from app.utils.secret_manager import decrypt_secret_value

    env_path = os.path.join(settings.DATA_DIR, ".env")
    result = {}
    if not os.path.exists(env_path):
        return result

    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if AUTOMATIC_SECRET_KEYS.get(key):
                val = decrypt_secret_value(val)
            result[key] = val
    return result
