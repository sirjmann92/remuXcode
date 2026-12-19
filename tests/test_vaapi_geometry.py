"""Tests for removing the hevc_vaapi alignment padding (backend/workers/_vaapi_geometry.py)."""

import json
from pathlib import Path
import shutil
import subprocess
import threading
from unittest.mock import MagicMock, patch

import pytest

from backend.workers import _vaapi_geometry as geom
from backend.workers._progress import CancelledError

# ---------------------------------------------------------------------------
# compute_crop
# ---------------------------------------------------------------------------


_NO_CROP = (0, 0, 0, 0)


@pytest.mark.parametrize(
    ("coded", "existing", "container", "expected"),
    [
        ((1920, 816), (0, 0, 0, 4), (1920, 804), (0, 12)),  # 812 visible, 4 already cropped
        ((1920, 1088), _NO_CROP, (1920, 1080), (0, 8)),  # typical 1080p
        ((1472, 1088), _NO_CROP, (1440, 1080), (32, 8)),  # 4:3 1080p: right and bottom
        ((896, 480), (0, 2, 0, 0), (854, 480), (42, 0)),  # driver kept a 2-column window
        ((1600, 912), (0, 0, 0, 4), (1600, 900), (0, 12)),  # kept a 4-row window
        ((1920, 1080), _NO_CROP, (1920, 1080), None),  # already consistent
        ((1472, 1088), (0, 32, 0, 8), (1440, 1080), None),  # already repaired
        ((3840, 2160), _NO_CROP, (3840, 2160), None),  # 4K is not padded by the driver
    ],
)
def test_compute_crop(coded, existing, container, expected):
    """The result is the total window; consistent pictures need no fix."""
    assert geom.compute_crop(coded, existing, container) == expected


@pytest.mark.parametrize(
    ("coded", "existing", "container"),
    [
        ((1900, 1080), _NO_CROP, (1920, 1080)),  # smaller than the container: not padding
        ((1920, 1079), _NO_CROP, (1920, 1080)),
        ((1921, 1080), _NO_CROP, (1920, 1080)),  # odd crop is impossible in 4:2:0
        ((1920, 1083), _NO_CROP, (1920, 1080)),
        ((1920, 1088), (0, 0, 0, 12), (1920, 1080)),  # existing crop larger than needed
        ((1920, 1088), (8, 0, 0, 0), (1920, 1080)),  # left/top crop: not driver padding
    ],
)
def test_compute_crop_rejects_what_it_does_not_understand(coded, existing, container):
    """Anything that is not plain even padding must fail instead of being "fixed"."""
    with pytest.raises(geom.VaapiGeometryError):
        geom.compute_crop(coded, existing, container)


# ---------------------------------------------------------------------------
# normalize_vaapi_geometry: control flow (no external tools)
# ---------------------------------------------------------------------------

_INFO = {
    "tracks": [
        {"id": 0, "type": "video", "codec": "HEVC", "properties": {"pixel_dimensions": "1920x1080"}}
    ]
}


def test_consistent_file_costs_two_probes_and_nothing_else(tmp_path):
    """No padding -> mkvmerge -J + one-frame ffprobe; no work dir, file untouched."""
    mkv = tmp_path / "a.mkv"
    mkv.write_bytes(b"x")
    before = mkv.stat().st_mtime_ns
    probes = [
        subprocess.CompletedProcess([], 0, json.dumps(_INFO), ""),
        subprocess.CompletedProcess([], 0, '{"frames":[{"width":1920,"height":1080}]}', ""),
    ]
    with patch.object(geom, "_run", side_effect=probes) as run:
        assert geom.normalize_vaapi_geometry(mkv, tmp_path) is False
    assert [c.args[0][0] for c in run.call_args_list] == ["mkvmerge", "ffprobe"]
    assert mkv.read_bytes() == b"x"
    assert mkv.stat().st_mtime_ns == before
    assert list(tmp_path.iterdir()) == [mkv]


def test_multiple_video_tracks_are_rejected(tmp_path):
    """Only a single video track is supported; anything else fails closed."""
    info = {"tracks": _INFO["tracks"] * 2}
    with (
        patch.object(geom, "_frame_geometry", return_value=((1920, 1088), (0, 0, 0, 0))),
        patch.object(geom, "_mkv_info", return_value=info),
        pytest.raises(geom.VaapiGeometryError, match="one video track"),
    ):
        geom.normalize_vaapi_geometry(tmp_path / "a.mkv", tmp_path)


