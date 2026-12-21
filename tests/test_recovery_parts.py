from pathlib import Path

import pytest

from app.utils import recovery_parts as recovery


@pytest.mark.parametrize(
    "start,expected", [(12, True), (12.01, True), (11.8, False), (0, False), (15, False)]
)
def test_audio_boundary(tmp_path, monkeypatch, start, expected):
    paths = [str(tmp_path / f"{i}.ts") for i in range(2)]

    def inspect(path):
        if path == paths[0]:
            return {"video": ("h264", 10, 12, 0.04), "audio": ("aac", 10, 12, 0.02)}
        return {"video": ("h264", 12, 14, 0.04), "audio": ("aac", start, 14, 0.02)}

    monkeypatch.setattr(recovery, "_inspect", inspect)
    assert recovery.continuous_parts(paths) is expected


def test_failed_merge_preserves_sources(tmp_path, monkeypatch):
    parts = [str(tmp_path / f"{i}.ts") for i in range(2)]
    for path in parts:
        Path(path).write_bytes(b"invalid")
    target = tmp_path / "merged.ts"
    assert not recovery.continuous_parts(parts)
    monkeypatch.setattr(recovery, "continuous_parts", lambda paths: True)
    assert not recovery.merge_recovery_parts(parts, str(target))
    assert not target.exists()
    assert all(Path(p).read_bytes() == b"invalid" for p in parts)
    target.write_bytes(b"original")
    assert not recovery.merge_recovery_parts(parts, str(target))
    assert target.read_bytes() == b"original"
