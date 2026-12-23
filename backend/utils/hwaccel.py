"""Hardware acceleration detection for FFmpeg encoding."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from pathlib import Path
import subprocess

logger = logging.getLogger(__name__)

# Encoder names grouped by acceleration method
HW_HEVC_ENCODERS = {
    "qsv": "hevc_qsv",
    "vaapi": "hevc_vaapi",
    "nvenc": "hevc_nvenc",
}
HW_AV1_ENCODERS = {
    "qsv": "av1_qsv",
    "vaapi": "av1_vaapi",
    "nvenc": "av1_nvenc",
}
SW_HEVC_ENCODER = "libx265"
SW_AV1_ENCODER = "libsvtav1"


@dataclass
class HWAccelCaps:
    """Detected hardware acceleration capabilities."""

    render_devices: list[str] = field(default_factory=list)
    gpu_vendor: str = ""  # "intel", "nvidia", "amd", ""
    vaapi_available: bool = False
    qsv_available: bool = False
    nvenc_available: bool = False
    hevc_encoders: list[str] = field(default_factory=list)
    av1_encoders: list[str] = field(default_factory=list)
    vaapi_devices: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """Serialise for the API."""
        return {
            "render_devices": self.render_devices,
            "gpu_vendor": self.gpu_vendor,
            "vaapi_available": self.vaapi_available,
            "qsv_available": self.qsv_available,
            "nvenc_available": self.nvenc_available,
            "hevc_encoders": self.hevc_encoders,
            "av1_encoders": self.av1_encoders,
        }


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

_cached_caps: HWAccelCaps | None = None


def detect_hw_capabilities(*, force: bool = False) -> HWAccelCaps:
    """Probe the system for hardware-accelerated encoders.

    Results are cached after the first call.  Pass *force=True* to re-probe.
    """
    global _cached_caps  # noqa: PLW0603
    if _cached_caps is not None and not force:
        return _cached_caps

    caps = HWAccelCaps()

    # 1. Check for DRI render devices (/dev/dri/renderD*)
    dri = Path("/dev/dri")
    if dri.exists():
        caps.render_devices = sorted(str(p) for p in dri.glob("renderD*"))

    if caps.render_devices:
        caps.gpu_vendor = _detect_gpu_vendor()

    # 2. Enumerate ffmpeg encoders
    encoder_text = _ffmpeg_encoders()

    hw_encoder_tokens = {
        "hevc_qsv",
        "hevc_vaapi",
        "hevc_nvenc",
        "av1_qsv",
        "av1_vaapi",
        "av1_nvenc",
    }
    for line in encoder_text.splitlines():
        stripped = line.strip()
        for tok in hw_encoder_tokens:
            if tok in stripped:
                if tok.startswith("hevc_"):
                    caps.hevc_encoders.append(tok)
                else:
                    caps.av1_encoders.append(tok)
                if tok.endswith("_qsv"):
                    caps.qsv_available = True
                elif tok.endswith("_vaapi"):
                    caps.vaapi_available = True
                elif tok.endswith("_nvenc"):
                    caps.nvenc_available = True

    # Always list software encoders last
    if SW_HEVC_ENCODER in encoder_text:
        caps.hevc_encoders.append(SW_HEVC_ENCODER)
    if SW_AV1_ENCODER in encoder_text:
        caps.av1_encoders.append(SW_AV1_ENCODER)

    # 3. Test each QSV encoder individually — presence in `ffmpeg -encoders` only
    # means the codec is compiled in, not that the GPU supports it.  For example,
    # av1_qsv requires Intel Arc / Meteor Lake+; Xe-LP iGPUs (UHD 7xx) only support
    # hevc_qsv and h264_qsv.  We probe each encoder with a 1-frame test encode so
    # the caps list only contains encoders that actually work on this machine.
    #
    # Probes encode a *10-bit* frame because that is what real jobs upload by
    # default (pix_fmt yuv420p10le / main10).  Some GPUs encode 8-bit HEVC but
    # not Main10 (AMD Polaris, Intel Skylake); an 8-bit probe would pass there
    # and every default job would then fail with no software fallback.
    if caps.qsv_available:
        if not caps.render_devices:
            caps.qsv_available = False
            caps.hevc_encoders = [e for e in caps.hevc_encoders if "_qsv" not in e]
            caps.av1_encoders = [e for e in caps.av1_encoders if "_qsv" not in e]
        else:
            for enc in list(caps.hevc_encoders):
                if enc.endswith("_qsv") and not _test_qsv_encoder(enc):
                    logger.info("%s encode test failed — removing from available encoders", enc)
                    caps.hevc_encoders.remove(enc)
            for enc in list(caps.av1_encoders):
                if enc.endswith("_qsv") and not _test_qsv_encoder(enc):
                    logger.info("%s encode test failed — removing from available encoders", enc)
                    caps.av1_encoders.remove(enc)
            caps.qsv_available = any("_qsv" in e for e in caps.hevc_encoders + caps.av1_encoders)

    # 4. Same for VAAPI: compiled-in is not the same as supported.  E.g. AMD
    # Vega/Lucienne APUs (radeonsi) encode HEVC but not AV1, and a missing
    # VA driver makes every VAAPI encoder fail at device init.
    # Different GPUs can support different codecs. Remember the first
    # successful node for each encoder so the job uses the device we tested.
    if caps.vaapi_available:
        for enc_list in (caps.hevc_encoders, caps.av1_encoders):
            for enc in list(enc_list):
                if not enc.endswith("_vaapi"):
                    continue

                for device in caps.render_devices:
                    if _test_vaapi_encoder(enc, device):
                        caps.vaapi_devices[enc] = device
                        logger.info("%s validated on %s", enc, device)
                        break
                else:
                    logger.info("%s encode test failed on all render devices", enc)
                    enc_list.remove(enc)
        caps.vaapi_available = bool(caps.vaapi_devices)

    # NVENC requires an NVIDIA GPU — the encoder may be compiled in but unusable
    if caps.nvenc_available and caps.gpu_vendor != "nvidia":
        caps.nvenc_available = False
        caps.hevc_encoders = [e for e in caps.hevc_encoders if "_nvenc" not in e]
        caps.av1_encoders = [e for e in caps.av1_encoders if "_nvenc" not in e]

    _log_caps(caps)
    _cached_caps = caps
    return caps


def resolve_encoder(
    target_codec: str,
    hw_accel: str,
    caps: HWAccelCaps | None = None,
) -> str:
    """Return the ffmpeg encoder name to use, falling back to software.

    Args:
        target_codec: "hevc" or "av1"
        hw_accel: "auto", "qsv", "vaapi", "nvenc", or "none"
        caps: Pre-detected capabilities (auto-detected if *None*)
    """
    if hw_accel == "none":
        return SW_HEVC_ENCODER if target_codec == "hevc" else SW_AV1_ENCODER

    if caps is None:
        caps = detect_hw_capabilities()

    encoder_map = HW_HEVC_ENCODERS if target_codec == "hevc" else HW_AV1_ENCODERS
    encoder_list = caps.hevc_encoders if target_codec == "hevc" else caps.av1_encoders
    sw_fallback = SW_HEVC_ENCODER if target_codec == "hevc" else SW_AV1_ENCODER

    if hw_accel == "auto":
        # Prefer QSV > VAAPI > NVENC > software
        for method in ("qsv", "vaapi", "nvenc"):
            enc = encoder_map.get(method, "")
            if enc in encoder_list:
                return enc
        return sw_fallback

    # Explicit method requested
    enc = encoder_map.get(hw_accel, "")
    if enc in encoder_list:
        return enc

    logger.warning(
        "Requested hw_accel=%s but %s encoder not available — falling back to software",
        hw_accel,
        enc or hw_accel,
    )
    return sw_fallback


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ffmpeg_encoders() -> str:
    """Run ``ffmpeg -encoders`` and return stdout."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return result.stdout
    except (subprocess.SubprocessError, FileNotFoundError):
        logger.warning("Could not list ffmpeg encoders")
        return ""