def test_failed_step_leaves_original_and_cleans_up(tmp_path):
    """A failing tool aborts with the original untouched and no work files left."""
    mkv = tmp_path / "a.mkv"
    mkv.write_bytes(b"original")
    with (
        patch.object(geom, "_frame_geometry", return_value=((1920, 1088), (0, 0, 0, 0))),
        patch.object(geom, "_mkv_info", return_value=_INFO),
        patch.object(
            geom,
            "_extract_and_crop",
            side_effect=geom.VaapiGeometryError("mkvextract failed: boom"),
        ),
        pytest.raises(geom.VaapiGeometryError, match="mkvextract failed"),
    ):
        geom.normalize_vaapi_geometry(mkv, tmp_path)
    assert mkv.read_bytes() == b"original"
    assert not (tmp_path / "vaapi-geometry").exists()


def test_missing_tool_is_a_geometry_error():
    """A missing binary must surface as VaapiGeometryError, not a bare FileNotFoundError."""
    with pytest.raises(geom.VaapiGeometryError, match="cannot run"):
        geom._run(["definitely-not-a-real-binary-xyz"], None)


def test_cancel_kills_the_subprocess():
    """A set cancel event stops the running tool and raises the shared CancelledError."""
    event = threading.Event()
    event.set()
    with pytest.raises(CancelledError):
        geom._run(["sleep", "30"], event)


# ---------------------------------------------------------------------------
# normalize_vaapi_geometry: real tools (reproduces the driver's output)
# ---------------------------------------------------------------------------


def _have_tools() -> bool:
    """True when the real binaries (and an HEVC encoder to build a fixture) are available."""
    if not all(
        shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge", "mkvextract", "mkvpropedit")
    ):
        return False
    encoders = subprocess.run(  # noqa: S603
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, check=False
    ).stdout
    return "libx265" in encoders


_HAVE_TOOLS = _have_tools()


def _run_ok(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, capture_output=True)  # noqa: S603


def _padded_mkv(
    tmp_path: Path, coded: str, declared: tuple[int, int], video_opts: tuple[str, ...] = ()
) -> Path:
    """Build what hevc_vaapi writes: a *coded*-sized SPS inside a *declared*-sized Matroska file.

    *video_opts* are extra mkvmerge options for the video track (e.g. HDR10 metadata).
    """
    raw = tmp_path / "raw.hevc"
    audio = tmp_path / "a.mka"
    src = tmp_path / "padded.mkv"
    _run_ok(
        [
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={coded}:rate=24",
            "-frames:v", "24", "-c:v", "libx265", "-preset", "ultrafast",
            "-x265-params", "log-level=none", "-f", "hevc", str(raw),
        ]
    )  # fmt: skip
    _run_ok(
        [
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=duration=1",
            "-c:a", "aac", "-metadata:s:a:0", "language=eng", str(audio),
        ]
    )  # fmt: skip
    _run_ok(["mkvmerge", "-o", str(src), "--language", "0:jpn", *video_opts, str(raw), str(audio)])
    _run_ok(
        [
            "mkvpropedit", str(src), "--edit", "track:v1",
            "--set", f"pixel-width={declared[0]}", "--set", f"pixel-height={declared[1]}",
        ]
    )  # fmt: skip
    return src


def _probe(path: Path, entries: str) -> str:
    proc = subprocess.run(  # noqa: S603
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
            "-show_entries", entries, "-of", "csv=p=0", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )  # fmt: skip
    return proc.stdout.strip().splitlines()[0].rstrip(",")


@pytest.mark.skipif(not _HAVE_TOOLS, reason="needs ffmpeg (libx265) and mkvtoolnix")
@pytest.mark.parametrize(
    ("coded", "declared"),
    [
        ("1472x1088", (1440, 1080)),  # right + bottom padding (4:3 1080p)
        ("1920x1088", (1920, 1080)),  # bottom only (1080p)
        ("894x480", (854, 480)),  # right only
    ],
)
def test_padding_is_removed_without_reencoding(tmp_path, coded, declared):
    """End to end: decoded size becomes the container size; tracks and timing are unchanged."""
    mkv = _padded_mkv(tmp_path, coded, declared)
    want = f"{declared[0]},{declared[1]}"
    assert _probe(mkv, "frame=width,height") == coded.replace("x", ",")  # the defect

    def frame_hashes():
        proc = subprocess.run(  # noqa: S603
            [
                "ffmpeg", "-v", "error", "-i", str(mkv), "-map", "0:v:0",
                "-vf", f"crop={declared[0]}:{declared[1]}:0:0", "-f", "framemd5", "-",
            ],
            check=True, capture_output=True, text=True,
        )  # fmt: skip
        return [line for line in proc.stdout.splitlines() if not line.startswith("#")]

    before_hashes = frame_hashes()
    assert geom.normalize_vaapi_geometry(mkv, tmp_path) is True
    assert frame_hashes() == before_hashes  # all visible pixels, every fixture frame

    assert _probe(mkv, "frame=width,height") == want
    assert _probe(mkv, "stream=width,height") == want
    info = geom._mkv_info(mkv, None)
    assert [t["type"] for t in info["tracks"]] == ["video", "audio"]
    assert info["tracks"][0]["properties"]["language"] == "jpn"
    assert info["tracks"][1]["properties"]["language"] == "eng"
    assert list(tmp_path.glob("vaapi-geometry")) == []
    # Idempotent and cheap the second time: a repaired file is detected as consistent.
    assert geom.normalize_vaapi_geometry(mkv, tmp_path) is False


