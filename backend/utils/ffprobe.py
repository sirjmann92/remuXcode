#!/usr/bin/env python3
"""FFprobe wrapper.

Provides structured access to media file information via ffprobe.
Returns parsed JSON data about video, audio, and subtitle streams.
"""

from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time

logger = logging.getLogger(__name__)

# Audio-descriptor keywords that would appear in functional track titles
# but not in participant name lists.
_AUDIO_DESCRIPTOR_WORDS = frozenset(
    {
        "surround",
        "stereo",
        "mono",
        "atmos",
        "dts",
        "dolby",
        "truehd",
        "aac",
        "flac",
        "english",
        "spanish",
        "french",
        "german",
        "japanese",
        "italian",
        "portuguese",
        "russian",
        "arabic",
        "hindi",
        "korean",
        "chinese",
        "original",
        "dubbed",
        "subtitle",
        "director",
        "commentary",
        "description",
        "descriptive",
        "hearing",
        "impaired",
    }
)
# A single proper-name word: starts with a capital, rest are lowercase letters
# plus optional apostrophe/hyphen (e.g. O'Brien, Smith-Jones).
_NAME_WORD_RE = re.compile(r"^[A-Z][a-zA-Z'\-]+$")


def _looks_like_commentary_participants(title: str) -> bool:
    """Return True if *title* looks like a list of commentary participants.

    Matches Blu-ray convention of naming commentary tracks after the
    participants, e.g. "John Krasinski, Jenna Fischer, and Ken Kwapis".
    Requires at least two comma-separated segments that each look like
    proper names and contain no audio-descriptor keywords.
    """
    if not title or ("," not in title and " and " not in title.lower()):
        return False
    # Split on commas and the word "and" (handles "…, and Name")
    parts = re.split(r",\s*|\s+and\s+", title.strip())
    if len(parts) < 2:
        return False
    name_count = 0
    for part in parts:
        part = part.strip()
        if not part:
            continue
        words = part.split()
        # Reject if any word is an audio descriptor
        if any(w.lower() in _AUDIO_DESCRIPTOR_WORDS for w in words):
            return False
        # Each segment should be 1-4 capitalised words (first + last [+ middle])
        if 1 <= len(words) <= 4 and all(_NAME_WORD_RE.match(w) for w in words):
            name_count += 1
    return name_count >= 2


