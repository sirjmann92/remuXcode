"""Dolby Vision retention for VA-API encodes (Profile 8 sources only).

``hevc_vaapi`` cannot carry per-frame Dolby Vision RPUs, so the software x265
path (``-dolbyvision 1``) is not an option on a hardware encoder.  Instead the
job is split into explicit, verifiable stages, all inside the job temp dir:

1. Extract one RPU per frame from the source        (``ffmpeg | dovi_tool extract-rpu``)
2. Encode the video only to raw HEVC on the GPU      (``hevc_vaapi``, caller-built command)
3. Check ``#RPUs == #encoded frames`` before injecting
4. Re-inject the RPUs                                (``dovi_tool inject-rpu``)
5. Mux with the original audio/subtitles/chapters    (``mkvmerge``)
6. Verify the muxed file, including a byte-exact RPU round trip

Only a file that passed every check is handed back to the caller, which then
runs the normal ``safe_replace``.  Any failure raises ``DVVaapiError`` and the
original file is never touched.

``ffmpeg -c copy`` is deliberately not used for the final mux: it keeps the RPU
NAL units in the stream but writes no ``dvcC`` configuration record, so players
do not enable Dolby Vision.  ``mkvmerge`` writes the record.

Only Profile 8.1 sources (HDR10 compatibility ID 1) are supported. VFR is
rejected by checking demuxed packet PTS against the declared cadence with a
one-time-base-tick quantization allowance; missing PTS is an error. This avoids
a full-frame decode pass for the CFR gate. The encode keeps one output frame
per decoded frame (fps_mode passthrough); a decoder that skips frames makes
stage 3 abort rather than shift the RPUs.
"""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import filecmp
from fractions import Fraction
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import IO

from backend.utils.ffprobe import FFProbe, MediaInfo, VideoStream
from backend.workers._progress import CancelledError, ffmpeg_error_summary, run_ffmpeg_with_progress

logger = logging.getLogger(__name__)

# Stages run through run_tool_pipeline() are I/O bound; this caps a single stage.
_STAGE_DEADLINE_SECS = 4 * 3600

_REQUIRED_TOOLS = ("dovi_tool", "mkvmerge")


class DVVaapiError(Exception):
    """The VA-API Dolby Vision pipeline or its verification failed.

    The original file is untouched when this is raised.
    """


def preflight_error(
    video: VideoStream,
    encode_options: dict | None,
    *,
    would_downscale: bool,
    pix_fmt: str,
    profile: str,
) -> str | None:
    """Return why the VA-API Dolby Vision path cannot run, or None if it can."""
    if video.dv_profile != 8 or video.dv_bl_signal_compatibility_id != 1:
        return (
            "Dolby Vision VA-API currently supports Profile 8.1 only "
            "(HDR10 base-layer compatibility ID 1)"
        )
    if encode_options and encode_options.get("strip_hdr"):
        return "Dolby Vision retention cannot be combined with SDR tone-mapping"
    if would_downscale:
        return "Dolby Vision retention requires original resolution (no downscale)"
    if not video.frame_rate or video.frame_rate == "0/1":
        return "Dolby Vision retention on VA-API requires a declared source frame rate"
    if "10" not in (pix_fmt or "") and "10" not in (profile or ""):
        return "Dolby Vision retention requires 10-bit output (video pix_fmt / profile)"
    missing = [tool for tool in _REQUIRED_TOOLS if shutil.which(tool) is None]
    if missing:
        return f"Required tool(s) not found: {', '.join(missing)}"
    return None


