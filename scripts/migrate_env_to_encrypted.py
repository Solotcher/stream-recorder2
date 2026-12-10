"""
Priority A2: 기존 plaintext .env를 Fernet 암호화로 마이그레이션.

실행: python scripts/migrate_env_to_encrypted.py

dry-run: --dry-run 플래그로 실제 저장 없이 무엇이 바뀔지 미리 확인.
"""

import argparse
import datetime
import os
import shutil
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def _resolve_data_dir(arg_data_dir: str) -> str:
    """DATA_DIR 결정. --data-dir 인자 > 환경변수 > settings."""
    if arg_data_dir:
        return arg_data_dir
    return os.environ.get("DATA_DIR") or _load_settings_data_dir()


def _load_settings_data_dir() -> str:
    """settings 동적 import (AppConfig 코드 로드 후)."""
    from app.core.config import settings

    return settings.DATA_DIR


def main():
    parser = argparse.ArgumentParser(description="기존 .env secret을 Fernet 암호화로 마이그레이션")
    parser.add_argument("--dry-run", action="store_true", help="실제 저장 없이 미리보기 출력")
    parser.add_argument("--data-dir", default=None, help="DATA_DIR Override (테스트용)")
    args = parser.parse_args()

    data_dir = _resolve_data_dir(args.data_dir)
    os.environ["DATA_DIR"] = data_dir  # 하위 호출에도 전파

    env_path = os.path.join(data_dir, ".env")
    if not os.path.exists(env_path):
        print(f"[INFO] .env 파일 없음 ({env_path}) - 건너뜁니다")
        return 0

    print(f"[INFO] .env 파일 읽는 중: {env_path}")

    # Lazy import (DATA_DIR 결정 후)
    from app.utils.env_manager import AUTOMATIC_SECRET_KEYS, update_env_file
    from app.utils.secret_manager import is_encrypted

    parsed = {}
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n\r")
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            parsed[key.strip()] = val.strip()

    to_encrypt = []
    already_encrypted = []
    no_change = []

    for key, val in parsed.items():
        if not AUTOMATIC_SECRET_KEYS.get(key):
            no_change.append(key)
            continue
        if is_encrypted(val):
            already_encrypted.append(key)
            continue
        if not val:
            no_change.append(key)
            continue
        to_encrypt.append((key, val))

    print("\n[분석 결과]")
    print(f"  암호화 대상: {len(to_encrypt)}건")
    print(f"  이미 암호화됨: {len(already_encrypted)}건")
    print(f"  변경 없음: {len(no_change)}건")

    if not to_encrypt:
        print("\n[DONE] 마이그레이션할 항목 없음")
        return 0

    if args.dry_run:
        print("\n[DRY-RUN] 다음 항목이 암호화됩니다:")
        for key, val in to_encrypt[:3]:
            masked = val[:20] + "..." if len(val) > 20 else val
            print(f"  - {key}: {masked}")
        if len(to_encrypt) > 3:
            print(f"  ... 외 {len(to_encrypt) - 3}건")
        print("\n실제 저장하려면 --dry-run 플래그 제외 후 다시 실행")
        return 0

    print(f"\n[실행] {len(to_encrypt)}건 마이그레이션 시작...")

    backup_path = env_path + f".backup-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}"
    shutil.copy2(env_path, backup_path)
    print(f" - 백업 위치: {backup_path}")

    updates = dict(to_encrypt)
    update_env_file(updates)

    print("[DONE] .env 마이그레이션 완료")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
