"""data/ 백업 스크립지 검증: 일관성 SQLite 스냅샷 + 시크릿 보존 + 보존 정책."""

import os
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts.backup_data import run_backup


@pytest.fixture
def fake_data_dir(tmp_path):
    """실제 data/와 같은 구조의 가짜 디렉터리 (시크릿 + DB + 런타임 쓰레기)."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / ".key").write_bytes(b"k" * 44)
    (data_dir / ".env").write_text("API_KEY=enc:test\nOUTPUT_DIR=/x\n", encoding="utf-8")
    (data_dir / "cookies.json").write_text("{}", encoding="utf-8")
    # 런타임 상태 (백업에서 제외되어야 함)
    (data_dir / "runtime_app.lock").write_text("", encoding="utf-8")
    (data_dir / "runtime_app.json").write_text("{}", encoding="utf-8")
    (data_dir / "active_pids.json").write_text("{}", encoding="utf-8")
    (data_dir / "stream_record.db-wal").write_bytes(b"junk")
    (data_dir / "stream_record.db-shm").write_bytes(b"junk")
    # 실제 SQLite DB (WAL 모드)
    db_path = data_dir / "stream_record.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE channels (id TEXT PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO channels VALUES ('ch_backup_test', '백업테스트')")
    conn.commit()
    conn.close()
    return data_dir


def _extract_db(zip_path: str, dest_dir) -> str:
    with zipfile.ZipFile(zip_path) as zf:
        zf.extract("stream_record.db", dest_dir)
    return str(dest_dir / "stream_record.db")


def test_backup_creates_zip_with_secrets_and_db(fake_data_dir, tmp_path):
    """백업 zip에 .key/.env/쿠키/DB가 들어가고, 런타임 쓰레기는 빠진다."""
    backup_dir = tmp_path / "backups"
    archive = run_backup(data_dir=str(fake_data_dir), backup_dir=str(backup_dir))

    assert os.path.exists(archive)
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    assert ".key" in names
    assert ".env" in names
    assert "cookies.json" in names
    assert "stream_record.db" in names
    # 런타임 상태와 원시 WAL/SHM은 제외
    assert "runtime_app.lock" not in names
    assert "runtime_app.json" not in names
    assert "active_pids.json" not in names
    assert "stream_record.db-wal" not in names
    assert "stream_record.db-shm" not in names


def test_backed_up_db_is_queryable(fake_data_dir, tmp_path):
    """백업된 DB가 유효한 SQLite이고 데이터까지 살아 있다 (복원 가능성 증명)."""
    backup_dir = tmp_path / "backups"
    archive = run_backup(data_dir=str(fake_data_dir), backup_dir=str(backup_dir), keep=20)

    restored_db = _extract_db(archive, tmp_path / "restore")
    conn = sqlite3.connect(restored_db)
    rows = conn.execute("SELECT id, name FROM channels").fetchall()
    conn.close()
    assert rows == [("ch_backup_test", "백업테스트")]


@pytest.mark.parametrize("keep", [0, -1])
def test_invalid_keep_preserves_archives(fake_data_dir, tmp_path, keep):
    folder = tmp_path / "backups"
    folder.mkdir()
    before = {"data-20200101-000000.zip": b"old", "other.zip": b"other"}
    for name, data in before.items():
        (folder / name).write_bytes(data)
    with pytest.raises(ValueError, match="keep"):
        run_backup(str(fake_data_dir), str(folder), keep)
    assert {f.name: f.read_bytes() for f in folder.iterdir()} == before


@pytest.mark.parametrize("keep", ["0", "-1"])
def test_cli_rejects_invalid_keep(fake_data_dir, tmp_path, keep):
    script = Path(__file__).parents[1] / "scripts" / "backup_data.py"
    folder = tmp_path / "new"
    result = subprocess.run(
        [
            sys.executable,
            script,
            "--data-dir",
            fake_data_dir,
            "--backup-dir",
            folder,
            "--keep",
            keep,
        ],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 2 and b"--keep" in result.stderr
    assert not folder.exists()


@pytest.mark.parametrize("keep", [1, 3])
def test_retention_keeps_only_newest(fake_data_dir, tmp_path, keep):
    """keep 개수만 남기고 오래된 백업을 삭제한다."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    for i in range(5):
        old = backup_dir / f"data-2020010{i}-000000.zip"
        old.write_bytes(b"old")
    archive = run_backup(data_dir=str(fake_data_dir), backup_dir=str(backup_dir), keep=keep)

    remaining = sorted(os.listdir(backup_dir))
    assert len(remaining) == keep
    assert remaining[-1] == os.path.basename(archive)
    assert remaining[:-1] == [f"data-2020010{i}-000000.zip" for i in range(6 - keep, 5)]


def test_backup_without_db_still_saves_secrets(fake_data_dir, tmp_path):
    """DB가 없어도 시크릿은 백업된다 (초기 설치 상태)."""
    os.remove(fake_data_dir / "stream_record.db")
    backup_dir = tmp_path / "backups"
    archive = run_backup(data_dir=str(fake_data_dir), backup_dir=str(backup_dir), keep=20)
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    assert ".key" in names
    assert "stream_record.db" not in names
