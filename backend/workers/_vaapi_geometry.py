"""Remove the alignment padding that ``hevc_vaapi`` leaves in the HEVC stream.

Mesa's radeonsi VA-API encoder (Mesa < 26.2) pads the coded picture up to the
hardware alignment but writes the SPS **without** a conformance window, so the
padding is part of the visible picture:

========== ============== ===========================
source     in the SPS     what players show
========== ============== ===========================
1920x1080  1920x1088      green band, 8 rows (bottom)
1440x1080  1472x1088      green band, bottom + right
854x480    894x480        green band, right
========== ============== ===========================

The Matroska header (and the ``hvcC`` record) still say 1920x1080, so the file
looks fine to ffprobe and is only wrong once decoded.  The upstream fix is
Mesa MR !41997 (released in 26.2.0, not backported to 25.x/26.0/26.1).

``normalize_vaapi_geometry`` repairs the *bitstream* without re-encoding:
the raw HEVC stream is extracted, the missing crop is added with FFmpeg's
``hevc_metadata`` bitstream filter and the stream is muxed back with the
original timestamps, tracks, chapters, attachments and tags.  The result only
replaces the encoder output after it passes a set of consistency gates.

Cost model: a file without the defect costs two cheap probes (``mkvmerge -J``
reads the headers, ``ffprobe`` decodes a single frame; the common case: 4K,
720p, Mesa >= 26.2).  Only a file that is really padded pays for the repair,
whose extraction and crop share one source pass (piped, no unfiltered raw
stream is written to disk). Remuxing and full packet checks still require
additional reads.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import math
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any

from backend.workers._progress import CancelledError

logger = logging.getLogger(__name__)

# Generous per-step ceiling: a 60 GB remux takes minutes of pure I/O per step.
_STEP_TIMEOUT = 4 * 3600
_POLL_SECONDS = 0.05

# Video properties mkvmerge cannot read back from a raw HEVC stream, copied
# from the encoder output (``mkvmerge -J`` name -> mkvmerge option) so players
# see the same colour signalling and HDR10 static metadata.  The mastering
# display and content light level entries matter: the in-band SEI survives the
# bitstream crop, but media servers and some players read the Matroska values.
# _verify() requires every one of these to read back unchanged.
_COLOUR_OPTIONS = (
    ("color_range", "--colour-range"),
    ("color_matrix_coefficients", "--colour-matrix-coefficients"),
    ("color_primaries", "--colour-primaries"),
    ("color_transfer_characteristics", "--colour-transfer-characteristics"),
    ("chroma_siting", "--chroma-siting"),
    ("chromaticity_coordinates", "--chromaticity-coordinates"),
    ("white_color_coordinates", "--white-colour-coordinates"),
    ("max_luminance", "--max-luminance"),
    ("min_luminance", "--min-luminance"),
    ("max_content_light", "--max-content-light"),
    ("max_frame_light", "--max-frame-light"),
)


class VaapiGeometryError(Exception):
    """The padding could not be removed (or the result could not be verified)."""


def compute_crop(
    coded: tuple[int, int],
    existing: tuple[int, int, int, int],
    container: tuple[int, int],
) -> tuple[int, int] | None:
    """Return the ``(crop_right, crop_bottom)`` to set, in luma samples, or None if consistent.

    ``coded`` is the picture size in the SPS and ``existing`` the conformance
    window already there as ``(left, right, top, bottom)`` (the driver may keep
    a small window written by the application, e.g. 854 -> 896 coded with 2
    columns cropped).  ``container`` is the Matroska ``PixelWidth``/``PixelHeight``.
    The result is the *total* window: ``hevc_metadata`` replaces, not adds to,
    the existing offsets.  The driver only ever pads, so a decoded picture
    smaller than the container, an odd difference (4:2:0 crops come in chroma
    units of 2) or an existing left/top crop is not something this module
    understands and is rejected.
    """
    left, right, top, bottom = existing
    decoded = (coded[0] - left - right, coded[1] - top - bottom)
    if decoded == container:
        return None
    crop_right = coded[0] - container[0]
    crop_bottom = coded[1] - container[1]
    if (
        left
        or top
        or decoded[0] < container[0]
        or decoded[1] < container[1]
        or crop_right % 2
        or crop_bottom % 2
    ):
        raise VaapiGeometryError(
            f"unexpected geometry: coded {coded[0]}x{coded[1]} (crop {existing}) vs "
            f"container {container[0]}x{container[1]}"
        )
    return crop_right, crop_bottom


def _run(
    cmd: list[str],
    cancel_event: threading.Event | None,
    timeout: float = _STEP_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    """Run *cmd*, killing it promptly (and raising ``CancelledError``) when *cancel_event* is set."""
    deadline = timeout
    try:
        proc = subprocess.Popen(  # noqa: S603
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
    except OSError as exc:
        raise VaapiGeometryError(f"cannot run {cmd[0]}: {exc}") from exc
    with proc:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                proc.kill()
                proc.communicate()
                raise CancelledError("Job cancelled by user")
            try:
                out, err = proc.communicate(timeout=1)
                return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                deadline -= 1
                if deadline <= 0:
                    proc.kill()
                    proc.communicate()
                    raise VaapiGeometryError(f"{cmd[0]} timed out") from None


def _step(
    label: str, proc: subprocess.CompletedProcess[str], ok_codes: tuple[int, ...] = (0,)
) -> None:
    if proc.returncode not in ok_codes:
        detail = (proc.stderr or proc.stdout).strip()[-300:]
        raise VaapiGeometryError(f"{label} failed: {detail}")


def _mkv_info(path: Path, cancel_event: threading.Event | None) -> dict[str, Any]:
    proc = _run(["mkvmerge", "-J", str(path)], cancel_event, 600)
    _step("mkvmerge -J", proc, (0, 1))
    try:
        info: dict[str, Any] = json.loads(proc.stdout)
    except ValueError as exc:
        raise VaapiGeometryError("mkvmerge -J returned invalid JSON") from exc
    return info


def _frame_geometry(
    path: Path, cancel_event: threading.Event | None
) -> tuple[tuple[int, int], tuple[int, int, int, int]]:
    """Return ``(coded_size, (crop_left, crop_right, crop_top, crop_bottom))`` of the first frame.

    Only one frame is decoded, with cropping switched off so the SPS picture
    size and conformance window are reported as written.  ffprobe's *stream*
    size is deliberately not used: it may come from the ``hvcC`` record, which
    is not necessarily what the in-band SPS says.
    """
    proc = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-apply_cropping",
            "0",
            "-select_streams",
            "v:0",
            "-read_intervals",
            "%+#1",
            "-show_entries",
            "frame=width,height,crop_left,crop_right,crop_top,crop_bottom",
            "-of",
            "json",
            str(path),
        ],
        cancel_event,
        600,
    )
    _step("ffprobe", proc)
    try:
        frame = json.loads(proc.stdout)["frames"][0]
        crops = tuple(
            int(frame.get(k, 0)) for k in ("crop_left", "crop_right", "crop_top", "crop_bottom")
        )
        return (int(frame["width"]), int(frame["height"])), (crops[0], crops[1], crops[2], crops[3])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise VaapiGeometryError("cannot read the decoded frame size") from exc


def _decoded_size(path: Path, cancel_event: threading.Event | None) -> tuple[int, int]:
    """Return the size a player shows: the coded picture minus its conformance window."""
    (width, height), (left, right, top, bottom) = _frame_geometry(path, cancel_event)
    return width - left - right, height - top - bottom


def _video_packets(path: Path, cancel_event: threading.Event | None) -> str:
    proc = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=pts,dts,flags",
            "-of",
            "csv=p=0",
            str(path),
        ],
        cancel_event,
    )
    _step("ffprobe packet listing", proc)
    return proc.stdout


def _track_signature(track: dict[str, Any]) -> tuple[Any, ...]:
    props = track.get("properties", {})
    return (
        track.get("type"),
        track.get("codec"),
        props.get("language"),
        props.get("track_name"),
        props.get("default_track"),
        props.get("forced_track"),
    )


def _stop(*procs: subprocess.Popen[bytes]) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def _extract_and_crop(
    mkv: Path,
    track_id: str,
    work: Path,
    crop: tuple[int, int],
    cancel_event: threading.Event | None,
) -> tuple[Path, Path]:
    """Extract the video stream and its timestamps, adding the crop on the fly.

    ``mkvextract`` writes the raw HEVC stream into a pipe that ``ffmpeg``
    reads through ``hevc_metadata`` into ``fixed.hevc``: the stream is read
    and written once and no raw copy is stored.  Timestamps are extracted in
    the same ``mkvextract`` run, so the source is scanned a single time.
    """
    fixed, stamps = work / "fixed.hevc", work / "ts.txt"
    crop_right, crop_bottom = crop
    extractor = None
    with (
        (work / "mkvextract.log").open("wb") as ex_log,
        (work / "ffmpeg.log").open("wb") as ff_log,
    ):
        try:
            # mkvextract opens its output read/write. With a named FIFO it can
            # finish a short stream before FFmpeg opens the reader, losing all
            # data and leaving FFmpeg waiting for another writer. Keep the read
            # end open from the start and close both parent copies after spawn.
            reader, writer = os.pipe()
            with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb"):
                extractor = subprocess.Popen(  # noqa: S603
                    [
                        "mkvextract",
                        str(mkv),
                        "tracks",
                        f"{track_id}:/dev/fd/{writer}",
                        "timestamps_v2",
                        f"{track_id}:{stamps}",
                    ],  # fmt: skip
                    pass_fds=(writer,),
                    stdout=ex_log,
                    stderr=subprocess.STDOUT,
                )
                cropper = subprocess.Popen(  # noqa: S603
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-nostdin",
                        "-y",
                        "-f",
                        "hevc",
                        "-i",
                        "pipe:0",
                        "-c",
                        "copy",
                        "-bsf:v",
                        f"hevc_metadata=crop_right={crop_right}:crop_bottom={crop_bottom}",
                        "-f",
                        "hevc",
                        str(fixed),
                    ],  # fmt: skip
                    stdin=source,
                    stdout=subprocess.DEVNULL,
                    stderr=ff_log,
                )
        except OSError as exc:
            if extractor is not None:
                _stop(extractor)
            raise VaapiGeometryError(f"cannot start extraction: {exc}") from exc

        started = time.monotonic()
        extract_rc = crop_rc = None
        try:
            while True:
                extract_rc, crop_rc = extractor.poll(), cropper.poll()
                if extract_rc is not None and crop_rc is not None:
                    break
                if cancel_event is not None and cancel_event.is_set():
                    raise CancelledError("Job cancelled by user")
                # If one side fails the other would block forever on the pipe.
                if extract_rc not in (None, 0, 1) or crop_rc not in (None, 0):
                    break
                if time.monotonic() - started > _STEP_TIMEOUT:
                    raise VaapiGeometryError("extraction timed out")
                time.sleep(_POLL_SECONDS)
        finally:
            _stop(extractor, cropper)

    ex_out = (work / "mkvextract.log").read_text(errors="replace").strip()
    ff_out = (work / "ffmpeg.log").read_text(errors="replace").strip()
    # Judge by the codes seen when the loop ended, before the other side was killed.
    if extract_rc not in (0, 1) and crop_rc in (None, 0):
        raise VaapiGeometryError(f"mkvextract failed: {ex_out[-300:]}")
    if crop_rc != 0 or ff_out:
        raise VaapiGeometryError(f"hevc_metadata failed: {ff_out[-300:]}")
    if extract_rc not in (0, 1):
        raise VaapiGeometryError(f"mkvextract failed: {ex_out[-300:]}")
    return fixed, stamps


def normalize_vaapi_geometry(
    mkv: Path,
    work_dir: Path,
    *,
    cancel_event: threading.Event | None = None,
    log_cb: Callable[[str, str, str], None] | None = None,
) -> bool:
    """Make the coded picture size of *mkv* equal to its Matroska size, without re-encoding.

    Returns True when the file was rewritten, False when it was already
    consistent (this costs two cheap probes and nothing else).  On any failure a
    :class:`VaapiGeometryError` is raised and *mkv* is left untouched; the
    file is only replaced (atomically, it lives in the same directory tree as
    *work_dir*) after every gate has passed.
    """

    def _log(message: str) -> None:
        logger.info("%s: %s", mkv.name, message)
        if log_cb:
            log_cb("app", "info", message)

    src = _mkv_info(mkv, cancel_event)
    videos = [t for t in src.get("tracks", []) if t.get("type") == "video"]
    if len(videos) != 1:
        raise VaapiGeometryError(f"expected one video track, found {len(videos)}")
    video = videos[0]
    vprops = video.get("properties", {})
    try:
        pixel_w, pixel_h = (int(v) for v in str(vprops["pixel_dimensions"]).split("x"))
    except (KeyError, ValueError) as exc:
        raise VaapiGeometryError("video track has no usable pixel_dimensions") from exc

    coded, existing = _frame_geometry(mkv, cancel_event)
    crop = compute_crop(coded, existing, (pixel_w, pixel_h))
    if crop is None:
        return False  # fast path: nothing was padded, nothing else is touched
    _log(
        f"VA-API padding detected (coded {coded[0]}x{coded[1]}, "
        f"existing crop right={existing[1]} bottom={existing[3]}, target {pixel_w}x{pixel_h}); "
        f"setting total crop right={crop[0]} bottom={crop[1]}, no re-encode"
    )

    work = work_dir / "vaapi-geometry"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    out = work / "out.mkv"
    try:
        fixed, stamps = _extract_and_crop(mkv, str(video["id"]), work, crop, cancel_event)

        cmd = ["mkvmerge", "-o", str(out)]
        language = vprops.get("language_ietf") or vprops.get("language")
        if language:
            cmd += ["--language", f"0:{language}"]
        if vprops.get("track_name"):
            cmd += ["--track-name", f"0:{vprops['track_name']}"]
        cmd += [
            "--default-track-flag",
            f"0:{int(bool(vprops.get('default_track', True)))}",
            "--forced-display-flag",
            f"0:{int(bool(vprops.get('forced_track', False)))}",
        ]
        for key, option in _COLOUR_OPTIONS:
            if key in vprops:
                cmd += [option, f"0:{vprops[key]}"]
        # Original timestamps (not a re-derived constant frame rate) and every
        # non-video track, chapter, attachment and tag come from the encoder output.
        cmd += ["--timestamps", f"0:{stamps}", str(fixed), "-D", str(mkv)]
        _step("mkvmerge", _run(cmd, cancel_event), ok_codes=(0, 1))
        fixed.unlink()
        if vprops.get("default_duration"):
            # mkvmerge rounds the default duration of a timestamped raw stream.
            _step(
                "mkvpropedit",
                _run(
                    [
                        "mkvpropedit",
                        str(out),
                        "--edit",
                        "track:v1",
                        "--set",
                        f"default-duration={vprops['default_duration']}",
                    ],
                    cancel_event,
                    600,
                ),
            )

        _verify(src, mkv, out, (pixel_w, pixel_h), cancel_event)
        out.replace(mkv)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    _log("VA-API padding removed (bitstream crop, no re-encode)")
    return True


def _same_value(a: Any, b: Any) -> bool:
    """Equal, or numerically equal to float32 precision.

    Matroska stores luminance and chromaticity as floats: ffmpeg writes 64-bit
    (0.005) where mkvmerge writes 32-bit (0.004999999888), so an exact compare
    would reject every HDR repair.  Coordinates are comma-separated lists.
    """
    if a == b:
        return True
    if a is None or b is None:
        return False
    try:
        xs = [float(v) for v in str(a).split(",")]
        ys = [float(v) for v in str(b).split(",")]
    except ValueError:
        return False
    return len(xs) == len(ys) and all(
        math.isclose(x, y, rel_tol=1e-6, abs_tol=1e-9) for x, y in zip(xs, ys, strict=True)
    )


def _verify(
    src: dict[str, Any],
    src_path: Path,
    out_path: Path,
    pixel_size: tuple[int, int],
    cancel_event: threading.Event | None,
) -> None:
    """Raise unless *out_path* is the same media as *src_path* with the padding removed."""
    new = _mkv_info(out_path, cancel_event)
    new_videos = [t for t in new.get("tracks", []) if t.get("type") == "video"]
    new_props = new_videos[0].get("properties", {}) if new_videos else {}
    expected = "{}x{}".format(*pixel_size)
    actual = new_props.get("pixel_dimensions")
    if actual != expected:
        raise VaapiGeometryError(
            f"fixed file has the wrong pixel dimensions (expected {expected}, got {actual})"
        )
    if [_track_signature(t) for t in new.get("tracks", [])] != [
        _track_signature(t) for t in src.get("tracks", [])
    ]:
        raise VaapiGeometryError("track layout or flags changed")
    src_videos = [t for t in src.get("tracks", []) if t.get("type") == "video"]
    src_props = src_videos[0].get("properties", {}) if src_videos else {}
    lost = [
        key for key, _ in _COLOUR_OPTIONS if not _same_value(src_props.get(key), new_props.get(key))
    ]
    if lost:
        raise VaapiGeometryError(f"colour/HDR metadata changed: {', '.join(lost)}")
    for key in ("attachments", "chapters", "global_tags"):
        if len(new.get(key, [])) != len(src.get(key, [])):
            raise VaapiGeometryError(f"{key} changed")
    if _decoded_size(out_path, cancel_event) != pixel_size:
        raise VaapiGeometryError("decoded size still differs after the fix")
    # Both listings are independent full reads: run them side by side.
    with ThreadPoolExecutor(max_workers=2) as pool:
        before = pool.submit(_video_packets, src_path, cancel_event)
        after = pool.submit(_video_packets, out_path, cancel_event)
        if before.result() != after.result():
            raise VaapiGeometryError("video packet timestamps/flags changed")