@dataclass
class VideoStream:
    """Represents a video stream in a media file."""

    index: int
    codec_name: str
    codec_long_name: str
    profile: str | None
    width: int
    height: int
    pix_fmt: str
    bit_depth: int
    frame_rate: str
    duration: float | None
    bitrate: int | None
    color_primaries: str | None = None
    color_trc: str | None = None
    color_space: str | None = None
    # HDR10 mastering display in x265-format: G(x,y)B(x,y)R(x,y)WP(x,y)L(max,min)
    hdr_master_display: str | None = None
    # HDR10 content light level: "maxCLL,maxFALL"
    hdr_max_cll: str | None = None
    # Dolby Vision RPU layer detected (DOVI configuration record side data)
    is_dolby_vision: bool = False
    # Dolby Vision profile number (5, 7, 8, …) from the DOVI configuration
    # record.  None when DV was detected only via codec-tag fallback.
    dv_profile: int | None = None
    # Dolby Vision base-layer signal compatibility ID from dvcC/dvvC.
    dv_bl_signal_compatibility_id: int | None = None
    # HDR10+ dynamic metadata detected (SMPTE ST 2094-40 side data)
    is_hdr10_plus: bool = False
    # True when this is an embedded cover art / poster image (attached_pic=1).
    # These streams have no real video content and may lack valid dimension
    # metadata, causing ffmpeg header-write failures if mapped to the output.
    is_attached_pic: bool = False
    # True only when the image is stored as a proper EBML Attachment
    # (disposition.attached_pic == 1 in ffprobe).  False for image tracks
    # detected via MIMETYPE/FILENAME tags — those are regular Matroska video
    # tracks extracted by piping the first 10 MB of the file to ffmpeg.
    is_ebml_attachment: bool = False
    field_order: str | None = None

    @property
    def is_interlaced(self) -> bool:
        """Check if stream is interlaced (MBAFF, TFF, BFF, or interleaved fields)."""
        return bool(self.field_order) and self.field_order != "progressive"

    @property
    def is_hevc(self) -> bool:
        """Check if stream is HEVC/H.265."""
        return self.codec_name.lower() in ("hevc", "h265")

    @property
    def is_av1(self) -> bool:
        """Check if stream is AV1."""
        return self.codec_name.lower() in ("av1", "av01")

    @property
    def is_h264(self) -> bool:
        """Check if stream is H.264/AVC."""
        return self.codec_name.lower() in ("h264", "avc", "avc1")

    @property
    def is_10bit(self) -> bool:
        """Check if stream is 10-bit."""
        return self.bit_depth >= 10 or "10" in (self.pix_fmt or "")

    @property
    def is_10bit_h264(self) -> bool:
        """Check if stream is 10-bit H.264 (needs conversion for compatibility)."""
        return self.is_h264 and self.is_10bit

    @property
    def is_hdr10(self) -> bool:
        """Check if stream uses HDR10 (PQ / SMPTE ST 2084 transfer function)."""
        return self.color_trc == "smpte2084"

    @property
    def is_hlg(self) -> bool:
        """Check if stream uses HLG (Hybrid Log-Gamma / ARIB STD-B67)."""
        return self.color_trc == "arib-std-b67"

    @property
    def is_legacy_codec(self) -> bool:
        """Check if stream uses a legacy codec (VC-1, MPEG-2, MPEG-4/Xvid/DivX)."""
        return self.codec_name.lower() in (
            "vc1",
            "wmv3",
            "mpeg2video",
            "mpeg4",
            "msmpeg4v3",
            "msmpeg4v2",
            "divx",
            "xvid",
        )


@dataclass
class AudioStream:
    """Represents an audio stream in a media file."""

    index: int
    codec_name: str
    codec_long_name: str
    profile: str | None
    channels: int
    channel_layout: str | None
    sample_rate: int
    bitrate: int | None
    language: str | None
    title: str | None
    is_default: bool
    is_forced: bool
    # True when the track is a director's commentary or similar secondary track.
    # Such tracks must not be treated as a "compatible companion" for the main
    # audio stream — otherwise a 2.0 commentary AC3 would suppress conversion
    # of the primary DTS-HD MA 5.1 track.
    is_commentary: bool = False

    @property
    def is_dts(self) -> bool:
        """Check if stream is DTS (any variant including DTS:X)."""
        return self.codec_name.lower().startswith("dts")

    @property
    def is_dts_x(self) -> bool:
        """Check if stream is DTS:X (object-based DTS)."""
        if not self.is_dts:
            return False
        if self.profile:
            # Normalise to uppercase, strip punctuation for matching
            normalised = self.profile.upper().replace("-", "").replace(":", "").replace(" ", "")
            if "DTSX" in normalised:
                return True
        return False

    @property
    def is_truehd(self) -> bool:
        """Check if stream is TrueHD."""
        return self.codec_name.lower() == "truehd"

    @property
    def is_lossless(self) -> bool:
        """Check if stream is lossless (DTS-HD MA, TrueHD, FLAC, etc.)."""
        lossless_codecs = ("truehd", "flac", "alac", "pcm", "mlp")
        return (
            self.codec_name.lower() in lossless_codecs
            or "dts-hd ma" in (self.codec_long_name or "").lower()
            or "dts_ma" in self.codec_name.lower()
        )


# Subtitle codecs the Matroska muxer refuses to write ("Subtitle codec N is
# not supported" — a hard header-write failure that aborts the whole output,
# not just the subtitle stream). Both are plain-text formats from non-MKV
# source containers (MP4 tx3g, ATSC/OTA closed captions); FFmpeg can decode
# and re-encode either straight to SubRip with no quality loss.
MATROSKA_INCOMPATIBLE_SUBTITLE_CODECS = frozenset({"mov_text", "eia_608"})


