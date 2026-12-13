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

Only Profile 8 sources are supported.  The encode keeps one output frame per
decoded frame (``-fps_mode passthrough``) and relies on the decoder returning
every source frame; a decoder that skips frames makes stage 3 abort rather than
shift the RPUs.
"""

from __future__ import annotations

from collections.abc import Callable
import filecmp
import json
import logging
from pathlib import Path
import re
import shutil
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
    if video.dv_profile != 8:
        return (
            "Dolby Vision retention on VA-API supports Profile 8 sources only "
            f"(source is Profile {video.dv_profile if video.dv_profile is not None else '?'})"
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


def count_video_packets(path: Path) -> int:
    """Count video packets (access units for raw HEVC) without decoding."""
    proc = subprocess.run(  # noqa: S603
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
        capture_output=True,
        text=True,
        timeout=3600,
        check=False,
    )
    match = re.search(r"\d+", proc.stdout or "")
    if proc.returncode != 0 or not match:
        raise DVVaapiError(
            f"cannot count video packets of {path.name}: {(proc.stderr or '').strip()[-300:]}"
        )
    return int(match.group())


def first_frame_hdr_sei(path: str) -> dict[str, str]:
    """Return the static HDR10 SEI (mastering display / content light) of frame 1."""
    proc = subprocess.run(  # noqa: S603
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
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    result: dict[str, str] = {}
    try:
        frames = json.loads(proc.stdout or "{}").get("frames") or []
    except ValueError:
        return result
    for side in (frames[0].get("side_data_list") or []) if frames else []:
        kind = side.get("side_data_type")
        if kind in ("Mastering display metadata", "Content light level metadata"):
            for key, value in side.items():
                if key != "side_data_type":
                    result[f"{kind}:{key}"] = str(value)
    return result


def source_video_start_ms(input_file: str) -> int:
    """Start offset (ms) of the source video track, to keep A/V sync at mux."""
    proc = subprocess.run(  # noqa: S603
        ["mkvmerge", "-J", input_file],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    try:
        tracks = json.loads(proc.stdout or "{}").get("tracks") or []
    except ValueError:
        return 0
    for track in tracks:
        if track.get("type") == "video":
            ns = (track.get("properties") or {}).get("minimum_timestamp") or 0
            return round(int(ns) / 1_000_000)
    return 0


def verify_output(
    ffprobe: FFProbe,
    input_file: str,
    temp_file: Path,
    src_video: VideoStream,
    src_info: MediaInfo,
    rpu_frames: int,
) -> None:
    """Structural checks on the muxed file; raises ``DVVaapiError`` on any mismatch."""
    out_info = ffprobe.get_file_info(str(temp_file))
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
    if not out_video.is_dolby_vision or out_video.dv_profile != 8:
        problems.append("Dolby Vision Profile 8 configuration record missing")
    if (out_video.color_trc, out_video.color_primaries) != (
        src_video.color_trc,
        src_video.color_primaries,
    ):
        problems.append(
            f"colour signalling {out_video.color_primaries}/{out_video.color_trc} != "
            f"{src_video.color_primaries}/{src_video.color_trc}"
        )
    if abs(out_info.duration - src_info.duration) > 1.0:
        problems.append(f"duration {out_info.duration:.2f}s != {src_info.duration:.2f}s")

    def _signature(streams: list) -> list[tuple]:
        return [(s.codec_name, getattr(s, "language", None)) for s in streams]

    if _signature(out_info.audio_streams) != _signature(src_info.audio_streams):
        problems.append("audio tracks differ from the source")
    if _signature(out_info.subtitle_streams) != _signature(src_info.subtitle_streams):
        problems.append("subtitle tracks differ from the source")
    if len(out_info.attachment_streams) != len(src_info.attachment_streams):
        problems.append("attachments differ from the source")
    if len(out_info.chapters) != len(src_info.chapters):
        problems.append(f"chapters {len(out_info.chapters)} != {len(src_info.chapters)}")

    src_sei = first_frame_hdr_sei(input_file)
    if src_sei and src_sei != first_frame_hdr_sei(str(temp_file)):
        problems.append("HDR10 static metadata (mastering display / MaxCLL) not preserved")

    packets = count_video_packets(temp_file)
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

    # 1. Extract the source RPUs (one per frame, presentation order).
    _run(
        _rpu_stage(input_file, rpu_path),
        _step(1, "extracting RPUs from the source"),
        0.0,
        rpu_path,
    )
    summary = subprocess.run(  # noqa: S603
        ["dovi_tool", "info", "-i", str(rpu_path), "-s"],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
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
    enc_frames = count_video_packets(enc_path)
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
    start_ms = source_video_start_ms(input_file)
    if start_ms:
        mux_cmd += ["--sync", f"0:{start_ms}"]
    mux_cmd += [str(dv_path), "--no-video", input_file]
    _run([mux_cmd], mux_label, 99.0, temp_file, ok_returncodes=(0, 1))  # 1 = warnings only
    dv_path.unlink(missing_ok=True)

    # 6-7. Verify the muxed file before it may replace the original.
    _step(6, "verifying streams, HDR10 metadata and DV configuration")
    verify_output(ffprobe, input_file, temp_file, video, info, rpu_frames)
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
