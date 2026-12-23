"""Tests for Dolby Vision retention on VA-API (Profile 8 sources).

Covers the opt-in gate (``retain_dv`` + ``hevc_vaapi``), the encode command,
the stage runner (real subprocesses), every verification/abort path of the
pipeline, and ``VideoConverter.convert`` end to end with the external tools
mocked.  No GPU, ``dovi_tool`` or ``mkvmerge`` is needed: the pipeline's tool
invocations are replaced by recorders that create the files each stage would.
"""

from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.utils.anime_detect import ContentType
from backend.utils.config import VideoConfig
from backend.utils.ffprobe import (
    AttachmentStream,
    AudioStream,
    MediaInfo,
    SubtitleStream,
    VideoStream,
)
from backend.utils.hwaccel import HWAccelCaps
from backend.workers import _dv_vaapi
from backend.workers._dv_vaapi import DVVaapiError
from backend.workers._progress import CancelledError
from backend.workers.video import VideoConverter

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _video(**overrides) -> VideoStream:
    fields = {
        "index": 0,
        "codec_name": "hevc",
        "codec_long_name": "HEVC",
        "profile": "Main 10",
        "width": 3840,
        "height": 2160,
        "pix_fmt": "yuv420p10le",
        "bit_depth": 10,
        "frame_rate": "24000/1001",
        "duration": 100.0,
        "bitrate": 50_000_000,
        "color_primaries": "bt2020",
        "color_trc": "smpte2084",
        "color_space": "bt2020nc",
        "is_dolby_vision": True,
        "dv_profile": 8,
        "dv_bl_signal_compatibility_id": 1,
    }
    fields.update(overrides)
    return VideoStream(**fields)


def _audio(codec: str, language: str) -> AudioStream:
    return AudioStream(
        index=1,
        codec_name=codec,
        codec_long_name=codec,
        profile=None,
        channels=6,
        channel_layout="5.1",
        sample_rate=48000,
        bitrate=None,
        language=language,
        title=None,
        is_default=False,
        is_forced=False,
    )


def _subtitle(codec: str, language: str) -> SubtitleStream:
    return SubtitleStream(
        index=2,
        codec_name=codec,
        language=language,
        title=None,
        is_default=False,
        is_forced=False,
        is_hearing_impaired=False,
    )


def _info(path: Path, **overrides) -> MediaInfo:
    fields = {
        "path": path,
        "format_name": "matroska,webm",
        "duration": 100.0,
        "size": 1000,
        "bitrate": 50_000_000,
        "video_streams": [_video()],
        "audio_streams": [_audio("eac3", "eng"), _audio("ac3", "ita")],
        "subtitle_streams": [_subtitle("hdmv_pgs_subtitle", "eng")],
        "attachment_streams": [AttachmentStream(index=3, codec_name="ttf")],
        "chapters": [{"id": 1}, {"id": 2}],
    }
    fields.update(overrides)
    return MediaInfo(**fields)


def _converter(hw_accel: str = "vaapi", **config) -> VideoConverter:
    cfg = VideoConfig(codec="hevc", hw_accel=hw_accel, anime_auto_detect=False, **config)
    caps = HWAccelCaps(
        render_devices=["/dev/dri/renderD128"],
        vaapi_available=True,
        hevc_encoders=["hevc_vaapi", "libx265"],
        vaapi_devices={"hevc_vaapi": "/dev/dri/renderD128"},
    )
    return VideoConverter(config=cfg, hw_accel=hw_accel, hw_caps=caps)


@pytest.fixture
def tools_present(monkeypatch):
    """Pretend dovi_tool and mkvmerge are installed."""
    monkeypatch.setattr(_dv_vaapi.shutil, "which", lambda name: f"/usr/bin/{name}")


def _preflight(
    video=None, options=None, *, downscale=False, pix_fmt="yuv420p10le", profile="main10"
):
    return _dv_vaapi.preflight_error(
        video or _video(),
        options,
        would_downscale=downscale,
        pix_fmt=pix_fmt,
        profile=profile,
    )


# ---------------------------------------------------------------------------
# Preflight: Profile 8 only, no tone-map / downscale, 10-bit, tools present
# ---------------------------------------------------------------------------


def test_preflight_accepts_profile_8_source(tools_present):
    """A Profile 8 source at original resolution on a 10-bit config is accepted."""
    assert _preflight() is None


@pytest.mark.parametrize("dv_profile", [None, 5, 7])
def test_preflight_rejects_everything_but_profile_8(tools_present, dv_profile):
    """Profile 5/7 (and DV detected only by codec tag) are rejected, not silently mishandled."""
    error = _preflight(_video(dv_profile=dv_profile))
    assert error is not None
    assert "Profile 8.1 only" in error


def test_preflight_rejects_tone_mapping(tools_present):
    """SDR tone-mapping and Dolby Vision retention are mutually exclusive."""
    assert "tone-mapping" in (_preflight(options={"strip_hdr": True}) or "")


def test_preflight_rejects_downscale(tools_present):
    """RPU L5 offsets are relative to the source raster, so no downscale."""
    assert "original resolution" in (_preflight(downscale=True) or "")


@pytest.mark.parametrize("frame_rate", ["", "0/1"])
def test_preflight_requires_declared_frame_rate(tools_present, frame_rate):
    """The mux re-applies the source frame rate, so it must be declared."""
    assert "frame rate" in (_preflight(_video(frame_rate=frame_rate)) or "")