@pytest.mark.skipif(not _HAVE_TOOLS, reason="needs ffmpeg and mkvtoolnix")
def test_partial_bottom_crop_on_short_vaapi_stream(tmp_path, monkeypatch):
    """Repair a real partial window even if extraction finishes before FFmpeg starts."""
    # Eight synthetic blue frames encoded on radeonsi (Mesa 25.0.7) with
    # hevc_vaapi, P010 and CQP 21. The container and hvcC say 1920x804,
    # but the in-band SPS codes 816 rows with four already cropped.
    mkv = tmp_path / "short.mkv"
    shutil.copyfile(Path(__file__).parent / "fixtures" / "vaapi_1920x804.mkv", mkv)
    assert _probe(mkv, "stream=width,height") == "1920,804"
    assert _probe(mkv, "frame=width,height") == "1920,812"
    assert geom._frame_geometry(mkv, None) == ((1920, 816), (0, 0, 0, 4))

    real_popen = subprocess.Popen

    def finish_extraction_first(cmd, **kwargs):
        proc = real_popen(cmd, **kwargs)
        if cmd[0] == "mkvextract":
            # The entire elementary stream fits in a pipe buffer.
            assert proc.wait(timeout=5) == 0
        return proc

    monkeypatch.setattr(geom, "_STEP_TIMEOUT", 3)
    with patch.object(geom.subprocess, "Popen", side_effect=finish_extraction_first):
        assert geom.normalize_vaapi_geometry(mkv, tmp_path) is True

    assert _probe(mkv, "frame=width,height") == "1920,804"
    assert geom._frame_geometry(mkv, None) == ((1920, 816), (0, 0, 0, 12))
    assert geom.normalize_vaapi_geometry(mkv, tmp_path) is False


@pytest.mark.skipif(not _HAVE_TOOLS, reason="needs ffmpeg (libx265) and mkvtoolnix")
def test_cancelled_repair_leaves_the_original_untouched(tmp_path):
    """A cancel set before the repair starts stops it without touching the file."""
    mkv = _padded_mkv(tmp_path, "1920x1088", (1920, 1080))
    before = mkv.read_bytes()
    event = threading.Event()
    event.set()
    with pytest.raises(CancelledError):
        geom.normalize_vaapi_geometry(mkv, tmp_path, cancel_event=event)
    assert mkv.read_bytes() == before
    assert list(tmp_path.glob("vaapi-geometry")) == []


@pytest.mark.skipif(not _HAVE_TOOLS, reason="needs ffmpeg (libx265) and mkvtoolnix")
def test_failure_during_the_pipeline_leaves_the_original_untouched(tmp_path):
    """If the crop step breaks mid-way (here: ffmpeg cannot start), nothing is replaced."""
    mkv = _padded_mkv(tmp_path, "1920x1088", (1920, 1080))
    before = mkv.read_bytes()
    real_popen = subprocess.Popen

    def broken(cmd, *args, **kwargs):
        if cmd[0] == "ffmpeg":
            cmd = ["ffmpeg", "-definitely-not-an-option"]
        return real_popen(cmd, *args, **kwargs)

    with (
        patch.object(geom.subprocess, "Popen", side_effect=broken),
        pytest.raises(geom.VaapiGeometryError, match="hevc_metadata failed"),
    ):
        geom.normalize_vaapi_geometry(mkv, tmp_path)
    assert mkv.read_bytes() == before
    assert list(tmp_path.glob("vaapi-geometry")) == []


