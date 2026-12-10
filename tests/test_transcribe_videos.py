"""execution.transcribe_videos 순수 로직 단위 테스트.

faster_whisper 의존성은 변환 시점에 지연 임포트되므로,
아래 테스트는 순수 로직(포맷/경로/스킵 판정/CLI)만 검증한다 —
어느 Python 환경에서든 의존성 없이 실행 가능하다.
파일명 픽스처는 ASCII를 사용한다 (한글 경로 처리는 실제 실행 시
프로그래밍 방식 경로 해석으로 검증 — 유닛 테스트 대상 아님).
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from execution.transcribe_videos import (  # noqa: E402
    DEFAULT_BEAM_SIZE,
    DEFAULT_LANGUAGE,
    DEFAULT_MODEL,
    build_footer,
    build_header,
    find_video_files,
    format_segment,
    format_timestamp,
    is_complete,
    parse_args,
    partial_path_for,
    transcript_path_for,
)


class TestFormatTimestamp:
    def test_formats_hours_minutes_seconds(self):
        assert format_timestamp(0) == "[00:00:00]"
        assert format_timestamp(3661) == "[01:01:01]"
        assert format_timestamp(11006) == "[03:03:26]"

    def test_truncates_fractional_seconds(self):
        assert format_timestamp(59.9) == "[00:00:59]"

    def test_negative_input_clamps_to_zero(self):
        assert format_timestamp(-3.2) == "[00:00:00]"


class TestFindVideoFiles:
    def test_returns_sorted_mp4_only_flat(self, tmp_path):
        (tmp_path / "b.mp4").touch()
        (tmp_path / "a.mp4").touch()
        (tmp_path / "c.txt").touch()
        nested = tmp_path / "nested"
        nested.mkdir()
        (nested / "d.mp4").touch()  # 하위 폴더는 대상 아님 (비재귀)

        files = find_video_files(tmp_path)

        assert [p.name for p in files] == ["a.mp4", "b.mp4"]

    def test_missing_folder_raises_file_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="target-folder-not-exists"):
            find_video_files(tmp_path / "target-folder-not-exists")


class TestOutputPaths:
    def test_transcript_path_swaps_suffix_same_folder(self, tmp_path):
        video = tmp_path / "20261022_213411_sample.mp4"

        out = transcript_path_for(video)

        assert out == tmp_path / "20261022_213411_sample.txt"

    def test_partial_path_appends_txt_part(self, tmp_path):
        video = tmp_path / "20261022_213411_sample.mp4"

        out = partial_path_for(video)

        assert out == tmp_path / "20261022_213411_sample.txt.part"

    def test_multi_dot_filename_keeps_stem(self, tmp_path):
        video = tmp_path / "a.b.mp4"

        assert transcript_path_for(video) == tmp_path / "a.b.txt"
        assert partial_path_for(video) == tmp_path / "a.b.txt.part"


class TestIsComplete:
    def test_false_when_no_outputs_exist(self, tmp_path):
        video = tmp_path / "v.mp4"
        video.touch()

        assert is_complete(video) is False

    def test_true_only_when_final_txt_exists(self, tmp_path):
        video = tmp_path / "v.mp4"
        video.touch()
        transcript_path_for(video).touch()

        assert is_complete(video) is True

    def test_partial_only_is_not_complete(self, tmp_path):
        video = tmp_path / "v.mp4"
        video.touch()
        partial_path_for(video).touch()

        assert is_complete(video) is False


class TestSegmentAndBlocks:
    def test_format_segment_strips_text_and_formats_start(self):
        text = "  안녕하세요  "
        result = format_segment(11006.4, text)

        assert result == "[03:03:26] 안녕하세요"

    def test_build_header_contains_source_model_and_language(self, tmp_path):
        name = "20261022_213411_sample.mp4"
        video = tmp_path / name

        header = build_header(video, model_id="large-v3", language="ko", compute_type="int8")

        assert name in header
        assert "large-v3" in header
        assert "ko" in header
        assert "int8" in header

    def test_build_footer_contains_segment_count_and_elapsed(self):
        footer = build_footer(segment_count=1234, elapsed_sec=4980)

        assert "1234" in footer
        assert "4980" in footer


class TestParseArgs:
    def test_defaults_match_approved_design(self):
        args = parse_args(["--folder", str(Path("some-folder"))])

        assert args.model == DEFAULT_MODEL == "large-v3"
        assert args.language == DEFAULT_LANGUAGE == "ko"
        assert args.compute_type == "int8"
        assert args.beam_size == DEFAULT_BEAM_SIZE == 5
        assert args.cpu_threads == os.cpu_count()
        assert args.overwrite is False

    def test_overwrite_flag_enabled(self):
        args = parse_args(["--folder", "X", "--overwrite"])

        assert args.overwrite is True

    def test_folder_is_required(self):
        with pytest.raises(SystemExit):
            parse_args([])