def test_preflight_requires_10_bit_output(tools_present):
    """Dolby Vision needs a 10-bit output surface."""
    assert "10-bit" in (_preflight(pix_fmt="yuv420p", profile="main") or "")


def test_preflight_reports_missing_tools(monkeypatch):
    """dovi_tool and mkvmerge are checked up front, before any I/O."""
    monkeypatch.setattr(_dv_vaapi.shutil, "which", lambda name: None)
    error = _preflight() or ""
    assert "dovi_tool" in error
    assert "mkvmerge" in error


# ---------------------------------------------------------------------------
# Encode command
# ---------------------------------------------------------------------------


def _encode_cmd(conv=None, options=None, video=None):
    conv = conv or _converter()
    return conv._build_vaapi_dv_video_command(
        "in.mkv", "out.hevc", ContentType.LIVE_ACTION, video or _video(), options
    )


def test_encode_command_is_video_only_raw_hevc_cqp():
    """Stage 2 encodes video only, as CQP, to a raw HEVC stream on the output path."""
    cmd = _encode_cmd()
    assert cmd[-3:] == ["-f", "hevc", "out.hevc"]
    assert "hevc_vaapi" in cmd
    assert cmd[cmd.index("-rc_mode") + 1] == "CQP"
    for flag in ("-an", "-sn", "-dn"):
        assert flag in cmd
    assert cmd[cmd.index("-map") + 1] == "0:v:0"


def test_encode_command_keeps_one_frame_per_input_frame():
    """cfr/-r could duplicate or drop frames and silently shift the RPUs."""
    cmd = _encode_cmd()
    assert cmd[cmd.index("-fps_mode") + 1] == "passthrough"
    assert "-r" not in cmd
    assert "fps=" not in cmd[cmd.index("-filter:v:0") + 1]


def test_software_dolby_vision_rate_for_container_and_raw_base_layer():
    """Retain the source rate and keep the raw Profile 7 base layer on its separate path."""
    worker = _converter(hw_accel="none")
    video = _video(frame_rate="24000/1001")
    cmd = worker._build_ffmpeg_command(
        "in.mkv", "out.mkv", ContentType.LIVE_ACTION, video, dv_passthrough=True
    )
    assert cmd[cmd.index("-vf") + 1].startswith("fps=fps=24000/1001,")
    assert cmd[cmd.index("-fps_mode") + 1] == "passthrough"
    assert cmd[cmd.index("-dolbyvision") + 1] == "1"
    assert "-r" not in cmd

    raw = worker._build_ffmpeg_command(
        "in.mkv",
        "out.mkv",
        ContentType.LIVE_ACTION,
        video,
        dv_passthrough=True,
        dv_bl_input="base.hevc",
    )
    assert raw[raw.index("-framerate") + 1] == "24000/1001"
    assert raw[raw.index("-fps_mode") + 1] == "cfr"
    assert raw[raw.index("-r") + 1] == "24000/1001"


def test_encode_command_uses_10_bit_surface_and_source_colour_tags():
    """Frames are uploaded as p010 and the source colour signalling is kept."""
    cmd = _encode_cmd()
    vf = cmd[cmd.index("-filter:v:0") + 1]
    assert vf.endswith("format=p010,hwupload")
    assert cmd[cmd.index("-color_trc") + 1] == "smpte2084"
    assert cmd[cmd.index("-color_primaries") + 1] == "bt2020"


def test_encode_command_quality_defaults_to_configured_vaapi_value():
    """Without an override the configured VAAPI quality is used as the QP."""
    conv = _converter()
    cmd = _encode_cmd(conv)
    assert cmd[cmd.index("-qp") + 1] == str(conv.config.vaapi_live_action_quality)


def test_encode_command_crf_override_sets_qp():
    """The per-job crf override is the CQP value, as on the other VAAPI path."""
    cmd = _encode_cmd(options={"crf": 23})
    assert cmd[cmd.index("-qp") + 1] == "23"


def test_encode_command_uses_detected_render_device():
    """The detected render device is used rather than a hard-coded one."""
    conv = _converter()
    conv.hw_caps = HWAccelCaps(
        render_devices=["/dev/dri/renderD128", "/dev/dri/renderD129"],
        vaapi_available=True,
        hevc_encoders=["hevc_vaapi", "libx265"],
        vaapi_devices={"hevc_vaapi": "/dev/dri/renderD129"},
    )
    cmd = _encode_cmd(conv)
    assert "vaapi=hw:/dev/dri/renderD129" in cmd


# ---------------------------------------------------------------------------
# Stage runner (real subprocesses)
# ---------------------------------------------------------------------------


def _run(stages, **kwargs):
    defaults = {
        "label": "stage",
        "cancel_event": None,
        "log_cb": None,
        "progress_callback": None,
        "detail_callback": None,
        "pulse_progress": 0.0,
    }
    defaults.update(kwargs)
    _dv_vaapi.run_tool_pipeline(stages, **defaults)


def test_runner_chains_two_commands_through_a_pipe(tmp_path):
    """Two stages are connected stdout -> stdin and both run to completion."""
    out = tmp_path / "out.txt"
    _run([["printf", "hello"], ["sh", "-c", f"cat > {out}"]])
    assert out.read_text() == "hello"