@pytest.mark.parametrize("missing", ["mkvextract", "ffmpeg"])
def test_pipeline_spawn_failure_reaps_started_child(tmp_path, missing):
    """A spawn failure never leaves an extractor blocked on its pipe."""
    child = MagicMock()
    child.poll.return_value = None

    def spawn(cmd, **kwargs):
        if cmd[0] == missing:
            raise FileNotFoundError(missing)
        return child

    with (
        patch.object(geom.subprocess, "Popen", side_effect=spawn),
        pytest.raises(geom.VaapiGeometryError, match="cannot start extraction"),
    ):
        geom._extract_and_crop(tmp_path / "a.mkv", "0", tmp_path, (0, 8), None)
    if missing == "ffmpeg":
        child.kill.assert_called_once()
        child.wait.assert_called_once()
    else:
        child.kill.assert_not_called()


@pytest.mark.skipif(not _HAVE_TOOLS, reason="needs ffmpeg (libx265) and mkvtoolnix")
def test_verification_failure_never_replaces_output(tmp_path):
    """Even a fully remuxed file is discarded if the final validation fails."""
    mkv = _padded_mkv(tmp_path, "1920x1088", (1920, 1080))
    before, stat = mkv.read_bytes(), mkv.stat()
    with (
        patch.object(geom, "_verify", side_effect=geom.VaapiGeometryError("gate failed")),
        pytest.raises(geom.VaapiGeometryError, match="gate failed"),
    ):
        geom.normalize_vaapi_geometry(mkv, tmp_path)
    assert mkv.read_bytes() == before
    assert (mkv.stat().st_ino, mkv.stat().st_mtime_ns) == (stat.st_ino, stat.st_mtime_ns)
    assert not (tmp_path / "vaapi-geometry").exists()


@pytest.mark.skipif(not _HAVE_TOOLS, reason="needs ffmpeg (libx265) and mkvtoolnix")
def test_real_consistent_file_has_no_repair_or_full_packet_scan(tmp_path):
    """A healthy file keeps its bytes, inode and mtime and only pays two probes."""
    mkv = _padded_mkv(tmp_path, "1280x720", (1280, 720))
    before, stat = mkv.read_bytes(), mkv.stat()
    with (
        patch.object(geom, "_run", wraps=geom._run) as run,
        patch.object(geom, "_extract_and_crop") as extract,
        patch.object(geom, "_verify") as verify,
        patch.object(geom, "_video_packets") as packets,
    ):
        assert geom.normalize_vaapi_geometry(mkv, tmp_path) is False
    assert [c.args[0][0] for c in run.call_args_list] == ["mkvmerge", "ffprobe"]
    extract.assert_not_called()
    verify.assert_not_called()
    packets.assert_not_called()
    assert mkv.read_bytes() == before
    assert (mkv.stat().st_ino, mkv.stat().st_mtime_ns) == (stat.st_ino, stat.st_mtime_ns)
    assert not (tmp_path / "vaapi-geometry").exists()


@pytest.mark.parametrize("error", [geom.VaapiGeometryError("gate failed"), OSError("disk error")])
def test_converter_failure_preserves_source_and_never_publishes(tmp_path, error):
    """The real convert() error path fails the job before safe_replace can run."""
    from backend.utils.anime_detect import ContentType
    from backend.utils.config import VideoConfig
    from backend.utils.ffprobe import FFProbe
    from backend.workers import video as video_module

    fixture = Path(__file__).parent / "fixtures" / "tiny_with_subtitle.mkv"
    info = FFProbe().get_file_info(str(fixture))
    assert info is not None
    source = tmp_path / "source.mkv"
    source.write_bytes(b"original library file")
    probe = MagicMock(spec=FFProbe)
    probe.get_file_info.return_value = info
    converter = video_module.VideoConverter(config=VideoConfig(), ffprobe=probe)

    def fake_encode(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"encoded output")
        return 0, ""

    with (
        patch.object(video_module, "resolve_encoder", return_value="hevc_vaapi"),
        patch.object(converter, "get_volume_root", return_value=str(tmp_path)),
        patch.object(converter, "_build_ffmpeg_command", side_effect=lambda *a, **k: [a[1]]),
        patch.object(video_module, "run_ffmpeg_with_progress", side_effect=fake_encode),
        patch.object(video_module, "normalize_vaapi_geometry", side_effect=error) as normalize,
        patch.object(video_module, "safe_replace") as publish,
    ):
        result = converter.convert(
            str(source),
            job_id="fail-safe",
            force_content_type=ContentType.LIVE_ACTION,
            encode_options={"force_encode": True},
        )
    normalize.assert_called_once()
    publish.assert_not_called()
    assert not result.success
    assert "gate failed" in result.error or "disk error" in result.error
    assert source.read_bytes() == b"original library file"
    assert not (tmp_path / ".remuxcode-temp-fail-safe").exists()