def subtitle_needs_transcode(codec_name: str) -> bool:
    """Whether a subtitle stream must be transcoded (not copied) into an MKV output."""
    return codec_name in MATROSKA_INCOMPATIBLE_SUBTITLE_CODECS


def subtitle_is_unreadable(codec_name: str) -> bool:
    """Whether FFmpeg couldn't identify a codec for this subtitle stream at all.

    Distinct from subtitle_needs_transcode: that covers codecs FFmpeg can
    decode fine but the Matroska muxer refuses to copy verbatim (fixed by
    re-encoding to SubRip). This covers streams FFmpeg's demuxer can't even
    identify — ffprobe reports either no codec_name field at all (empty
    string here) or the literal string "unknown", both meaning codec id 0
    (AV_CODEC_ID_NONE). Seen with WebVTT tracks from some streaming-service
    WEBDL rips whose muxing tool didn't set the Matroska BlockAddition/
    CodecPrivate fields FFmpeg expects (mkvmerge, a more lenient tool,
    correctly reports these as S_TEXT/WEBVTT; FFmpeg cannot — remuxing
    through mkvmerge even upgrades FFmpeg's read from blank to the literal
    "unknown", same underlying problem either way). There is no decode path
    to transcode from, so the only safe handling is to drop the stream —
    never map it into the output, regardless of target container.
    """
    return not codec_name or codec_name.lower() == "unknown"


@dataclass
class SubtitleStream:
    """Represents a subtitle stream in a media file."""

    index: int
    codec_name: str
    language: str | None
    title: str | None
    is_default: bool
    is_forced: bool
    is_hearing_impaired: bool
    is_commentary: bool = False

    @property
    def is_sdh(self) -> bool:
        """Alias for is_hearing_impaired (SDH = Subtitles for Deaf/Hard of Hearing)."""
        return self.is_hearing_impaired


@dataclass
class AttachmentStream:
    """Represents an attachment stream (fonts, images, etc.)."""

    index: int
    codec_name: str
    filename: str | None = None
    mimetype: str | None = None


@dataclass
class MediaInfo:
    """Complete information about a media file."""

    path: Path
    format_name: str
    duration: float
    size: int
    bitrate: int
    video_streams: list[VideoStream]
    audio_streams: list[AudioStream]
    subtitle_streams: list[SubtitleStream]
    attachment_streams: list[AttachmentStream]
    chapters: list[dict]
    format_tags: dict[str, str] = None  # type: ignore[assignment]  # container-level metadata

    def __post_init__(self) -> None:
        """Initialize mutable default fields."""
        if self.format_tags is None:
            self.format_tags = {}

    @property
    def primary_video(self) -> VideoStream | None:
        """Get the primary (first) video stream."""
        return self.video_streams[0] if self.video_streams else None

    @property
    def has_dts(self) -> bool:
        """Check if file has any DTS audio streams."""
        return any(s.is_dts for s in self.audio_streams)

    @property
    def has_dts_x(self) -> bool:
        """Check if file has any DTS:X audio streams."""
        return any(s.is_dts_x for s in self.audio_streams)

    @property
    def has_truehd(self) -> bool:
        """Check if file has any TrueHD audio streams."""
        return any(s.is_truehd for s in self.audio_streams)

    @property
    def is_hevc(self) -> bool:
        """Check if primary video is already HEVC."""
        video = self.primary_video
        return video is not None and video.is_hevc

    @property
    def is_av1(self) -> bool:
        """Check if primary video is already AV1."""
        video = self.primary_video
        return video is not None and video.is_av1