def test_runner_reports_the_failing_stage_and_its_stderr():
    """A failing stage raises DVVaapiError carrying its return code and stderr tail."""
    with pytest.raises(DVVaapiError, match=r"stage: sh exited with 3: boom"):
        _run([["sh", "-c", "echo boom >&2; exit 3"]])


def test_runner_reports_the_consumer_when_both_stages_fail():
    """When a consumer dies the producer's exit is a symptom; report the consumer."""
    stages = [["sh", "-c", "echo producer >&2; exit 1"], ["sh", "-c", "echo consumer >&2; exit 2"]]
    with pytest.raises(DVVaapiError, match="consumer"):
        _run(stages)


def test_runner_accepts_extra_return_codes():
    """A warnings-only exit code (mkvmerge returns 1) must not fail the stage."""
    _run([["sh", "-c", "exit 1"]], ok_returncodes=(0, 1))
    with pytest.raises(DVVaapiError):
        _run([["sh", "-c", "exit 2"]], ok_returncodes=(0, 1))


def test_runner_reports_a_missing_binary():
    """A missing executable is reported as a DVVaapiError, not an OSError."""
    with pytest.raises(DVVaapiError, match="cannot start"):
        _run([["definitely-not-a-real-binary-xyz"]])


def test_runner_cancel_kills_the_process_and_raises():
    """A set cancel event kills the running stage and raises CancelledError."""
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CancelledError):
        _run([["sleep", "30"]], cancel_event=cancel)


def test_runner_enforces_the_stage_deadline():
    """A stage exceeding its deadline is killed and reported as timed out."""
    with pytest.raises(DVVaapiError, match="timed out"):
        _run([["sleep", "30"]], deadline_secs=0)


def test_runner_pulses_progress_so_the_watchdog_stays_quiet():
    """Long stages pulse the progress callback to keep the stale-job watchdog quiet."""
    progress = MagicMock()
    _run([["sleep", "3"]], progress_callback=progress, pulse_progress=42.0)
    progress.assert_called_with(42.0)


# ---------------------------------------------------------------------------
# ffprobe/mkvmerge helpers
# ---------------------------------------------------------------------------


def _completed(stdout: str = "", returncode: int = 0, stderr: str = ""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def test_count_video_packets_parses_ffprobe_output(monkeypatch, tmp_path):
    """The ffprobe csv output (with its trailing comma) is parsed to an int."""
    monkeypatch.setattr(_dv_vaapi, "_capture_process", lambda *a, **k: _completed("198842,\n"))
    assert _dv_vaapi.count_video_packets(tmp_path / "x.hevc") == 198842


def test_count_video_packets_fails_loudly(monkeypatch, tmp_path):
    """An ffprobe failure raises instead of returning a bogus count."""
    monkeypatch.setattr(
        _dv_vaapi, "_capture_process", lambda *a, **k: _completed("", 1, "no such file")
    )
    with pytest.raises(DVVaapiError, match="cannot count video packets"):
        _dv_vaapi.count_video_packets(tmp_path / "x.hevc")


def test_first_frame_hdr_sei_keeps_only_static_hdr_blocks(monkeypatch):
    """Only mastering display and content light level side data are compared."""
    payload = (
        '{"frames": [{"side_data_list": ['
        '{"side_data_type": "Mastering display metadata", "max_luminance": "40000000/10000"},'
        '{"side_data_type": "Content light level metadata", "max_content": 500},'
        '{"side_data_type": "Dolby Vision RPU Data", "x": 1}]}]}'
    )
    monkeypatch.setattr(_dv_vaapi, "_capture_process", lambda *a, **k: _completed(payload))
    sei = _dv_vaapi.first_frame_hdr_sei("x.mkv")
    assert sei == {
        "Mastering display metadata:max_luminance": "40000000/10000",
        "Content light level metadata:max_content": "500",
    }


def test_first_frame_hdr_sei_tolerates_garbage(monkeypatch):
    """Unparsable ffprobe output yields an empty mapping, not an exception."""
    monkeypatch.setattr(_dv_vaapi, "_capture_process", lambda *a, **k: _completed("not json"))
    assert _dv_vaapi.first_frame_hdr_sei("x.mkv") is None


@pytest.mark.parametrize(
    ("tracks", "expected"),
    [
        ([{"type": "video", "properties": {"minimum_timestamp": 42_000_000}}], 42),
        ([{"type": "video", "properties": {}}], 0),
        ([{"type": "audio", "properties": {"minimum_timestamp": 9_000_000}}], 0),
    ],
)
def test_source_video_start_offset(monkeypatch, tracks, expected):
    """The video track's minimum timestamp becomes the mux --sync offset in ms."""
    import json

    monkeypatch.setattr(
        _dv_vaapi, "_capture_process", lambda *a, **k: _completed(json.dumps({"tracks": tracks}))
    )
    assert _dv_vaapi.source_video_start_ms("x.mkv") == expected


# ---------------------------------------------------------------------------
# verify_output: every mismatch aborts before the original can be replaced
# ---------------------------------------------------------------------------


@pytest.fixture
def verify_env(monkeypatch, tmp_path):
    """verify_output wired to a fake ffprobe; returns a callable taking overrides."""
    src_info = _info(tmp_path / "src.mkv")
    out = {"info": _info(tmp_path / "out.mkv")}
    sei = {"src": {"Mastering display metadata:max_luminance": "4000"}}
    sei["out"] = dict(sei["src"])
    packets = {"n": 100}
    monkeypatch.setattr(
        _dv_vaapi,
        "first_frame_hdr_sei",
        lambda path, **kwargs: sei["out"] if "out" in path else sei["src"],
    )
    monkeypatch.setattr(_dv_vaapi, "count_video_packets", lambda path, **kwargs: packets["n"])
    ffprobe = SimpleNamespace(
        get_file_info_cancellable=lambda path, cancel, heartbeat=None: out["info"]
    )

    def verify(rpu_frames=100, mux_title=None):
        _dv_vaapi.verify_output(
            ffprobe,
            str(tmp_path / "src.mkv"),
            tmp_path / "out.mkv",
            src_info.primary_video,
            src_info,
            rpu_frames,
            mux_title=mux_title,
        )

    return SimpleNamespace(
        verify=verify, out=out, src_info=src_info, sei=sei, packets=packets, tmp=tmp_path
    )


def test_verify_accepts_a_faithful_output(verify_env):
    """An output matching the source on every checked property passes."""
    verify_env.verify()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda e: e.out.update(
                info=_info(
                    e.tmp / "o", video_streams=[_video(dv_profile=None, is_dolby_vision=False)]
                )
            ),
            "Dolby Vision Profile 8",
        ),
        (
            lambda e: e.out.update(info=_info(e.tmp / "o", video_streams=[_video(dv_profile=7)])),
            "Dolby Vision Profile 8",
        ),
        (
            lambda e: e.out.update(
                info=_info(e.tmp / "o", video_streams=[_video(width=1920, height=1080)])
            ),
            "resolution",
        ),
        (
            lambda e: e.out.update(info=_info(e.tmp / "o", video_streams=[_video(bit_depth=8)])),
            "8-bit",
        ),
        (
            lambda e: e.out.update(
                info=_info(e.tmp / "o", video_streams=[_video(color_trc="bt709")])
            ),
            "colour signalling",
        ),
        (lambda e: e.out.update(info=_info(e.tmp / "o", duration=90.0)), "duration"),
        (
            lambda e: e.out.update(info=_info(e.tmp / "o", audio_streams=[_audio("eac3", "eng")])),
            "audio tracks",
        ),
        (lambda e: e.out.update(info=_info(e.tmp / "o", subtitle_streams=[])), "subtitle tracks"),
        (lambda e: e.out.update(info=_info(e.tmp / "o", attachment_streams=[])), "attachments"),
        (lambda e: e.out.update(info=_info(e.tmp / "o", chapters=[])), "chapters"),
        (lambda e: e.sei.update(out={}), "HDR10 static metadata"),
        (lambda e: e.packets.update(n=99), "video packets"),
    ],
)
def test_verify_rejects_each_kind_of_mismatch(verify_env, change, message):
    """Each checked property, when different, aborts before the original can be replaced."""
    change(verify_env)
    with pytest.raises(DVVaapiError, match=message):
        verify_env.verify()