# HDR10 static metadata as the app's hevc_vaapi output carries it in the
# Matroska header (values from a real encode).
_HDR10_OPTS = (
    "--colour-matrix-coefficients", "0:9",
    "--colour-primaries", "0:9",
    "--colour-transfer-characteristics", "0:16",
    "--chromaticity-coordinates", "0:0.68,0.32,0.265,0.69,0.15,0.06",
    "--white-colour-coordinates", "0:0.3127,0.329",
    "--max-luminance", "0:4000",
    "--min-luminance", "0:0.005",
    "--max-content-light", "0:1353",
    "--max-frame-light", "0:135",
)  # fmt: skip
_HDR10_KEYS = (
    "chromaticity_coordinates",
    "white_color_coordinates",
    "max_luminance",
    "min_luminance",
    "max_content_light",
    "max_frame_light",
    "color_primaries",
    "color_transfer_characteristics",
    "color_matrix_coefficients",
)


def _video_props(path: Path) -> dict:
    proc = subprocess.run(  # noqa: S603
        ["mkvmerge", "-J", str(path)], check=True, capture_output=True, text=True
    )
    track = next(t for t in json.loads(proc.stdout)["tracks"] if t["type"] == "video")
    return track["properties"]


@pytest.mark.skipif(not _HAVE_TOOLS, reason="needs ffmpeg (libx265) and mkvtoolnix")
def test_repair_keeps_hdr10_container_metadata(tmp_path):
    """Mastering display and MaxCLL/MaxFALL in the Matroska header survive the remux."""
    mkv = _padded_mkv(tmp_path, "1920x1088", (1920, 1080), _HDR10_OPTS)
    before = _video_props(mkv)
    assert all(key in before for key in _HDR10_KEYS)  # the fixture really carries them

    assert geom.normalize_vaapi_geometry(mkv, tmp_path) is True

    after = _video_props(mkv)
    assert {k: after.get(k) for k in _HDR10_KEYS} == {k: before[k] for k in _HDR10_KEYS}
    assert _probe(mkv, "frame=width,height") == "1920,1080"


def test_verify_reports_wrong_pixel_dimensions(tmp_path):
    """Report the expected and actual sizes if the remux still contains padding."""
    wrong = {"tracks": [{"type": "video", "properties": {"pixel_dimensions": "1920x808"}}]}
    with (
        patch.object(geom, "_mkv_info", return_value=wrong),
        pytest.raises(geom.VaapiGeometryError, match="expected 1920x804, got 1920x808"),
    ):
        geom._verify({}, tmp_path / "a.mkv", tmp_path / "b.mkv", (1920, 804), None)


def test_verify_rejects_lost_hdr10_metadata(tmp_path):
    """A remux that drops container HDR metadata never replaces the encoder output."""
    hdr = {"pixel_dimensions": "1920x1080", "max_luminance": 4000.0, "max_content_light": 1353}
    src = {"tracks": [{"id": 0, "type": "video", "codec": "HEVC", "properties": hdr}]}
    lost = {
        "tracks": [
            {
                "id": 0,
                "type": "video",
                "codec": "HEVC",
                "properties": {"pixel_dimensions": "1920x1080", "max_luminance": 4000.0},
            }
        ]
    }
    with (
        patch.object(geom, "_mkv_info", return_value=lost),
        patch.object(geom, "_decoded_size") as decoded,
        pytest.raises(geom.VaapiGeometryError, match="max_content_light"),
    ):
        geom._verify(src, tmp_path / "a.mkv", tmp_path / "b.mkv", (1920, 1080), None)
    decoded.assert_not_called()  # fails before any further probing


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        (0.005, 0.004999999888241291, True),  # ffmpeg float64 vs mkvmerge float32 (real file)
        ("0.68,0.32,0.265,0.69,0.15,0.06", "0.68,0.32,0.265,0.69,0.15,0.06", True),
        ("0.3127,0.329", "0.312699991,0.328999996", True),
        (4000.0, 4000, True),
        (None, None, True),
        (0.005, 0.0055, False),  # a real change
        (1353, 1000, False),
        ("0.3127,0.329", "0.3127", False),
        (0.005, None, False),  # dropped
        ("1,1", "1,2", False),
    ],
)
def test_hdr_values_compare_at_float32_precision(a, b, same):
    """The metadata gate tolerates float32 storage but not a changed or missing value."""
    assert geom._same_value(a, b) is same
