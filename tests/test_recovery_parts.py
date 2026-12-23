from pathlib import Path

import pytest

from app.utils import recovery_parts as recovery


@pytest.mark.parametrize("tail", [True, False])
def test_long_part_missing_tail_rechecked_once(monkeypatch, tail):
    calls = []

    def probe(path, *args):
        if "-show_format" in args:
            return {
                "format": {"start_time": "1.4", "duration": "71.04"},
                "streams": [
                    {"codec_type": "video", "index": 0},
                    {"codec_type": "audio", "index": 1},
                ],
            }
        calls.append(args[1])
        times = [1.4, 4.36] if len(calls) == 1 else ([72.4] if tail else [])
        return {
            "packets": [
                {"stream_index": i, "dts_time": t, "duration_time": 0.04}
                for i in (0, 1)
                for t in times
            ]
        }

    monkeypatch.setattr(recovery, "_probe", probe)
    if tail:
        assert recovery._inspect("clip.ts")["audio"][1:3] == pytest.approx((1.4, 72.44))
    else:
        with pytest.raises(ValueError):
            recovery._inspect("clip.ts")
    assert len(calls) == 2 and "," not in calls[1]


def test_short_part_does_not_mistake_first_three_seconds_for_tail(monkeypatch):
    def probe(path, *args):
        if "-show_format" in args:
            return {
                "format": {"start_time": "1.4", "duration": "11.52"},
                "streams": [
                    {"codec_type": "video", "index": 0},
                    {"codec_type": "audio", "index": 1},
                ],
            }
        last = 12.88 if args[1] == "%" else 4.36
        return {
            "packets": [
                {"stream_index": i, "dts_time": t, "duration_time": 0.04}
                for i in (0, 1)
                for t in (1.4, last)
            ]
        }

    monkeypatch.setattr(recovery, "_probe", probe)
    assert recovery._inspect("clip.ts")["video"][2] == pytest.approx(12.92)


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


def test_youtube_clock_proof_does_not_prove_continuity(tmp_path, monkeypatch):
    streams = [
        dict(codec_type="video", start_time=0, duration=4),
        dict(codec_type="audio", start_time=0.992, duration=3.018594),
    ]
    proof = b"Adjusted ts offset for Input #1 by 993000 us to sync with Input #0."
    meta = {"streams": streams, "format": {"start_time": 0, "duration": 4.010594}}
    monkeypatch.setattr(recovery, "_probe", lambda *_: meta)
    parts = [str(tmp_path / f"{i}.mp4") for i in range(2)]
    for part in parts:
        assert recovery.youtube_tracks_aligned(part, proof)
    assert not recovery.continuous_parts(parts)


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


def test_mixed_track_order_normalized_before_concat(tmp_path, monkeypatch):
    files = [tmp_path / "video.ts", tmp_path / "audio.piece"]
    for p in files:
        p.write_bytes(p.name.encode())
    monkeypatch.setattr(recovery, "continuous_parts", lambda parts: True)

    def probe(path, *args):
        kinds = ["video", "audio"] if path == files[0] else ["audio", "video"]
        return {"streams": [{"codec_type": k} for k in kinds]}

    monkeypatch.setattr(recovery, "_probe", probe)

    def remux(cmd, **kwargs):
        assert [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"] == ["0:v:0", "0:a:0"]
        assert "-copyts" in cmd and "copy" in cmd
        Path(cmd[-1]).write_bytes(b"ordered")

    def join(listing, out, parts):
        assert (listing.parent / "part1").read_bytes() == b"ordered"
        out.write_bytes(b"done")

    monkeypatch.setattr(recovery.subprocess, "run", remux)
    monkeypatch.setattr(recovery, "_join", join)
    assert recovery.merge_recovery_parts(files, tmp_path / "final.ts")
    assert files[1].read_bytes() == b"audio.piece"