def test_verify_rejects_an_unreadable_output(verify_env):
    """A muxed file ffprobe cannot read is rejected."""
    verify_env.out["info"] = None
    with pytest.raises(DVVaapiError, match="cannot analyse"):
        verify_env.verify()


def test_verify_skips_hdr_comparison_when_source_has_no_hdr_sei(verify_env):
    """A source without static HDR10 SEI has nothing to compare."""
    verify_env.sei.update(src={}, out={})
    verify_env.verify()


# ---------------------------------------------------------------------------
# Pipeline orchestration (tools mocked, stage order and abort paths)
# ---------------------------------------------------------------------------


class _Pipeline:
    """Recorder standing in for ffmpeg/dovi_tool/mkvmerge and the probes."""

    def __init__(self, monkeypatch, tmp_path):
        self.calls: list[str] = []
        self.stages: list[list[list[str]]] = []
        self.rpu_info = "Summary:\n  Frames: 120\n  Profile: 8\n"
        self.enc_frames = 120
        self.roundtrip_identical = True
        self.encode_rc = 0
        self.start_ms = 0
        self.free_bytes = 10**12
        self.tmp = tmp_path

        monkeypatch.setattr(_dv_vaapi, "run_tool_pipeline", self._run_tool)
        self.cfr = True
        monkeypatch.setattr(_dv_vaapi, "source_is_cfr", self._cfr)
        monkeypatch.setattr(_dv_vaapi, "run_ffmpeg_with_progress", self._encode)
        monkeypatch.setattr(
            _dv_vaapi, "count_video_packets", lambda path, **kwargs: self._count(path)
        )
        monkeypatch.setattr(_dv_vaapi, "verify_output", self._verify)
        monkeypatch.setattr(_dv_vaapi, "source_video_start_ms", lambda f, **kwargs: self.start_ms)
        monkeypatch.setattr(
            _dv_vaapi,
            "_capture_process",
            lambda *a, **k: _completed(self.rpu_info),
        )
        monkeypatch.setattr(
            _dv_vaapi.shutil,
            "disk_usage",
            lambda p: SimpleNamespace(total=0, used=0, free=self.free_bytes),
        )

    def _run_tool(self, stages, **kwargs):
        self.stages.append(stages)
        first = stages[0][0]
        if first == "ffmpeg":
            out = Path(stages[-1][-1])
            self.calls.append("round-trip" if out.name == "output.rpu.bin" else "extract-rpu")
            out.write_bytes(
                b"RPU" if out.name == "source.rpu.bin" or self.roundtrip_identical else b"XXX"
            )
        elif first == "dovi_tool":
            self.calls.append("inject-rpu")
            Path(stages[0][-1]).write_bytes(b"dv")
        elif first == "mkvmerge":
            self.calls.append("mux")
            Path(stages[0][3]).write_bytes(b"mkv")

    def _cfr(self, *args, **kwargs):
        self.calls.append("cfr-check")
        return self.cfr

    def _encode(self, cmd, **kwargs):
        self.calls.append("encode")
        if self.encode_rc == 0:
            Path(cmd[-1]).write_bytes(b"hevc")
        return self.encode_rc, "ffmpeg: Conversion failed"

    def _count(self, path):
        return self.enc_frames

    def _verify(self, *args, **kwargs):
        self.calls.append("verify")

    def run(self, *, title="Film", log_cb=None, progress=None, video=None):
        temp_dir = self.tmp / "job"
        temp_dir.mkdir(exist_ok=True)
        info = _info(self.tmp / "src.mkv", size=1000)
        _dv_vaapi.run_pipeline(
            "/media/src.mkv",
            temp_dir / "out.mkv",
            temp_dir,
            video or info.primary_video,
            info,
            SimpleNamespace(),
            build_encode_cmd=lambda out: ["ffmpeg", "-i", "x", out],
            title=title,
            job_timeout=None,
            cancel_event=None,
            log_cb=log_cb,
            progress_callback=progress,
            detail_callback=None,
        )
        return temp_dir


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    """Recorder replacing the external tools for the orchestration tests."""
    return _Pipeline(monkeypatch, tmp_path)


