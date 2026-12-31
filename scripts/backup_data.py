"""data/ 백업: SQLite 일관성 스냅샷 + 시크릿 보존 + 보존 정책.

사용법:
    python scripts/backup_data.py                       # 기본: ./data -> ./backups, 20개 보존
    python scripts/backup_data.py --keep 10            # 보존 개수 변경
    python scripts/backup_data.py --backup-dir D:\\bx  # 백업 대상 변경

복원: 컨테이너 중지 -> zip 해제 -> data/ 교체 -> 재기동.
DB는 sqlite3 backup API로 스냅샷해 WAL 모드에서도 일관성을 보장한다.
런타임 상태(runtime_*, active_pids)는 복원 시 혼란을 방지하기 위해 제외한다.
"""

import argparse
import glob
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime

DB_NAME = "stream_record.db"
ARCHIVE_PREFIX = "data-"
# 복원 시 혼란을 주는 런타임 산출물 — 백업에서 제외
EXCLUDE_EXACT = {"active_pids.json"}
EXCLUDE_PREFIXES = ("runtime_",)
EXCLUDE_SUFFIXES = (".lock", "-wal", "-shm")


def _is_excluded(name: str) -> bool:
    if name in EXCLUDE_EXACT:
        return True
    if name.startswith(DB_NAME):
        return True  # DB는 backup API로 별도 처리
    return name.startswith(EXCLUDE_PREFIXES) or name.endswith(EXCLUDE_SUFFIXES)


def _backup_sqlite(src_path: str, dst_path: str) -> None:
    """sqlite3 backup API — 쓰기 중인 WAL DB도 일관성 있게 스냅샷한다."""
    if not os.path.exists(src_path):
        return
    src = sqlite3.connect(src_path)
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def run_backup(data_dir: str, backup_dir: str, keep: int = 20) -> str:
    """data_dir을 타임스탬프 zip으로 백업하고 keep 개수만 남긴다. zip 경로 반환."""
    if type(keep) is not int or keep < 1:
        raise ValueError("keep은 1 이상의 정수여야 합니다.")
    os.makedirs(backup_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive_path = os.path.join(backup_dir, f"{ARCHIVE_PREFIX}{timestamp}.zip")

    with tempfile.TemporaryDirectory() as stage:
        _backup_sqlite(os.path.join(data_dir, DB_NAME), os.path.join(stage, DB_NAME))
        for name in sorted(os.listdir(data_dir)):
            src = os.path.join(data_dir, name)
            if not os.path.isfile(src) or _is_excluded(name):
                continue
            shutil.copy2(src, os.path.join(stage, name))
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in sorted(os.listdir(stage)):
                zf.write(os.path.join(stage, name), name)

    _apply_retention(backup_dir, keep)
    return archive_path


def _apply_retention(backup_dir: str, keep: int) -> None:
    archives = sorted(glob.glob(os.path.join(backup_dir, f"{ARCHIVE_PREFIX}*.zip")))
    for old in archives[:-keep]:
        os.remove(old)


def main() -> None:
    parser = argparse.ArgumentParser(description="data/ 백업 (SQLite 일관성 보장)")
    parser.add_argument("--data-dir", default=os.path.join(os.path.dirname(__file__), "..", "data"))
    parser.add_argument(
        "--backup-dir", default=os.path.join(os.path.dirname(__file__), "..", "backups")
    )
    parser.add_argument("--keep", type=int, default=20)
    args = parser.parse_args()
    if args.keep < 1:
        parser.error("--keep은 1 이상이어야 합니다.")

    archive = run_backup(data_dir=args.data_dir, backup_dir=args.backup_dir, keep=args.keep)
    size_kb = os.path.getsize(archive) / 1024
    print(f"백업 완료: {archive} ({size_kb:.0f} KB)")


if __name__ == "__main__":
    main()
