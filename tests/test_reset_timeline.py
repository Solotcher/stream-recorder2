import shutil
import subprocess

import pytest

from app.utils import reset_timeline as rt


@pytest.fixture
def clips(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg 필요")
    paths = []
    for offset in (20, 2):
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