def test_pipeline_runs_every_stage_in_order_and_cleans_up(pipeline):
    """Stages run in order, the output lands at temp_file and the intermediates are removed."""
    progress = MagicMock()
    temp_dir = pipeline.run(progress=progress)
    assert pipeline.calls == [
        "cfr-check",
        "extract-rpu",
        "encode",
        "inject-rpu",
        "mux",
        "verify",
        "round-trip",
    ]
    assert (temp_dir / "out.mkv").exists()
    assert not (temp_dir / "dv-vaapi").exists()  # intermediates removed
    progress.assert_any_call(99.0)


def test_pipeline_rejects_vfr_before_reading_the_source_for_rpus(pipeline):
    """A VFR source is refused before the full-file RPU extraction runs."""
    pipeline.cfr = False
    with pytest.raises(DVVaapiError, match="variable-frame-rate"):
        pipeline.run()
    assert pipeline.calls == ["cfr-check"]


def test_pipeline_warns_that_hdr10_plus_is_dropped(pipeline):
    """HDR10+ is not carried through (as on every encode path); the job log says so."""
    log = MagicMock()
    pipeline.run(log_cb=log, video=_video(is_hdr10_plus=True))
    assert any(
        call.args[1] == "warning" and "HDR10+" in call.args[2] for call in log.call_args_list
    )
    assert "round-trip" in pipeline.calls  # a warning, not a rejection


def test_pipeline_muxes_new_video_with_original_everything_else(pipeline):
    """The mux takes the new video and everything else from the original."""
    pipeline.start_ms = 0
    pipeline.run(title="My Film")
    mux = next(s[0] for s in pipeline.stages if s[0][0] == "mkvmerge")
    assert mux[mux.index("--title") + 1] == "My Film"
    assert mux[mux.index("--default-duration") + 1] == "0:24000/1001p"
    assert "--sync" not in mux
    assert mux[-3].endswith("video.vaapi.dv.hevc")
    assert mux[-2:] == ["--no-video", "/media/src.mkv"]


def test_pipeline_preserves_a_nonzero_video_start_offset(pipeline):
    """A source video track that starts late keeps its offset against the audio."""
    pipeline.start_ms = 250
    pipeline.run()
    mux = next(s[0] for s in pipeline.stages if s[0][0] == "mkvmerge")
    assert mux[mux.index("--sync") + 1] == "0:250"


def test_pipeline_aborts_before_injecting_on_frame_rpu_mismatch(pipeline):
    """A decoder that skipped frames stops the job before the RPUs can be misaligned."""
    pipeline.enc_frames = 118  # decoder skipped two frames
    with pytest.raises(DVVaapiError, match=r"frame/RPU mismatch: 118 encoded frames vs 120 RPUs"):
        pipeline.run()
    assert "inject-rpu" not in pipeline.calls
    assert "mux" not in pipeline.calls


@pytest.mark.parametrize("profile", [5, 7])
def test_pipeline_rejects_non_profile_8_rpu_data(pipeline, profile):
    """RPUs that are not Profile 8 stop the job before the GPU encode."""
    pipeline.rpu_info = f"Frames: 120\nProfile: {profile}\n"
    with pytest.raises(DVVaapiError, match="unexpected RPU data"):
        pipeline.run()
    assert "encode" not in pipeline.calls  # fails before the expensive GPU stage


@pytest.mark.parametrize("info", ["", "garbage", "Frames: 0\nProfile: 8\n"])
def test_pipeline_rejects_unreadable_or_empty_rpu_summary(pipeline, info):
    """A missing or empty RPU summary stops the job before the GPU encode."""
    pipeline.rpu_info = info
    with pytest.raises(DVVaapiError):
        pipeline.run()
    assert "encode" not in pipeline.calls