def run_tool_pipeline(
    stages: list[list[str]],
    *,
    label: str,
    cancel_event: threading.Event | None,
    log_cb: Callable[[str, str, str], None] | None,
    progress_callback: Callable[[float], None] | None,
    detail_callback: Callable[[str], None] | None,
    pulse_progress: float,
    watch_path: Path | None = None,
    ok_returncodes: tuple[int, ...] = (0,),
    deadline_secs: float = _STAGE_DEADLINE_SECS,
) -> None:
    """Run one command, or two piped commands, with cancel + heartbeat.

    The stale-job watchdog only looks at progress callbacks, so long I/O stages
    pulse the callback (value unchanged) and report the size of *watch_path*.
    stderr goes to temp files rather than pipes so a chatty tool cannot block.

    Raises ``DVVaapiError`` on failure or timeout and ``CancelledError`` when
    *cancel_event* is set.
    """
    if log_cb:
        log_cb("app", "info", "$ " + " | ".join(" ".join(stage) for stage in stages))
    procs: list[subprocess.Popen[bytes]] = []
    errs: list[IO[bytes]] = []

    def _kill_all() -> None:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
        for proc in procs:
            proc.wait()

    try:
        prev_stdout: IO[bytes] | None = None
        for idx, cmd in enumerate(stages):
            err = tempfile.TemporaryFile()  # noqa: SIM115 — closed in the finally below
            errs.append(err)
            is_last = idx == len(stages) - 1
            try:
                proc = subprocess.Popen(  # noqa: S603
                    cmd,
                    stdin=prev_stdout if prev_stdout is not None else subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL if is_last else subprocess.PIPE,
                    stderr=err,
                )
            except OSError as exc:
                raise DVVaapiError(f"{label}: cannot start {cmd[0]}: {exc}") from exc
            if prev_stdout is not None:
                prev_stdout.close()  # the consumer owns the read end now
            prev_stdout = proc.stdout
            procs.append(proc)

        started = time.monotonic()
        last_heartbeat = 0.0
        while True:
            try:
                procs[-1].wait(timeout=2)
                break
            except subprocess.TimeoutExpired:
                if cancel_event is not None and cancel_event.is_set():
                    _kill_all()
                    raise CancelledError("Job cancelled by user") from None
                if time.monotonic() - started > deadline_secs:
                    _kill_all()
                    raise DVVaapiError(f"{label}: timed out") from None
                if time.monotonic() - last_heartbeat >= 10:
                    last_heartbeat = time.monotonic()
                    if progress_callback:
                        progress_callback(pulse_progress)
                    if detail_callback:
                        minutes = int((time.monotonic() - started) // 60)
                        extra = ""
                        if watch_path is not None:
                            try:
                                extra = f" · {watch_path.stat().st_size / 1e9:.1f} GB written"
                            except OSError:
                                extra = ""
                        detail_callback(f"{label} ({minutes} min{extra})")

        for proc in procs:
            proc.wait()
        # Report the last failing stage first: when a consumer dies, the
        # producer's SIGPIPE exit is only a symptom.
        for idx in reversed(range(len(stages))):
            if procs[idx].returncode not in ok_returncodes:
                errs[idx].seek(0)
                tail = errs[idx].read().decode(errors="replace").strip()[-500:]
                raise DVVaapiError(
                    f"{label}: {stages[idx][0]} exited with {procs[idx].returncode}"
                    f"{': ' + tail if tail else ''}"
                )
    finally:
        _kill_all()
        for stderr_file in errs:
            stderr_file.close()


def _capture_process(
    cmd: list[str],
    *,
    timeout: float,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float], None] | None = None,
    detail_callback: Callable[[str], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Capture a finite diagnostic command while remaining cancellable and heartbeating."""
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True
        )
    except OSError as exc:
        raise DVVaapiError(f"cannot start {cmd[0]}: {exc}") from exc
    start = time.monotonic()
    last_pulse = start
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                raise CancelledError("Job cancelled by user")
            try:
                stdout, stderr = proc.communicate(timeout=1)
                return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                elapsed = time.monotonic() - start
                if elapsed >= timeout:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.communicate()
                    raise DVVaapiError(f"{cmd[0]} timed out") from None
                if elapsed - (last_pulse - start) >= 10:
                    last_pulse = time.monotonic()
                    if progress_callback:
                        progress_callback(99.0)
                    if detail_callback:
                        detail_callback(f"verifying media ({int(elapsed // 60)} min)")
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()


def count_video_packets(
    path: Path,
    *,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float], None] | None = None,
    detail_callback: Callable[[str], None] | None = None,
) -> int:
    """Count video packets (access units for raw HEVC) without decoding."""
    proc = _capture_process(
        [
            "ffprobe",
            "-v",
            "error",
            "-count_packets",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=nb_read_packets",
            "-of",
            "csv=p=0",
            str(path),
        ],
        timeout=3600,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    match = re.search(r"\d+", proc.stdout or "")
    if proc.returncode != 0 or not match:
        raise DVVaapiError(
            f"cannot count video packets of {path.name}: {(proc.stderr or '').strip()[-300:]}"
        )
    return int(match.group())


def first_frame_hdr_sei(
    path: str,
    *,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float], None] | None = None,
    detail_callback: Callable[[str], None] | None = None,
) -> dict[str, str] | None:
    """Return the static HDR10 SEI (mastering display / content light) of frame 1."""
    proc = _capture_process(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-read_intervals",
            "%+#1",
            "-show_frames",
            "-show_entries",
            "frame=side_data_list",
            "-of",
            "json",
            path,
        ],
        timeout=600,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    if proc.returncode != 0:
        return None
    try:
        frames = json.loads(proc.stdout or "{}").get("frames") or []
    except ValueError:
        return None
    result: dict[str, str] = {}
    for side in (frames[0].get("side_data_list") or []) if frames else []:
        kind = side.get("side_data_type")
        if kind in ("Mastering display metadata", "Content light level metadata"):
            for key, value in side.items():
                if key != "side_data_type":
                    result[f"{kind}:{key}"] = str(value)
    return result


def source_video_start_ms(
    input_file: str,
    *,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float], None] | None = None,
    detail_callback: Callable[[str], None] | None = None,
) -> int:
    """Start offset (ms) of the source video track, to keep A/V sync at mux."""
    proc = _capture_process(
        ["mkvmerge", "-J", input_file],
        timeout=300,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    if proc.returncode != 0:
        raise DVVaapiError(f"mkvmerge source inspection failed: {(proc.stderr or '')[-300:]}")
    try:
        tracks = json.loads(proc.stdout or "{}").get("tracks") or []
    except ValueError as exc:
        raise DVVaapiError("cannot parse mkvmerge source inspection") from exc
    for track in tracks:
        if track.get("type") == "video":
            ns = (track.get("properties") or {}).get("minimum_timestamp") or 0
            return round(int(ns) / 1_000_000)
    return 0


def source_is_cfr(
    path: str,
    *,
    cancel_event: threading.Event | None,
    progress_callback: Callable[[float], None] | None,
    detail_callback: Callable[[str], None] | None,
) -> bool:
    """Check packet PTS cadence without decoding, allowing one source time-base tick."""
    result = _capture_process(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_streams",
            "-show_packets",
            "-show_entries",
            "stream=avg_frame_rate,time_base:packet=pts",
            "-of",
            "json",
            path,
        ],
        timeout=_STAGE_DEADLINE_SECS,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    if result.returncode != 0:
        raise DVVaapiError(f"ffprobe packet timestamp check failed: {(result.stderr or '')[-300:]}")
    try:
        data = json.loads(result.stdout or "{}")
        stream = (data.get("streams") or [])[0]
        time_base = Fraction(stream["time_base"])
        frame_rate = Fraction(stream["avg_frame_rate"])
        packets = data.get("packets") or []
    except (ValueError, KeyError, IndexError, ZeroDivisionError, TypeError) as exc:
        raise DVVaapiError("cannot determine source packet PTS time base/frame rate") from exc
    if time_base <= 0 or frame_rate <= 0 or len(packets) < 2:
        raise DVVaapiError("source packet PTS or declared average frame rate is unavailable")
    pts: list[int] = []
    for packet in packets:
        value = packet.get("pts")
        if value is None or value == "N/A":
            raise DVVaapiError(
                "source video packet is missing PTS; refusing Dolby Vision RPU remapping"
            )
        try:
            pts.append(int(value))
        except (ValueError, TypeError) as exc:
            raise DVVaapiError("source video packet has an invalid PTS") from exc
    pts.sort()
    if any(right <= left for left, right in zip(pts, pts[1:], strict=False)):
        return False
    expected_interval = 1 / frame_rate
    tick = time_base
    if not all(
        abs((right - left) * time_base - expected_interval) <= tick
        for left, right in zip(pts, pts[1:], strict=False)
    ):
        return False
    # Anchor at the first PTS: repeated per-frame quantization bias must not accumulate.
    return all(
        abs((timestamp - pts[0]) * time_base - index * expected_interval) <= tick
        for index, timestamp in enumerate(pts)
    )


def verify_output(
    ffprobe: FFProbe,
    input_file: str,
    temp_file: Path,
    src_video: VideoStream,
    src_info: MediaInfo,
    rpu_frames: int,
    *,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[float], None] | None = None,
    detail_callback: Callable[[str], None] | None = None,
    mux_title: str | None = None,
) -> None:
    """Structural checks on the muxed file; raises ``DVVaapiError`` on any mismatch."""
    try:
        out_info = ffprobe.get_file_info_cancellable(
            str(temp_file),
            cancel_event,
            heartbeat=(lambda: progress_callback(99.0)) if progress_callback else None,
        )
    except InterruptedError as exc:
        raise CancelledError("Job cancelled by user") from exc
    out_video = out_info.primary_video if out_info else None
    if out_info is None or out_video is None:
        raise DVVaapiError("cannot analyse the muxed file")

    problems: list[str] = []
    if out_video.codec_name != "hevc" or out_video.bit_depth != 10:
        problems.append(f"video is {out_video.codec_name} {out_video.bit_depth}-bit")
    if (out_video.width, out_video.height) != (src_video.width, src_video.height):
        problems.append(
            f"resolution {out_video.width}x{out_video.height} != "
            f"{src_video.width}x{src_video.height}"
        )
    if (
        not out_video.is_dolby_vision
        or out_video.dv_profile != 8
        or out_video.dv_bl_signal_compatibility_id != 1
    ):
        problems.append(
            "Dolby Vision Profile 8.1 configuration record (compatibility ID 1) missing"
        )
    if (out_video.color_trc, out_video.color_primaries) != (
        src_video.color_trc,
        src_video.color_primaries,
    ):
        problems.append(
            f"colour signalling {out_video.color_primaries}/{out_video.color_trc} != "
            f"{src_video.color_primaries}/{src_video.color_trc}"
        )
    try:
        if Fraction(out_video.frame_rate) != Fraction(src_video.frame_rate):
            problems.append(f"frame rate {out_video.frame_rate} != {src_video.frame_rate}")
    except (ValueError, ZeroDivisionError):
        problems.append("cannot verify output frame rate")
    if abs(out_info.duration - src_info.duration) > 1.0:
        problems.append(f"duration {out_info.duration:.2f}s != {src_info.duration:.2f}s")

    def _signature(streams: list) -> list[tuple]:
        return [
            (
                s.codec_name,
                getattr(s, "language", None),
                getattr(s, "title", None),
                getattr(s, "is_default", None),
                getattr(s, "is_forced", None),
                getattr(s, "is_hearing_impaired", None),
                getattr(s, "is_commentary", None),
                getattr(s, "channels", None),
                getattr(s, "channel_layout", None),
            )
            for s in streams
        ]

    if _signature(out_info.audio_streams) != _signature(src_info.audio_streams):
        problems.append("audio tracks differ from the source")
    if _signature(out_info.subtitle_streams) != _signature(src_info.subtitle_streams):
        problems.append("subtitle tracks differ from the source")

    def attachment_sig(streams: list) -> list[tuple[str, str | None, str | None]]:
        return sorted((a.codec_name, a.filename, a.mimetype) for a in streams)

    if attachment_sig(out_info.attachment_streams) != attachment_sig(src_info.attachment_streams):
        problems.append("attachments differ from the source")
    if out_info.chapters != src_info.chapters:
        problems.append("chapters or chapter metadata differ from the source")
    # Written afresh by every mux; mkvmerge always stamps a new muxing date
    # (ffprobe: creation_time), so comparing it would fail every real file.
    regenerated_tags = {"ENCODER", "ENCODER_SETTINGS", "MUXING_APP", "WRITING_APP", "CREATION_TIME"}

    def user_format_tags(tags: dict[str, str]) -> dict[str, str]:
        return {
            key.upper(): value
            for key, value in tags.items()
            if key.upper() not in regenerated_tags and not (mux_title and key.upper() == "TITLE")
        }

    if user_format_tags(out_info.format_tags) != user_format_tags(src_info.format_tags):
        problems.append("container user metadata differs from the source")

    src_sei = first_frame_hdr_sei(
        input_file,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    out_sei = first_frame_hdr_sei(
        str(temp_file),
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    if src_sei is None or out_sei is None:
        problems.append("cannot determine HDR10 static metadata (ffprobe failure)")
    elif src_sei != out_sei:
        problems.append("HDR10 static metadata (mastering display / MaxCLL) not preserved")

    packets = count_video_packets(
        temp_file,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    if packets != rpu_frames:
        problems.append(f"{packets} video packets vs {rpu_frames} RPUs")

    if problems:
        raise DVVaapiError("verification failed: " + "; ".join(problems))


def _rpu_stage(source: str, rpu_out: Path) -> list[list[str]]:
    """``ffmpeg`` copy of the video stream piped into ``dovi_tool extract-rpu``."""
    return [
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-err_detect",
            "ignore_err",
            "-analyzeduration",
            "200M",
            "-probesize",
            "200M",
            "-i",
            source,
            "-map",
            "0:v:0",
            "-c",
            "copy",
            "-f",
            "hevc",
            "-",
        ],
        ["dovi_tool", "extract-rpu", "-i", "-", "-o", str(rpu_out)],
    ]


def run_pipeline(
    input_file: str,
    temp_file: Path,
    temp_dir: Path,
    video: VideoStream,
    info: MediaInfo,
    ffprobe: FFProbe,
    *,
    build_encode_cmd: Callable[[str], list[str]],
    title: str | None,
    job_timeout: float | None,
    cancel_event: threading.Event | None,
    log_cb: Callable[[str, str, str], None] | None,
    progress_callback: Callable[[float], None] | None,
    detail_callback: Callable[[str], None] | None,
    affinity_fn: Callable[[], None] | None = None,
) -> None:
    """Produce and verify *temp_file*: VA-API video + injected RPUs + the
    original audio, subtitles, chapters and attachments.

    *build_encode_cmd* receives the raw-HEVC output path and returns the
    ffmpeg command for stage 2 (video only, one output frame per input frame).
    Raises ``DVVaapiError``; ``CancelledError`` propagates on cancel.
    """
    work = temp_dir / "dv-vaapi"
    work.mkdir(parents=True, exist_ok=True)
    rpu_path = work / "source.rpu.bin"
    enc_path = work / "video.vaapi.hevc"
    dv_path = work / "video.vaapi.dv.hevc"
    steps = 7

    def _step(n: int, text: str) -> str:
        msg = f"Dolby Vision (VA-API) {n}/{steps}: {text}"
        logger.info("%s — %s", msg, Path(input_file).name)
        if detail_callback:
            detail_callback(msg)
        if log_cb:
            log_cb("app", "info", msg)
        return msg

    free = shutil.disk_usage(work).free
    if free < info.size:
        raise DVVaapiError(
            f"not enough free space in the temp dir ({free / 1e9:.0f} GB free, "
            f"{info.size / 1e9:.0f} GB required)"
        )

    def _run(
        stages: list[list[str]],
        label: str,
        pulse_progress: float,
        watch_path: Path | None = None,
        ok_returncodes: tuple[int, ...] = (0,),
    ) -> None:
        run_tool_pipeline(
            stages,
            label=label,
            cancel_event=cancel_event,
            log_cb=log_cb,
            progress_callback=progress_callback,
            detail_callback=detail_callback,
            pulse_progress=pulse_progress,
            watch_path=watch_path,
            ok_returncodes=ok_returncodes,
        )

    if video.is_hdr10_plus:
        # Same as every other encode path: HDR10+ dynamic metadata is not
        # carried through. Dolby Vision and HDR10 static metadata are kept.
        msg = "Source also has HDR10+; its dynamic metadata will be dropped (Dolby Vision is kept)"
        logger.warning("%s: %s", msg, Path(input_file).name)
        if log_cb:
            log_cb("app", "warning", msg)

    # Reject VFR before anything reads the whole file for RPU extraction.
    if detail_callback:
        detail_callback("Dolby Vision (VA-API): checking source frame timing")
    if not source_is_cfr(
        input_file,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    ):
        raise DVVaapiError("Dolby Vision VA-API currently rejects variable-frame-rate sources")

    # 1. Extract the source RPUs (one per frame, presentation order).
    _run(
        _rpu_stage(input_file, rpu_path),
        _step(1, "extracting RPUs from the source"),
        0.0,
        rpu_path,
    )
    summary = _capture_process(
        ["dovi_tool", "info", "-i", str(rpu_path), "-s"],
        timeout=600,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    summary_text = (summary.stdout or "") + (summary.stderr or "")
    frames_match = re.search(r"Frames:\s*(\d+)", summary_text)
    profile_match = re.search(r"Profile:\s*(\d+)", summary_text)
    if summary.returncode != 0 or not frames_match or not profile_match:
        raise DVVaapiError(
            f"cannot read the extracted RPU summary: {(summary.stderr or '').strip()[-300:]}"
        )
    rpu_frames = int(frames_match.group(1))
    if int(profile_match.group(1)) != 8 or rpu_frames <= 0:
        raise DVVaapiError(
            f"unexpected RPU data (profile {profile_match.group(1)}, {rpu_frames} frames)"
        )
    logger.info("Extracted %d RPUs (Profile 8): %s", rpu_frames, Path(input_file).name)

    # 2. Encode the video only to raw HEVC on the GPU (real progress).
    _step(2, f"encoding {rpu_frames} frames with hevc_vaapi")
    cmd = build_encode_cmd(str(enc_path))
    logger.debug("Running: %s", " ".join(cmd))
    if log_cb:
        log_cb("app", "info", f"$ {' '.join(cmd)}")
    returncode, stderr_text = run_ffmpeg_with_progress(
        cmd,
        duration_secs=info.duration,
        progress_cb=progress_callback,
        timeout=job_timeout,
        cancel_event=cancel_event,
        total_frames=float(rpu_frames),
        log_cb=log_cb,
        affinity_fn=affinity_fn,
    )
    if returncode != 0:
        raise DVVaapiError(ffmpeg_error_summary(returncode, stderr_text))
    if progress_callback:
        progress_callback(99.0)

    # 3. Frame/RPU association gate — before anything is injected.
    _step(3, "checking RPU count against encoded frames")
    enc_frames = count_video_packets(
        enc_path,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    if enc_frames != rpu_frames:
        raise DVVaapiError(
            f"frame/RPU mismatch: {enc_frames} encoded frames vs {rpu_frames} RPUs — "
            "refusing to inject (original untouched)"
        )

    # 4. Re-inject the RPUs (dovi_tool matches them to frames by POC order).
    _run(
        [
            [
                "dovi_tool",
                "inject-rpu",
                "-i",
                str(enc_path),
                "--rpu-in",
                str(rpu_path),
                "-o",
                str(dv_path),
            ]
        ],
        _step(4, "re-injecting RPUs"),
        99.0,
        dv_path,
    )
    enc_path.unlink(missing_ok=True)

    # 5. Mux: new video + original audio/subs/chapters/attachments/tags.
    mux_label = _step(5, "muxing with the original audio, subtitles and chapters")
    mux_cmd = ["mkvmerge", "-q", "-o", str(temp_file)]
    if title:
        mux_cmd += ["--title", title]
    mux_cmd += ["--default-duration", f"0:{video.frame_rate}p"]
    start_ms = source_video_start_ms(
        input_file,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
    )
    if start_ms:
        mux_cmd += ["--sync", f"0:{start_ms}"]
    mux_cmd += [str(dv_path), "--no-video", input_file]
    _run([mux_cmd], mux_label, 99.0, temp_file, ok_returncodes=(0, 1))  # 1 = warnings only
    dv_path.unlink(missing_ok=True)

    # 6-7. Verify the muxed file before it may replace the original.
    _step(6, "verifying streams, HDR10 metadata and DV configuration")
    verify_output(
        ffprobe,
        input_file,
        temp_file,
        video,
        info,
        rpu_frames,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        detail_callback=detail_callback,
        mux_title=title,
    )
    check_path = work / "output.rpu.bin"
    _run(
        _rpu_stage(str(temp_file), check_path),
        _step(7, "verifying RPU-to-frame association (byte-exact round trip)"),
        99.0,
        check_path,
    )
    if not filecmp.cmp(rpu_path, check_path, shallow=False):
        raise DVVaapiError(
            "RPUs read back from the muxed file differ from the source RPUs — "
            "refusing to replace the original"
        )
    msg = f"DV verification passed: {rpu_frames} frames, RPUs byte-identical to source"
    logger.info("Dolby Vision VA-API %s", msg)
    if log_cb:
        log_cb("app", "info", msg)
    shutil.rmtree(work, ignore_errors=True)