def _detect_gpu_vendor() -> str:
    """Best-effort GPU vendor detection via /sys or lspci."""
    # Check sysfs for DRI device vendor
    for card in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
        vendor_path = card / "device" / "vendor"
        if vendor_path.exists():
            vendor_id = vendor_path.read_text().strip()
            if vendor_id == "0x8086":
                return "intel"
            if vendor_id in ("0x10de", "0x12d2"):
                return "nvidia"
            if vendor_id in ("0x1002", "0x1022"):
                return "amd"
    return ""


def _test_qsv_encoder(encoder: str) -> bool:
    """Test whether a specific QSV encoder can actually encode on this machine.

    Presence in ``ffmpeg -encoders`` only means the codec is compiled in.
    This probe runs a 1-frame encode to verify the GPU supports it at runtime.
    For example, av1_qsv is compiled into FFmpeg but is unsupported on Xe-LP
    iGPUs (Intel UHD 7xx / 12th–13th gen integrated graphics).  The frame is
    10-bit (p010) to match the default main10 job.
    """
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-init_hw_device",
                "qsv=hw",
                "-filter_hw_device",
                "hw",
                "-f",
                "lavfi",
                "-i",
                "nullsrc=s=256x256:d=0.1",
                "-vf",
                "format=p010le,hwupload=extra_hw_frames=64",
                "-frames:v",
                "1",
                "-c:v",
                encoder,
                "-global_quality",
                "28",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return result.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def _test_vaapi_encoder(encoder: str, device: str) -> bool:
    """Test whether a VAAPI encoder can actually encode on *device*.

    Mirrors :func:`_test_qsv_encoder`: a 1-frame encode catches both a
    missing/broken VA driver and encoders the GPU does not support.
    """
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-init_hw_device",
                f"vaapi=hw:{device}",
                "-filter_hw_device",
                "hw",
                "-f",
                "lavfi",
                "-i",
                "nullsrc=s=256x256:d=0.1",
                "-vf",
                # 10-bit, CQP: the same surface format and rate control as
                # _build_vaapi_command uses for a default (main10) job.
                "format=p010,hwupload",
                "-frames:v",
                "1",
                "-c:v",
                encoder,
                "-rc_mode",
                "CQP",
                "-qp",
                "28",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return result.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def _log_caps(caps: HWAccelCaps) -> None:
    """Log a summary of detected capabilities."""
    if not caps.render_devices:
        logger.info("HW accel: no render devices found — software encoding only")
        return

    methods = []
    if caps.qsv_available:
        methods.append("QSV")
    if caps.vaapi_available:
        methods.append("VAAPI")
    if caps.nvenc_available:
        methods.append("NVENC")

    logger.info(
        "HW accel: vendor=%s devices=%s methods=[%s] hevc=%s av1=%s",
        caps.gpu_vendor,
        caps.render_devices,
        ", ".join(methods) or "none",
        caps.hevc_encoders,
        caps.av1_encoders,
    )
