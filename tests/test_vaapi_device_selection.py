"""Regression tests for VAAPI render device selection."""

from unittest.mock import call, patch

import pytest

from backend.utils import hwaccel
from backend.utils.anime_detect import ContentType
from backend.utils.config import VideoConfig
from backend.workers.video import VideoConverter

_FIRST = "/dev/dri/renderD128"
_SECOND = "/dev/dri/renderD129"


def _detect(devices, supported):
    with (
        patch.object(hwaccel, "_cached_caps", None),
        patch.object(hwaccel.Path, "exists", return_value=True),
        patch.object(hwaccel.Path, "glob", return_value=devices),
        patch.object(hwaccel, "_detect_gpu_vendor", return_value="nvidia"),
        patch.object(
            hwaccel, "_ffmpeg_encoders", return_value="hevc_vaapi\nav1_vaapi\nlibx265\nlibsvtav1"
        ),
        patch.object(
            hwaccel,
            "_test_vaapi_encoder",
            side_effect=lambda encoder, device: device in supported.get(encoder, ()),
        ) as probe,
    ):
        caps = hwaccel.detect_hw_capabilities()
        assert hwaccel.detect_hw_capabilities() is caps
    return caps, probe


@pytest.mark.parametrize(
    ("devices", "supported", "expected"),
    [
        ([_FIRST], {_FIRST}, _FIRST),
        ([_SECOND], {_SECOND}, _SECOND),
        ([_FIRST, _SECOND], {_SECOND}, _SECOND),
        ([_FIRST, _SECOND], set(), None),
        ([], set(), None),
    ],
)
def test_vaapi_render_device_selection(devices, supported, expected):
    """Select a working render device or fall back to software."""
    caps, probe = _detect(devices, {"hevc_vaapi": supported})
    assert caps.vaapi_devices == ({"hevc_vaapi": expected} if expected else {})
    assert caps.vaapi_available == (expected is not None)
    assert hwaccel.resolve_encoder("hevc", "vaapi", caps) == (
        "hevc_vaapi" if expected else "libx265"
    )
    assert hwaccel.resolve_encoder("av1", "auto", caps) == "libsvtav1"
    if not devices:
        probe.assert_not_called()


def test_vaapi_probes_stop_at_first_success_per_encoder():
    """Probe in sorted order even when device enumeration returns a different order."""
    caps, probe = _detect(
        [_SECOND, _FIRST], {"hevc_vaapi": {_FIRST, _SECOND}, "av1_vaapi": {_SECOND}}
    )
    assert caps.vaapi_devices == {"hevc_vaapi": _FIRST, "av1_vaapi": _SECOND}
    assert probe.call_args_list == [
        call("hevc_vaapi", _FIRST),
        call("av1_vaapi", _FIRST),
        call("av1_vaapi", _SECOND),
    ]


@pytest.mark.parametrize(("codec", "expected"), [("hevc", _SECOND), ("av1", _FIRST)])
@pytest.mark.parametrize("mode", ["auto", "vaapi"])
def test_worker_uses_encoder_specific_device(codec, expected, mode):
    """Retain the same capabilities across encoder selection and command construction."""
    caps, _ = _detect([_FIRST, _SECOND], {"hevc_vaapi": {_SECOND}, "av1_vaapi": {_FIRST}})
    worker = VideoConverter(config=VideoConfig(codec=codec), hw_accel=mode)
    with patch("backend.workers.video.detect_hw_capabilities", return_value=caps) as detect:
        cmd = worker._build_ffmpeg_command("in.mkv", "out.mkv", ContentType.LIVE_ACTION)
        assert worker.hw_caps is caps
        detect.assert_called_once_with()
    assert cmd[cmd.index("-init_hw_device") + 1] == f"vaapi=hw:{expected}"
    assert cmd[cmd.index("-c:v:0") + 1] == f"{codec}_vaapi"


def test_worker_rejects_unvalidated_device():
    """Even injected capabilities must identify the node that passed the probe."""
    caps = hwaccel.HWAccelCaps(render_devices=[_FIRST], hevc_encoders=["hevc_vaapi"])
    worker = VideoConverter(config=VideoConfig(), hw_accel="vaapi", hw_caps=caps)
    with (
        patch("backend.workers.video.detect_hw_capabilities") as detect,
        pytest.raises(RuntimeError, match="No validated VAAPI device"),
    ):
        worker._build_ffmpeg_command("in.mkv", "out.mkv", ContentType.LIVE_ACTION)
    detect.assert_not_called()


def test_software_worker_skips_hardware_detection():
    """Software encoding should never trigger a hardware probe."""
    worker = VideoConverter(config=VideoConfig(), hw_accel="none")
    with patch("backend.workers.video.detect_hw_capabilities") as detect:
        cmd = worker._build_ffmpeg_command("in.mkv", "out.mkv", ContentType.LIVE_ACTION)
    detect.assert_not_called()
    assert "libx265" in cmd
    assert "-init_hw_device" not in cmd
