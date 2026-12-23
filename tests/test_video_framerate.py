"""Regression tests for CFR conversion with audio preroll."""

from fractions import Fraction
import json
from pathlib import Path
import subprocess

import pytest

from backend.utils.anime_detect import ContentType
from backend.utils.config import VideoConfig
from backend.utils.ffprobe import FFProbe
from backend.utils.hwaccel import HWAccelCaps
from backend.workers.video import VideoConverter


def _run(*args: str) -> str:
    proc = subprocess.run(args, check=False, capture_output=True, text=True)  # noqa: S603
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


@pytest.fixture(scope="module")
def aac_preroll(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Create 96 CFR video frames starting 23 ms after the first AAC packet."""
    path = tmp_path_factory.mktemp("aac-preroll") / "input.mkv"
    _run(
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=24000/1001",
        "-f", "lavfi", "-i", "sine=duration=4", "-frames:v", "96",
        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(path),
    )  # fmt: skip
    return path


def _timestamps(path: Path, stream: str) -> tuple[Fraction, list[int], list[str]]:
    info = json.loads(
        _run(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            stream,
            "-show_packets",
            "-show_streams",
            "-show_data_hash",
            "md5",
            "-show_entries",
            "packet=pts,data_hash:stream=time_base",
            "-of",
            "json",
            str(path),
        )  # fmt: skip
    )
    return (
        Fraction(info["streams"][0]["time_base"]),
        sorted(packet["pts"] for packet in info["packets"]),
        [packet["data_hash"] for packet in info["packets"]],
    )


def _assert_timing(source: Path, output: Path, fps: Fraction, count: int) -> None:
    src_v_tb, src_v_pts, _ = _timestamps(source, "v:0")
    src_a_tb, src_a_pts, src_a_hashes = _timestamps(source, "a:0")
    v_tb, v_pts, _ = _timestamps(output, "v:0")
    a_tb, a_pts, a_hashes = _timestamps(output, "a:0")

    assert src_v_pts[0] * src_v_tb - src_a_pts[0] * src_a_tb == Fraction(23, 1000)
    assert len(v_pts) == count
    assert a_hashes == src_a_hashes
    assert len(a_pts) == len(src_a_pts)
    for before, after in zip(src_a_pts, a_pts, strict=True):
        assert (after - a_pts[0]) * a_tb == (before - src_a_pts[0]) * src_a_tb

    # CFR quantizes video PTS to the output frame grid before Matroska rounds to ms.
    video_delay = v_pts[0] * v_tb - a_pts[0] * a_tb
    if fps >= Fraction(24000, 1001):
        assert video_delay > 0
    assert abs(video_delay - Fraction(23, 1000)) <= 1 / (2 * fps) + v_tb
    for index, pts in enumerate(v_pts):
        assert abs((pts - v_pts[0]) * v_tb - index / fps) <= v_tb


@pytest.mark.parametrize(("framerate", "count"), [("", 96), ("30", 120), ("12", 48)])
def test_cfr_with_aac_preroll(tmp_path: Path, aac_preroll: Path, framerate: str, count: int):
    """Preserve native frame count and audio timing while honoring explicit rates."""
    worker = VideoConverter(
        config=VideoConfig(live_action_framerate=framerate, live_action_preset="fast"),
        ffmpeg_threads=2,
    )
    media = FFProbe().get_file_info(str(aac_preroll))
    assert media is not None
    output = tmp_path / "output.mkv"
    cmd = worker._build_ffmpeg_command(
        str(aac_preroll), str(output), ContentType.LIVE_ACTION, media.primary_video
    )
    _run(*cmd)
    _assert_timing(aac_preroll, output, Fraction(framerate or "24000/1001"), count)


def test_cfr_fills_gap_after_first_frame(tmp_path: Path, aac_preroll: Path):
    """Fill an interior video gap while leaving the initial AAC preroll alone."""
    gap = tmp_path / "gap.mkv"
    _run(
        "ffmpeg", "-v", "error", "-i", str(aac_preroll), "-vf", r"select=not(eq(n\,48))",
        "-fps_mode", "passthrough", "-enc_time_base", "demux",
        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy",
        str(gap),
    )  # fmt: skip
    assert len(_timestamps(gap, "v:0")[1]) == 95

    worker = VideoConverter(config=VideoConfig(live_action_preset="fast"), ffmpeg_threads=2)
    output = tmp_path / "output.mkv"
    _run(*worker._build_ffmpeg_command(str(gap), str(output), ContentType.LIVE_ACTION))
    _assert_timing(gap, output, Fraction(24000, 1001), 96)


@pytest.mark.parametrize("method", ["qsv", "vaapi", "nvenc"])
def test_hardware_resamples_before_upload(method: str):
    """Use the configured rate on CPU frames, then pass the CFR timestamps through."""
    # Hardware builders need a probe-validated VAAPI device since #131.
    caps = HWAccelCaps(vaapi_devices={"hevc_vaapi": "/dev/dri/renderD128"})
    worker = VideoConverter(config=VideoConfig(live_action_framerate="30"), hw_caps=caps)
    builder = getattr(worker, f"_build_{method}_command")
    cmd = builder("input.mkv", "output.mkv", ContentType.LIVE_ACTION)
    filters = cmd[cmd.index("-filter:v:0") + 1].split(",")
    assert filters[0] == "fps=fps=30"
    assert filters[-1].startswith("hwupload")
    assert cmd[cmd.index("-fps_mode") + 1] == "passthrough"
    assert "-r" not in cmd
