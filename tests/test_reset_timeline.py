import shutil
import subprocess

import pytest

from app.utils import reset_timeline as rt


@pytest.fixture
def clips(tmp_path, request):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg 필요")
    paths = []
    for offset in getattr(request, "param", (20, 2)):
        path = tmp_path / f"clip{offset}.ts"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=96x64:rate=25",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo,atrim=end_sample=91136",
                "-t",
                "1.92",
                "-c:v",
                "libx264",
                "-bf",
                "0",
                "-c:a",
                "aac",
                "-output_ts_offset",
                str(offset),
                "-f",
                "mp4",
                path,
            ],
            check=True,
            timeout=20,
        )
        paths.append(path)
    return paths


@pytest.mark.parametrize("clips", [(20, 2), (20, 2, 1)], indirect=True)
def test_offset_reset_preserves_tracks(clips, tmp_path):
    target = tmp_path / "out.mp4"
    plan = rt.plan_join(tuple(rt.inspect_part(p) for p in clips))
    assert plan[0].duration == pytest.approx(1.92, abs=0.025)
    rt.join(plan, target)
    output = rt.inspect_part(target)
    for i, track in enumerate(output.tracks):
        assert track.count == sum(p.tracks[i].count for p in plan)
    with pytest.raises(ValueError):
        rt.verify_join(plan, clips[0])


def test_ambiguous_overlap_is_held(clips):
    part = rt.inspect_part(clips[0])
    with pytest.raises(ValueError):
        rt.plan_join((part, part))


def test_duplicate_presentation_with_valid_decode_order(clips, monkeypatch):
    packets = rt._packets

    def shifted(path):
        previous = None
        count = 0
        for packet in packets(path):
            if packet["stream_index"] == "0":
                count += 1
                if count == 12:
                    packet["pts_time"] = previous
                previous = packet["pts_time"]
            yield packet

    monkeypatch.setattr(rt, "_packets", shifted)
    with pytest.raises(ValueError):
        rt.inspect_part(clips[0])


def test_plan_checks_final_sample_like_verification(clips, monkeypatch):
    calls = []
    monkeypatch.setattr(
        rt, "_last_duration", lambda path, stream, packet: calls.append(stream["index"])
    )
    rt.inspect_part(clips[0])
    assert sorted(calls) == [0, 1]


def test_middle_pts_change_is_rejected(clips, tmp_path, monkeypatch):
    target = tmp_path / "joined.mp4"
    plan = rt.plan_join(tuple(rt.inspect_part(p) for p in clips))
    rt.join(plan, target)
    original = rt._packets

    def altered(path):
        for i, packet in enumerate(original(path)):
            if path == target and i == 35:
                packet["pts_time"] = str(float(packet["pts_time"]) + 0.01)
            yield packet

    monkeypatch.setattr(rt, "_packets", altered)
    with pytest.raises(ValueError):
        rt.verify_join(plan, target)


@pytest.mark.parametrize("case", ["space", "collision", "interrupted", "reordered"])
def test_hold_preserves_originals(tmp_path, monkeypatch, case):
    import json
    from types import SimpleNamespace

    from scripts import media_integrity as mi
    from scripts import recovery_job as jobs

    parts = [tmp_path / "p1.ts", tmp_path / "p2.ts"]
    for p in parts:
        assert mi.protect(tmp_path, p, "recording")
        p.write_bytes(b"source")
    ticket = jobs.enqueue_recovery(tmp_path, "a" * 32, parts, "user_stop", 123)
    target = tmp_path / f"p1-recovered-{ticket.stem}.mp4"
    if case == "collision":
        target.write_bytes(b"existing")
    elif case == "space":
        monkeypatch.setattr(jobs.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    elif case == "interrupted":
        ticket.with_suffix(".started").touch()
    else:
        data = json.loads(ticket.read_text())
        data["parts"].reverse()
        ticket.write_text(json.dumps(data))

    def forbidden(*args):
        pytest.fail("원본 검증 이전에 병합 실행")

    monkeypatch.setattr(rt, "inspect_part", forbidden)
    assert jobs.run_recovery(tmp_path, ticket) == "needs_review"
    assert all(p.read_bytes() == b"source" and not mi.can_release(tmp_path, p) for p in parts)
    if case == "collision":
        assert target.read_bytes() == b"existing"
    else:
        assert not target.exists()


def test_recovery_publish_once(clips, tmp_path):
    import json

    from scripts import media_integrity as mi
    from scripts import recovery_job as jobs

    rid = "b" * 32
    for p in clips:
        mi._write(tmp_path, p, phase="recording")
    ticket = jobs.enqueue_recovery(tmp_path, rid, clips, "user_stop", 123)
    assert jobs.run_recovery(tmp_path, ticket) == "joined_partial"
    assert jobs.run_recovery(tmp_path, ticket) == "joined_partial"
    target = next(tmp_path.glob("*.mp4"))
    report = json.loads(target.with_suffix(".segments.json").read_text())
    assert report["timings"]["merge"] > 0
    assert report["timings"]["analysis"] >= 0
    assert report["segments"][1]["remaining_seconds"] is None
    assert report["segments"][1]["evidence"] == "start_jump"
    assert all(not mi.can_release(tmp_path, p) for p in [*clips, target])
    assert len(list(tmp_path.glob("*.mp4"))) == 1
    target.unlink()
    assert jobs.result(ticket) == "needs_review"
