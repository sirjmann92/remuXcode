"""HDR10+ detection from per-frame side data.

HDR10+ (SMPTE ST 2094-40) is carried as per-frame SEI, which ``-show_streams``
never reports, so stream side data alone always said "not HDR10+" on real
files and the ``hdr10plus_to_hdr10`` skip guard never fired.
"""

import json
from pathlib import Path
import subprocess

import pytest

from backend.utils import ffprobe as ffprobe_mod
from backend.utils.ffprobe import FFProbe

HDR10_PLUS_FRAME = {
    "frames": [
        {
            "side_data_list": [
                {"side_data_type": "Mastering display metadata"},
                {"side_data_type": "Content light level metadata"},
                {"side_data_type": "HDR Dynamic Metadata SMPTE2094-40 (HDR10+)"},
            ]
        }
    ]
}
HDR10_FRAME = {
    "frames": [
        {
            "side_data_list": [
                {"side_data_type": "Mastering display metadata"},
                {"side_data_type": "Content light level metadata"},
            ]
        }
    ]
}


def _info(color_transfer: str):
    """Parse a realistic -show_streams result: no HDR10+ at stream level."""
    data = {
        "format": {"duration": "60.0", "size": "1000", "format_name": "matroska,webm"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "hevc",
                "pix_fmt": "yuv420p10le",
                "width": 3840,
                "height": 2160,
                "r_frame_rate": "24000/1001",
                "color_transfer": color_transfer,
                "color_primaries": "bt2020",
            }
        ],
    }
    return FFProbe()._parse_media_info(Path("/media/film.mkv"), data)


@pytest.fixture
def frame_probe(monkeypatch):
    """Stub the frame probe; records each call and returns the configured frames."""
    calls: list[list[str]] = []
    state: dict = {"frames": HDR10_PLUS_FRAME, "raise": None}

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if state["raise"]:
            raise state["raise"]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(state["frames"]), "")

    monkeypatch.setattr(ffprobe_mod.subprocess, "run", fake_run)
    state["calls"] = calls
    return state


def test_stream_level_parse_alone_misses_hdr10_plus():
    """The bug: -show_streams carries no HDR10+ side data, so the flag stays False."""
    assert _info("smpte2084").primary_video.is_hdr10_plus is False


def test_pq_video_is_flagged_from_first_frame_side_data(frame_probe):
    """A PQ stream whose first frame carries SMPTE 2094-40 is HDR10+."""
    info = FFProbe()._with_frame_hdr10_plus(Path("/media/film.mkv"), _info("smpte2084"))
    assert info.primary_video.is_hdr10_plus is True
    cmd = frame_probe["calls"][0]
    assert "-show_frames" in cmd
    assert cmd[cmd.index("-read_intervals") + 1] == "%+#1"


def test_plain_hdr10_is_not_flagged(frame_probe):
    """Static HDR10 metadata alone is not HDR10+."""
    frame_probe["frames"] = HDR10_FRAME
    info = FFProbe()._with_frame_hdr10_plus(Path("/media/film.mkv"), _info("smpte2084"))
    assert info.primary_video.is_hdr10_plus is False


@pytest.mark.parametrize("transfer", ["bt709", "arib-std-b67", ""])
def test_non_pq_video_skips_the_frame_probe(frame_probe, transfer):
    """Only PQ can carry HDR10+, so SDR and HLG files pay no extra probe."""
    info = FFProbe()._with_frame_hdr10_plus(Path("/media/film.mkv"), _info(transfer))
    assert info.primary_video.is_hdr10_plus is False
    assert frame_probe["calls"] == []


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired("ffprobe", 30), OSError("no ffprobe")]
)
def test_frame_probe_failure_leaves_the_flag_unset(frame_probe, error):
    """A failed frame probe never breaks file analysis."""
    frame_probe["raise"] = error
    info = FFProbe()._with_frame_hdr10_plus(Path("/media/film.mkv"), _info("smpte2084"))
    assert info is not None
    assert info.primary_video.is_hdr10_plus is False