def test_pipeline_reports_encode_failure_without_injecting(pipeline):
    """An ffmpeg failure surfaces its summary and nothing is injected."""
    pipeline.encode_rc = 1
    with pytest.raises(DVVaapiError, match="Conversion failed"):
        pipeline.run()
    assert pipeline.calls == ["cfr-check", "extract-rpu", "encode"]


def test_pipeline_refuses_when_the_temp_dir_is_too_small(pipeline):
    """Free space below the source size aborts before any stage runs."""
    pipeline.free_bytes = 10  # source is 1000 bytes
    with pytest.raises(DVVaapiError, match="not enough free space"):
        pipeline.run()
    assert pipeline.calls == []


def test_pipeline_rejects_rpus_that_do_not_survive_the_round_trip(pipeline):
    """RPUs read back from the muxed file must equal the source RPUs."""
    pipeline.roundtrip_identical = False
    with pytest.raises(DVVaapiError, match="differ from the source RPUs"):
        pipeline.run()
    assert pipeline.calls[-1] == "round-trip"


def test_pipeline_propagates_verification_failures(pipeline, monkeypatch):
    """A structural verification failure stops the job before the round trip."""

    def fail(*args, **kwargs):
        raise DVVaapiError("verification failed: chapters 0 != 2")

    monkeypatch.setattr(_dv_vaapi, "verify_output", fail)
    with pytest.raises(DVVaapiError, match="chapters"):
        pipeline.run()
    assert "round-trip" not in pipeline.calls


# ---------------------------------------------------------------------------
# VideoConverter.convert: gating, error reporting, original left untouched
# ---------------------------------------------------------------------------


def _convert(tmp_path, monkeypatch, *, conv=None, video=None, options=None, run_pipeline=None):
    conv = conv or _converter()
    source = tmp_path / "Film.mkv"
    source.write_bytes(b"ORIGINAL")
    info = _info(source, size=source.stat().st_size, video_streams=[video or _video()])
    conv.ffprobe = SimpleNamespace(get_file_info=lambda path: info)
    conv.get_volume_root = lambda _: str(tmp_path / "temp-root")
    monkeypatch.setattr(_dv_vaapi.shutil, "which", lambda name: f"/usr/bin/{name}")
    if run_pipeline is not None:
        monkeypatch.setattr(_dv_vaapi, "run_pipeline", run_pipeline)
    result = conv.convert(
        str(source),
        encode_options=options or {"force_encode": True, "retain_dv": True},
        job_id="job",
    )
    return result, source


def test_convert_failure_leaves_original_and_removes_temp_dir(tmp_path, monkeypatch):
    """A failed pipeline reports the error, keeps the original and cleans the temp dir."""

    def failing(*args, **kwargs):
        raise DVVaapiError("frame/RPU mismatch: 1 encoded frames vs 2 RPUs")

    result, source = _convert(tmp_path, monkeypatch, run_pipeline=failing)
    assert not result.success
    assert (
        result.error
        == "Dolby Vision (VA-API) failed: frame/RPU mismatch: 1 encoded frames vs 2 RPUs"
    )
    assert source.read_bytes() == b"ORIGINAL"
    assert not list((tmp_path / "temp-root").glob(".remuxcode-temp-*"))


def test_convert_success_replaces_the_original_with_the_verified_output(tmp_path, monkeypatch):
    """A verified output replaces the original through safe_replace."""
    seen = {}

    def fake_pipeline(input_file, temp_file, temp_dir, video, info, ffprobe, **kwargs):
        seen["cmd"] = kwargs["build_encode_cmd"]("raw.hevc")
        temp_file.write_bytes(b"VERIFIED-DV-OUTPUT")

    result, source = _convert(tmp_path, monkeypatch, run_pipeline=fake_pipeline)
    assert result.success, result.error
    assert source.read_bytes() == b"VERIFIED-DV-OUTPUT"
    assert "hevc_vaapi" in seen["cmd"] and seen["cmd"][-1] == "raw.hevc"
    assert not list((tmp_path / "temp-root").glob(".remuxcode-temp-*"))


def test_convert_cancellation_propagates_as_a_failed_result(tmp_path, monkeypatch):
    """A cancelled job reports failure and leaves the original untouched."""

    def cancelled(*args, **kwargs):
        raise CancelledError("Job cancelled by user")

    result, source = _convert(tmp_path, monkeypatch, run_pipeline=cancelled)
    assert not result.success
    assert "cancelled" in (result.error or "").lower()
    assert source.read_bytes() == b"ORIGINAL"


@pytest.mark.parametrize("dv_profile", [5, 7, None])
def test_convert_rejects_other_dv_profiles_before_any_work(tmp_path, monkeypatch, dv_profile):
    """Non-Profile-8 sources fail in the gate, before temp dirs or tools are touched."""

    def must_not_run(*args, **kwargs):
        raise AssertionError("pipeline must not start")

    result, source = _convert(
        tmp_path,
        monkeypatch,
        video=_video(dv_profile=dv_profile),
        run_pipeline=must_not_run,
    )
    assert not result.success
    assert "Profile 8.1 only" in (result.error or "")
    assert source.read_bytes() == b"ORIGINAL"
    assert not (tmp_path / "temp-root").exists()


def test_convert_rejects_downscale_with_dv(tmp_path, monkeypatch):
    """Combining retain_dv with a downscale is rejected up front."""
    result, _ = _convert(
        tmp_path,
        monkeypatch,
        options={"force_encode": True, "retain_dv": True, "target_resolution": "1080p"},
    )
    assert not result.success
    assert "original resolution" in (result.error or "")