class FFProbe:
    """Wrapper around ffprobe for media file analysis."""

    def __init__(self, ffprobe_path: str = "ffprobe", strip_cover_art: bool = True):
        """Initialize with path to the ffprobe executable.

        Args:
            ffprobe_path: Path to the ffprobe binary.
            strip_cover_art: When True (default), attached picture streams
                (embedded cover art / poster images) are excluded from
                ``video_streams`` in the returned ``MediaInfo``.  Set to
                False to include them; note that some MJPEG cover-art
                streams lack dimension metadata and may cause ffmpeg
                header-write failures when mapped to an output file.
        """
        self.ffprobe_path = ffprobe_path
        self.strip_cover_art = strip_cover_art

    def _file_info_cmd(self, path: Path) -> list[str]:
        """The ffprobe command behind get_file_info() and get_file_info_cancellable()."""
        return [
            self.ffprobe_path,
            "-v",
            "quiet",
            "-analyzeduration",
            "200M",
            "-probesize",
            "200M",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            str(path),
        ]

    def _with_frame_hdr10_plus(self, path: Path, info: MediaInfo) -> MediaInfo:
        """Detect HDR10+ from the first decoded frame of PQ video.

        HDR10+ (SMPTE ST 2094-40) is carried as per-frame SEI, which
        ``-show_streams`` never reports, so stream side data alone misses it on
        real files. Only PQ video can carry HDR10+, so SDR/HLG pay nothing;
        for PQ the cost is one frame (~0.1 s).
        """
        video = info.primary_video
        if video is None or video.is_hdr10_plus or video.color_trc != "smpte2084":
            return info
        try:
            result = subprocess.run(
                [
                    self.ffprobe_path,
                    "-v",
                    "error",
                    "-select_streams",
                    str(video.index),
                    "-read_intervals",
                    "%+#1",
                    "-show_frames",
                    "-show_entries",
                    "frame=side_data_list",
                    "-of",
                    "json",
                    str(path),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            frames = json.loads(result.stdout or "{}").get("frames") or []
        except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as exc:
            logger.debug("HDR10+ frame probe failed for %s: %s", path, exc)
            return info
        if frames:
            video.is_hdr10_plus = self._parse_hdr_side_data(frames[0].get("side_data_list") or [])[
                3
            ]
        return info

    def get_file_info(self, file_path: str) -> MediaInfo | None:
        """Get complete information about a media file.

        Args:
            file_path: Path to the media file

        Returns:
            MediaInfo object or None if analysis fails
        """
        path = Path(file_path)
        if not path.exists():
            logger.error("File not found: %s", file_path)
            return None

        try:
            result = subprocess.run(
                self._file_info_cmd(path),
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )

            if result.returncode != 0:
                logger.error("ffprobe failed for %s: %s", file_path, result.stderr)
                return None

            data = json.loads(result.stdout)
            return self._with_frame_hdr10_plus(path, self._parse_media_info(path, data))

        except subprocess.TimeoutExpired:
            logger.error("ffprobe timeout for %s", file_path)
            return None
        except json.JSONDecodeError as e:
            logger.error("Failed to parse ffprobe output for %s: %s", file_path, e)
            return None
        except Exception as e:
            logger.error("Error analyzing %s: %s", file_path, e)
            return None

    def get_file_info_cancellable(
        self,
        file_path: str,
        cancel_event: threading.Event | None,
        heartbeat: Callable[[], None] | None = None,
    ) -> MediaInfo | None:
        """Probe a media file while honoring job cancellation and heartbeat callbacks."""
        path = Path(file_path)
        if not path.exists():
            logger.error("File not found: %s", file_path)
            return None
        cmd = self._file_info_cmd(path)
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            logger.error("Cannot start ffprobe for %s: %s", file_path, exc)
            return None
        started = time.monotonic()
        last_heartbeat = started
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.communicate()
                    raise InterruptedError("media probe cancelled")
                try:
                    stdout, stderr = proc.communicate(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    now = time.monotonic()
                    if now - started >= 3600:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                        proc.communicate()
                        logger.error("ffprobe timeout for %s", file_path)
                        return None
                    if heartbeat is not None and now - last_heartbeat >= 10:
                        last_heartbeat = now
                        heartbeat()
            if proc.returncode != 0:
                logger.error("ffprobe failed for %s: %s", file_path, stderr)
                return None
            return self._with_frame_hdr10_plus(
                path, self._parse_media_info(path, json.loads(stdout))
            )
        except json.JSONDecodeError as exc:
            logger.error("Failed to parse ffprobe output for %s: %s", file_path, exc)
            return None
        finally:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()

    def _parse_media_info(self, path: Path, data: dict) -> MediaInfo:
        """Parse ffprobe JSON output into MediaInfo object."""
        format_info = data.get("format", {})
        streams = data.get("streams", [])
        chapters = data.get("chapters", [])

        video_streams = []
        audio_streams = []
        subtitle_streams = []
        attachment_streams = []

        for stream in streams:
            codec_type = stream.get("codec_type")
            disposition = stream.get("disposition", {})

            if codec_type == "video":
                tags = stream.get("tags", {})
                # Some MKV files store cover art as a regular Matroska track
                # without setting the attached_pic disposition bit. Detect these
                # via MIMETYPE/FILENAME tags that ffprobe surfaces from the track.
                mimetype = tags.get("MIMETYPE") or tags.get("mimetype", "")
                filename = tags.get("FILENAME") or tags.get("filename", "")
                _IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
                is_pic = (
                    disposition.get("attached_pic", 0) == 1
                    or mimetype.lower().startswith("image/")
                    or filename.lower().endswith(_IMAGE_EXTS)
                    # Bare V_MJPEG or V_PNG tracks often have no MIMETYPE/FILENAME tag
                    or stream.get("codec_name", "").lower() in ("mjpeg", "png")
                )
                if is_pic:
                    fname = filename or f"stream #{stream.get('index', '?')}"
                    if self.strip_cover_art:
                        logger.debug("Stripping attached picture: %s", fname)
                        continue
                    logger.debug("Keeping attached picture: %s", fname)
                video_streams.append(self._parse_video_stream(stream))
            elif codec_type == "audio":
                audio_streams.append(self._parse_audio_stream(stream))
            elif codec_type == "subtitle":
                subtitle_streams.append(self._parse_subtitle_stream(stream))
            elif codec_type == "attachment":
                attachment_streams.append(self._parse_attachment_stream(stream))

        return MediaInfo(
            path=path,
            format_name=format_info.get("format_name", ""),
            duration=float(format_info.get("duration", 0)),
            size=int(format_info.get("size", 0)),
            bitrate=int(format_info.get("bit_rate", 0)),
            video_streams=video_streams,
            audio_streams=audio_streams,
            subtitle_streams=subtitle_streams,
            attachment_streams=attachment_streams,
            chapters=chapters,
            format_tags={k.upper(): v for k, v in format_info.get("tags", {}).items()},
        )

    @staticmethod
    def _parse_hdr_side_data(
        side_data_list: list[dict],
    ) -> tuple[str | None, str | None, bool, bool, int | None]:
        """Extract HDR metadata from stream side data.

        Returns:
            (master_display, max_cll, is_dolby_vision, is_hdr10_plus, dv_profile)
            master_display: x265-format string e.g. "G(...)B(...)R(...)WP(...)L(...)"
            max_cll: "maxCLL,maxFALL" e.g. "1000,400"
            is_dolby_vision: True if DOVI configuration record present
            is_hdr10_plus: True if HDR Dynamic Metadata SMPTE2094-40 present
            dv_profile: DV profile number from the configuration record, if any
        """
        master_display: str | None = None
        max_cll: str | None = None
        is_dolby_vision = False
        is_hdr10_plus = False
        dv_profile: int | None = None

        for sd in side_data_list:
            sd_type = sd.get("side_data_type", "").lower()

            if "dovi configuration" in sd_type or "dolby vision" in sd_type:
                is_dolby_vision = True
                with contextlib.suppress(TypeError, ValueError):
                    dv_profile = int(sd["dv_profile"]) if "dv_profile" in sd else dv_profile
            elif "smpte2094-40" in sd_type or "hdr dynamic metadata" in sd_type:
                is_hdr10_plus = True
            elif "mastering display" in sd_type and master_display is None:
                try:

                    def _frac(frac: str, scale: int) -> int:
                        n, d = frac.split("/")
                        return round(int(n) * scale / int(d))

                    gx = _frac(sd["green_x"], 50000)
                    gy = _frac(sd["green_y"], 50000)
                    bx = _frac(sd["blue_x"], 50000)
                    by = _frac(sd["blue_y"], 50000)
                    rx = _frac(sd["red_x"], 50000)
                    ry = _frac(sd["red_y"], 50000)
                    wpx = _frac(sd["white_point_x"], 50000)
                    wpy = _frac(sd["white_point_y"], 50000)
                    max_l = _frac(sd["max_luminance"], 10000)
                    min_l = _frac(sd["min_luminance"], 10000)
                    master_display = (
                        f"G({gx},{gy})B({bx},{by})R({rx},{ry})WP({wpx},{wpy})L({max_l},{min_l})"
                    )
                except (KeyError, ValueError, ZeroDivisionError):
                    pass

            elif "content light level" in sd_type and max_cll is None:
                with contextlib.suppress(TypeError, ValueError):
                    max_cll = f"{sd.get('max_content', 0)},{sd.get('max_average', 0)}"

        return master_display, max_cll, is_dolby_vision, is_hdr10_plus, dv_profile

    def _parse_video_stream(self, stream: dict) -> VideoStream:
        """Parse video stream information."""
        # Determine bit depth
        pix_fmt = stream.get("pix_fmt", "")
        bit_depth = 8
        if "p10" in pix_fmt or "10le" in pix_fmt or "10be" in pix_fmt:
            bit_depth = 10
        elif "p12" in pix_fmt or "12le" in pix_fmt or "12be" in pix_fmt:
            bit_depth = 12
        elif stream.get("bits_per_raw_sample"):
            bit_depth = int(stream.get("bits_per_raw_sample", 8))

        # Parse frame rate
        r_frame_rate = stream.get("r_frame_rate", "0/1")

        # Parse HDR side data
        side_data_list = stream.get("side_data_list", [])
        hdr_master_display, hdr_max_cll, is_dolby_vision, is_hdr10_plus, dv_profile = (
            self._parse_hdr_side_data(side_data_list)
        )

        # Fallback DV detection via codec tag (dvhe / dvh1) — some DV HEVC
        # files (especially Profile 5/8) don't expose a DOVI side-data record
        # via ffprobe even though the stream is Dolby Vision.
        if not is_dolby_vision:
            codec_tag = stream.get("codec_tag_string", "").lower()
            if codec_tag in ("dvhe", "dvh1"):
                is_dolby_vision = True

        return VideoStream(
            index=stream.get("index", 0),
            codec_name=stream.get("codec_name", ""),
            codec_long_name=stream.get("codec_long_name", ""),
            profile=stream.get("profile"),
            width=stream.get("width", 0),
            height=stream.get("height", 0),
            pix_fmt=pix_fmt,
            bit_depth=bit_depth,
            frame_rate=r_frame_rate,
            duration=float(stream.get("duration", 0)) if stream.get("duration") else None,
            bitrate=int(stream.get("bit_rate", 0)) if stream.get("bit_rate") else None,
            color_primaries=stream.get("color_primaries") or None,
            color_trc=stream.get("color_transfer") or None,
            color_space=stream.get("color_space") or None,
            hdr_master_display=hdr_master_display,
            hdr_max_cll=hdr_max_cll,
            is_dolby_vision=is_dolby_vision,
            dv_profile=dv_profile,
            dv_bl_signal_compatibility_id=next(
                (
                    int(
                        sd.get(
                            "dv_bl_signal_compatibility_id", sd.get("bl_signal_compatibility_id")
                        )
                    )
                    for sd in side_data_list
                    if sd.get("side_data_type") == "DOVI configuration record"
                    and sd.get(
                        "dv_bl_signal_compatibility_id", sd.get("bl_signal_compatibility_id")
                    )
                    is not None
                ),
                None,
            ),
            is_hdr10_plus=is_hdr10_plus,
            field_order=stream.get("field_order") or None,
            is_ebml_attachment=stream.get("disposition", {}).get("attached_pic", 0) == 1,
            is_attached_pic=(
                stream.get("disposition", {}).get("attached_pic", 0) == 1
                or (stream.get("tags") or {}).get("MIMETYPE", "").lower().startswith("image/")
                or (stream.get("tags") or {}).get("mimetype", "").lower().startswith("image/")
                or (stream.get("tags") or {})
                .get("FILENAME", "")
                .lower()
                .endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"))
                or (stream.get("tags") or {})
                .get("filename", "")
                .lower()
                .endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"))
                # Bare V_MJPEG or V_PNG tracks often carry no MIMETYPE/FILENAME tag
                or stream.get("codec_name", "").lower() in ("mjpeg", "png")
            ),
        )

    def _parse_audio_stream(self, stream: dict) -> AudioStream:
        """Parse audio stream information."""
        tags = stream.get("tags", {})
        disposition = stream.get("disposition", {})

        # Some lossless codecs (DTS-HD MA, TrueHD) report channels=0 when
        # ffprobe cannot fully decode stream parameters.  Fall back to
        # channel_layout for a reliable channel count.
        _LAYOUT_CHANNELS = {
            "mono": 1,
            "stereo": 2,
            "2.1": 3,
            "3.0": 3,
            "3.0(back)": 3,
            "4.0": 4,
            "quad": 4,
            "quad(side)": 4,
            "3.1": 4,
            "5.0": 5,
            "5.0(side)": 5,
            "4.1": 5,
            "5.1": 6,
            "5.1(side)": 6,
            "6.0": 6,
            "6.0(front)": 6,
            "hexagonal": 6,
            "6.1": 7,
            "6.1(back)": 7,
            "6.1(front)": 7,
            "7.0": 7,
            "7.0(front)": 7,
            "7.1": 8,
            "7.1(wide)": 8,
            "7.1(wide-side)": 8,
            "octagonal": 8,
        }
        raw_channels = stream.get("channels", 0)
        raw_layout = stream.get("channel_layout") or ""
        channels = raw_channels or _LAYOUT_CHANNELS.get(raw_layout.lower(), 0)

        # A track is commentary if:
        #   • disposition.comment is set in the container, OR
        #   • the title contains the word "commentary", OR
        #   • the title looks like a participant name list (Blu-ray convention:
        #     tracks are titled with the speakers rather than "Commentary").
        _track_title = tags.get("title") or ""
        is_commentary = (
            disposition.get("comment", 0) == 1
            or "commentary" in _track_title.lower()
            or _looks_like_commentary_participants(_track_title)
        )

        return AudioStream(
            index=stream.get("index", 0),
            codec_name=stream.get("codec_name", ""),
            codec_long_name=stream.get("codec_long_name", ""),
            profile=stream.get("profile"),
            channels=channels,
            channel_layout=stream.get("channel_layout"),
            sample_rate=int(stream.get("sample_rate", 0)),
            bitrate=int(stream.get("bit_rate", 0)) if stream.get("bit_rate") else None,
            language=tags.get("language"),
            title=tags.get("title"),
            is_default=disposition.get("default", 0) == 1,
            is_forced=disposition.get("forced", 0) == 1,
            is_commentary=is_commentary,
        )

    def _parse_subtitle_stream(self, stream: dict) -> SubtitleStream:
        """Parse subtitle stream information."""
        tags = stream.get("tags", {})
        disposition = stream.get("disposition", {})
        title = tags.get("title", "").lower()

        # Detect hearing impaired from title or disposition
        is_hi = (
            disposition.get("hearing_impaired", 0) == 1
            or "sdh" in title
            or "hearing" in title
            or "impaired" in title
            or "cc" in title
        )

        # Commentary: disposition.comment set, or title contains the word
        is_commentary = disposition.get("comment", 0) == 1 or "commentary" in title

        return SubtitleStream(
            index=stream.get("index", 0),
            codec_name=stream.get("codec_name", ""),
            language=tags.get("language"),
            title=tags.get("title"),
            is_default=disposition.get("default", 0) == 1,
            is_forced=disposition.get("forced", 0) == 1,
            is_hearing_impaired=is_hi,
            is_commentary=is_commentary,
        )

    def _parse_attachment_stream(self, stream: dict) -> AttachmentStream:
        """Parse attachment stream information."""
        tags = stream.get("tags", {})

        return AttachmentStream(
            index=stream.get("index", 0),
            codec_name=stream.get("codec_name", ""),
            filename=tags.get("filename"),
            mimetype=tags.get("mimetype"),
        )