def test_retain_dv_is_required_to_enter_the_vaapi_dv_path(tmp_path, monkeypatch):
    """Without retain_dv a VA-API job takes the normal path and never touches dovi_tool."""

    def must_not_run(*args, **kwargs):
        raise AssertionError("DV pipeline must be opt-in")

    monkeypatch.setattr(VideoConverter, "_build_ffmpeg_command", lambda self, *a, **k: ["ffmpeg"])
    monkeypatch.setattr(
        "backend.workers.video.run_ffmpeg_with_progress",
        lambda cmd, **k: (1, "ffmpeg stub"),
    )
    result, _ = _convert(
        tmp_path,
        monkeypatch,
        options={"force_encode": True},
        run_pipeline=must_not_run,
    )
    assert not result.success
    assert "Dolby Vision (VA-API)" not in (result.error or "")


@pytest.mark.parametrize("hw_accel", ["qsv", "nvenc"])
def test_convert_still_rejects_retain_dv_on_other_hardware_encoders(
    tmp_path, monkeypatch, hw_accel
):
    """QSV and NVENC keep their explicit rejection (they cannot carry RPUs)."""
    conv = _converter(hw_accel=hw_accel)
    conv.hw_caps = HWAccelCaps(
        render_devices=["/dev/dri/renderD128"],
        hevc_encoders=[f"hevc_{hw_accel}", "libx265"],
    )
    result, source = _convert(tmp_path, monkeypatch, conv=conv)
    assert not result.success
    assert "software (libx265) or VA-API" in (result.error or "")
    assert source.read_bytes() == b"ORIGINAL"


def test_preflight_rejects_profile_8_without_hdr10_compatibility(tools_present):
    """Only Profile 8.1 (compatibility ID 1) is accepted."""
    error = _preflight(_video(dv_bl_signal_compatibility_id=0))
    assert error is not None
    assert "compatibility ID 1" in error


def test_source_is_cfr_accepts_24000_1001_packet_pts_quantized_to_milliseconds(
    monkeypatch, tmp_path
):
    """41/42 ms packet deltas are CFR when the MKV time base is 1 ms."""
    import json

    from backend.workers._dv_vaapi import source_is_cfr

    payload = json.dumps(
        {
            "streams": [{"avg_frame_rate": "24000/1001", "time_base": "1/1000"}],
            "packets": [{"pts": pts} for pts in [0, 41, 83, 125, 166, 208]],
        }
    )
    calls = []
    monkeypatch.setattr(
        _dv_vaapi,
        "_capture_process",
        lambda cmd, **kwargs: (calls.append(cmd) or _completed(payload)),
    )
    assert source_is_cfr(
        str(tmp_path / "cfr.mkv"), cancel_event=None, progress_callback=None, detail_callback=None
    )
    assert "-show_packets" in calls[0]
    assert "-show_frames" not in calls[0]


def test_source_is_cfr_rejects_variable_packet_pts(monkeypatch, tmp_path):
    """A 2-frame PTS gap is rejected even when the average frame rate says CFR."""
    import json

    from backend.workers._dv_vaapi import source_is_cfr

    payload = json.dumps(
        {
            "streams": [{"avg_frame_rate": "24000/1001", "time_base": "1/1000"}],
            "packets": [{"pts": pts} for pts in [0, 42, 84, 126, 210]],
        }
    )
    monkeypatch.setattr(_dv_vaapi, "_capture_process", lambda *a, **k: _completed(payload))
    assert not source_is_cfr(
        str(tmp_path / "vfr.mkv"), cancel_event=None, progress_callback=None, detail_callback=None
    )


def test_source_is_cfr_rejects_missing_packet_pts(monkeypatch, tmp_path):
    """An absent PTS fails closed rather than silently skipping the packet."""
    import json

    from backend.workers._dv_vaapi import source_is_cfr

    payload = json.dumps(
        {
            "streams": [{"avg_frame_rate": "24000/1001", "time_base": "1/1000"}],
            "packets": [{"pts": 0}, {}, {"pts": 83}],
        }
    )
    monkeypatch.setattr(_dv_vaapi, "_capture_process", lambda *a, **k: _completed(payload))
    with pytest.raises(DVVaapiError, match="missing PTS"):
        source_is_cfr(
            str(tmp_path / "missing-pts.mkv"),
            cancel_event=None,
            progress_callback=None,
            detail_callback=None,
        )


def test_first_frame_hdr_probe_failure_is_not_treated_as_no_metadata(monkeypatch):
    """An ffprobe error is distinguished from a valid probe with no HDR SEI."""
    from backend.workers._dv_vaapi import first_frame_hdr_sei

    class Result:
        returncode = 1
        stdout = "{}"
        stderr = "ffprobe failed"

    monkeypatch.setattr(
        _dv_vaapi, "_capture_process", lambda *a, **k: _completed("{}", 1, "ffprobe failed")
    )
    assert first_frame_hdr_sei("input.mkv") is None


def test_verify_rejects_profile_8_without_hdr10_compatibility(verify_env):
    """The output record must also identify HDR10 compatibility ID 1."""
    verify_env.out["info"] = _info(
        verify_env.tmp / "out",
        video_streams=[_video(dv_bl_signal_compatibility_id=0)],
    )
    with pytest.raises(DVVaapiError, match="compatibility ID 1"):
        verify_env.verify()


def test_capture_process_honours_cancel_during_verification():
    """Finite verification subprocesses are cancellable instead of blocking in run()."""
    event = threading.Event()
    timer = threading.Timer(0.1, event.set)
    timer.start()
    try:
        with pytest.raises(CancelledError):
            _dv_vaapi._capture_process(
                [sys.executable, "-c", "import time; time.sleep(20)"],
                timeout=60,
                cancel_event=event,
            )
    finally:
        timer.cancel()


def test_verify_rejects_changed_frame_rate(verify_env):
    """Output frame rate is checked against the source rather than assumed."""
    verify_env.out["info"] = _info(
        verify_env.tmp / "out", video_streams=[_video(frame_rate="25/1")]
    )
    with pytest.raises(DVVaapiError, match="frame rate"):
        verify_env.verify()


def test_verify_rejects_changed_track_flags(verify_env):
    """Default track flags are covered by stream preservation checks."""
    changed_audio = _audio("eac3", "eng")
    changed_audio.is_default = True
    verify_env.out["info"] = _info(verify_env.tmp / "out", audio_streams=[changed_audio])
    with pytest.raises(DVVaapiError, match="audio tracks"):
        verify_env.verify()


def test_verify_rejects_same_count_chapter_metadata_change(verify_env):
    """Chapter details are compared, not merely the chapter count."""
    verify_env.out["info"] = _info(verify_env.tmp / "out", chapters=[{"id": 1}, {"id": 3}])
    with pytest.raises(DVVaapiError, match="chapters"):
        verify_env.verify()


def test_ffprobe_parser_reads_dv_compatibility_id():
    """The Profile 8.1 gate consumes ffprobe's DOVI configuration record."""
    from backend.utils.ffprobe import FFProbe

    video = FFProbe()._parse_video_stream(
        {
            "index": 0,
            "codec_name": "hevc",
            "width": 3840,
            "height": 2160,
            "pix_fmt": "yuv420p10le",
            "r_frame_rate": "24000/1001",
            "side_data_list": [
                {
                    "side_data_type": "DOVI configuration record",
                    "dv_profile": 8,
                    "dv_bl_signal_compatibility_id": 1,
                }
            ],
        }
    )
    assert video.dv_profile == 8
    assert video.dv_bl_signal_compatibility_id == 1


def test_ffprobe_file_verification_honours_cancel(tmp_path):
    """The full stream/metadata probe can be cancelled during the verification stage."""
    from backend.utils.ffprobe import FFProbe

    executable = tmp_path / "ffprobe-sleeper"
    executable.write_text("#!/bin/sh\nsleep 20\n")
    executable.chmod(0o755)
    media = tmp_path / "input.mkv"
    media.touch()
    event = threading.Event()
    timer = threading.Timer(0.1, event.set)
    timer.start()
    try:
        with pytest.raises(InterruptedError, match="cancelled"):
            FFProbe(str(executable)).get_file_info_cancellable(str(media), event)
    finally:
        timer.cancel()


def test_verify_rejects_changed_container_tags(verify_env):
    """Container-level metadata differences prevent the original from being replaced."""
    verify_env.src_info.format_tags["COMMENT"] = "original user metadata"
    verify_env.out["info"] = _info(verify_env.tmp / "out", format_tags={"COMMENT": "changed"})
    with pytest.raises(DVVaapiError, match="container user metadata"):
        verify_env.verify()


def test_verify_ignores_intentionally_regenerated_title_and_muxer_tags(verify_env):
    """A chosen output title and technical mux tags are not source-user metadata."""
    verify_env.src_info.format_tags.update(
        {"TITLE": "source title", "ENCODER": "old", "COMMENT": "kept"}
    )
    verify_env.out["info"] = _info(
        verify_env.tmp / "out",
        format_tags={
            "TITLE": "job title",
            "ENCODER": "new",
            "MUXING_APP": "mkvmerge",
            "COMMENT": "kept",
        },
    )
    verify_env.verify(mux_title="job title")


def test_source_is_cfr_rejects_cumulative_pts_drift(monkeypatch, tmp_path):
    """Tick-sized interval error must not accumulate beyond mux cadence."""
    import json

    from backend.workers._dv_vaapi import source_is_cfr

    payload = json.dumps(
        {
            "streams": [{"avg_frame_rate": "24000/1001", "time_base": "1/1000"}],
            # Every 42 ms interval is individually within one tick, but drift grows.
            "packets": [{"pts": pts} for pts in [0, 42, 84, 126, 168, 210]],
        }
    )
    monkeypatch.setattr(_dv_vaapi, "_capture_process", lambda *a, **k: _completed(payload))
    assert not source_is_cfr(
        str(tmp_path / "drifting.mkv"),
        cancel_event=None,
        progress_callback=None,
        detail_callback=None,
    )


def test_verify_ignores_the_mux_creation_time(verify_env):
    """A fresh muxing date (mkvmerge writes one on every mux) must not fail verification."""
    verify_env.src_info.format_tags.update(
        {"creation_time": "2024-01-01T00:00:00.000000Z", "COMMENT": "kept"}
    )
    verify_env.out["info"] = _info(
        verify_env.tmp / "out",
        format_tags={"creation_time": "2026-12-15T13:55:07.000000Z", "COMMENT": "kept"},
    )
    verify_env.verify()
