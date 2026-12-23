# Settings Reference

The Settings page (`/config`) configures all conversion workers, encoding quality, language preferences, and system settings. Changes take effect immediately — no restart required.

`config/config.yaml` is the backing store. You can edit it directly if you prefer. The file uses `${ENV_VAR:-default}` syntax for environment variable overrides.

> **Sonarr and Radarr** connection details (URL and API key) are set directly in `config/config.yaml` — they are not editable from the Settings UI. See [Integrations](integrations.md) for setup instructions.

---

## API Key

Your API key is shown at the top of the Settings page. All API requests (except `/health`) require this key in an `X-API-Key` header.

The key is auto-generated on first start and stored in `config/.api_key`. You can view or regenerate it from the Settings page, or via:

```bash
cat config/.api_key
```

---

## General

| Setting | Description | Default |
|---------|-------------|---------|
| **Concurrent Workers** | Number of jobs that run simultaneously. Each job runs one FFmpeg process. Software encoding saturates all CPU cores, so `1` is recommended unless using hardware acceleration. | `1` |
| **FFmpeg Threads** | Maximum CPU threads FFmpeg may use per job. `0` = auto (~80% of available CPUs). Lower values leave headroom for other tasks. | `0` (auto) |
| **Job History (days)** | How long completed, failed, and cancelled jobs are kept before automatic cleanup on startup. | `30` |

---

## Video

### Enable / Codec

| Setting | Description | Default |
|---------|-------------|---------|
| **Enabled** | Master toggle for video encoding. When off, no video conversion runs regardless of other settings. | `true` |
| **Codec** | Target codec: `hevc` (H.265) or `av1`. HEVC has broader device support and faster encoding. AV1 offers ~30% better compression but is slower and has less hardware decoder coverage. | `hevc` |

### What to Convert

| Setting | Description | Default |
|---------|-------------|---------|
| **Convert 10-bit H.264** | Re-encode 10-bit AVC (High 10 profile) to HEVC/AV1. This is the primary use case — 10-bit H.264 has limited hardware decoder support on older devices. | `true` |
| **Convert 8-bit H.264** | Re-encode standard 8-bit AVC. Results in larger output files in most cases — only enable if you specifically need to eliminate H.264. | `false` |
| **Convert Legacy Codecs** | Re-encode VC-1, MPEG-2, MPEG-4/XviD/DivX, WMV. These codecs have poor support on modern devices and streaming clients. | `true` |
| **Convert Dolby Vision → HDR10** | Re-encode Dolby Vision files, keeping the HDR10 base layer and dropping the DV metadata. Off = DV files are skipped by automatic conversion. To keep DV instead, use Custom Encode → **Keep HDR + DV** (see [Movies → Custom Encode](movies.md#custom-encode)). | `false` |
| **Convert HDR10+ → HDR10** | Re-encode HDR10+ files, keeping the static HDR10 metadata and dropping the HDR10+ dynamic metadata (no encode path carries it through). Off = HDR10+ files are skipped by automatic conversion. HDR10+ is detected from the first video frame, where it is stored. | `false` |
| **Anime Only** | When enabled, the video worker only processes files detected as anime. All other content is skipped. Mutually exclusive with Live Action Only. | `true` |
| **Live Action Only** | When enabled, the video worker only processes live action files, skipping anime. Mutually exclusive with Anime Only. | `false` |

### Encoding Quality — HEVC (software: `libx265`)

| Setting | Description | Default (Anime) | Default (Live Action) |
|---------|-------------|-----------------|----------------------|
| **CRF** | Constant Rate Factor. Lower = better quality, larger file. Range 0–51. | `19` | `22` |
| **Preset** | Encoding speed vs. compression trade-off. Options: `ultrafast` → `veryslow`. Slower = better compression at same CRF. | `slow` | `medium` |
| **Tune** | Encoder optimization. `animation` improves anime compression. Leave blank for live action. | `animation` | *(blank)* |
| **Framerate** | Force output framerate. Use `24000/1001` for 23.976 fps. Leave blank to inherit from source. | `24000/1001` | *(blank)* |

### Encoding Quality — AV1 (software: `libsvtav1`)

| Setting | Description | Default (Anime) | Default (Live Action) |
|---------|-------------|-----------------|----------------------|
| **CRF** | Quality level. AV1 uses a shifted scale — CRF 20 is roughly equivalent to HEVC CRF 19. | `20` | `22` |
| **Preset** | SVT-AV1 preset 0–13. Lower = slower/better. | `4` | `5` |
| **Framerate** | Force output framerate. Leave blank for auto. | `24000/1001` | *(blank)* |

Standard encodes use a constant frame rate, using the configured rate or the detected source
rate when the setting is blank. The first video timestamp is rounded to that frame grid. Audio
that starts earlier is copied without inserting extra frames before the video starts. Changing
the rate or filling gaps within variable-rate video can still duplicate or drop frames.

### Hardware Acceleration

| Setting | Description |
|---------|-------------|
| **Hardware Accelerator** | `none` (software), `qsv` (Intel Quick Sync), `vaapi` (Intel or AMD VAAPI), or `nvenc` (NVIDIA). Auto-detected at startup — each QSV and VAAPI encoder is test-encoded on the GPU with a 10-bit frame (the default output), and only those that pass are offered; NVENC is offered when an NVIDIA GPU is present. Encoders the GPU cannot do fall back to software: e.g. older AMD APUs (Vega/Lucienne) encode HEVC via VAAPI but not AV1, so AV1 there uses SVT-AV1. A GPU that encodes only 8-bit HEVC (e.g. AMD Polaris, Intel Skylake) is not offered for hardware HEVC, because default jobs would fail on it. |

When hardware acceleration is active:
- Dolby Vision retention (Custom Encode → **Keep HDR + DV**) is supported on `vaapi` for Profile 8.1 sources (HDR10 compatibility ID 1), and on software HEVC for Profile 7/8; QSV and NVENC cannot retain it — see [Custom Encode](movies.md#custom-encode)
- Encoding quality is controlled by a **Quality** value (similar to CRF) per accelerator
- The **Preset** setting (for QSV: `medium`) controls encoding speed
- Software fallback (`libx265`/`libsvtav1`) is used automatically if the GPU is unavailable

#### Hardware Quality Settings

| Accelerator | Setting | Anime Default | Live Action Default |
|-------------|---------|---------------|---------------------|
| QSV | Quality | `18` | `21` |
| VAAPI | Quality | `18` | `21` |
| NVENC | Quality | `18` | `21` |

With multiple GPUs, remuXcode tests the render devices visible inside the container in sorted
order for each VAAPI encoder. HEVC and AV1 each use the first device that passes their test.
Dolby Vision retention uses the same device as standard HEVC. To restrict VAAPI to one GPU,
expose only its render device to the container.

#### VAAPI picture-size fix (Mesa older than 26.2)

The AMD VAAPI encoder in Mesa before 26.2 (Debian 13 ships 25.0) pads the encoded picture to the
hardware alignment but does not tell the player to crop it, so a 1920×1080 source plays with a
green band at the bottom (1920×1088 coded) and a 1440×1080 source with bands at the bottom and
right (1472×1088). The Matroska header still says 1080, so ffprobe and most media servers do not
notice. Mesa 26.2.0 contains the upstream SPS correction (merge request !41997).
Mesa 26.2 has **not been tested experimentally** here; its coverage of this FFmpeg case is
inferred from the source code, not from a driver run.

When the active encoder is `hevc_vaapi`, remuXcode therefore compares the decoded picture size
with the container size after every encode. If they differ it adds the missing crop to the HEVC
stream **without re-encoding** (extract → `hevc_metadata` bitstream filter → remux) and only
replaces the original file after checking the track layout and flags, chapter / attachment /
global-tag counts, corrected picture size, and identical video packet timestamps and flags. If any check fails the job fails and
the original is untouched.

The repair sets the **total** crop, including any rows or columns already hidden by the driver.
For example, a 1920×804 video can have 816 coded rows with 4 already hidden, leaving 812 visible.
The repair sets the bottom crop to 12 rows. The job log shows the coded size, existing crop,
target size and total crop so you can check the calculation.

Cost: an already-consistent file pays only two probes (Matroska headers and one decoded frame):
no repair directory, remux, rewrite or full packet scan. This was measured at 0.11–0.20 s. A padded
file is remuxed once. Extraction, timestamp extraction and the crop filter share one source pass
through a pipe opened before extraction starts. This also handles short clips where extraction
finishes before FFmpeg starts reading. Only the filtered HEVC stream is stored. Remux and full packet validation still
need additional reads. The two packet listings run concurrently, without removing either check.

One-run measurements on disposable local copies: 361 MB in 2.30 s, 2.115 GB in 11.48 s (decimal
units, uncontrolled page cache, local container storage; not representative of a cold HDD or NAS).
The workaround is I/O-bound and needs approximately twice the encoded file size in additional
scratch space at peak, released when the job ends. It does not branch on a Mesa version: once the
driver produces consistent geometry, only the two probes run. Not applied to `av1_vaapi`, QSV
or NVENC.

The repair keeps the HDR10 static metadata in the Matroska header (mastering display colours and
luminance, MaxCLL/MaxFALL) along with the colour signalling, and the job fails if any of it does
not read back unchanged.

Dolby Vision retention on VAAPI (Custom Encode → **Keep HDR + DV**) is not repaired. Its output is
muxed from the raw stream, so on an affected driver the container takes the padded size from the
stream (for example 1920×1088), and the job's verification fails on the resolution mismatch
before the original is replaced. If a Dolby Vision job fails that way, run it with software HEVC
(libx265) instead.

### Advanced Output Settings

| Setting | Description | Default |
|---------|-------------|---------|
| **Pixel Format** | Output pixel format. `yuv420p10le` = 10-bit. Leave as-is unless you have a specific reason to change it. | `yuv420p10le` |
| **Profile / Level** | H.265 profile and level for compatibility. `main10` / `5.1` covers most devices. | `main10` / `5.1` |
| **VBV Max Rate** | Peak bitrate ceiling in kbps for HEVC encodes. CRF determines the file size; this only caps peaks. At 1080p, CRF 18 encodes almost never reach 40000, so the cap rarely matters. At 4K, grainy or complex films at CRF 18 average 30–40 Mbps, so their peaks *are* clipped. For 4K jobs use `80000` — the Custom Encode modal's **Use 4K recommendations** button sets it per job (see [Movies → Custom Encode](movies.md#custom-encode)). A higher ceiling costs nothing at lower resolutions, so raising this default is also reasonable. **Dolby Vision retention requires a non-zero value** (x265 refuses DV RPU encoding without VBV). | `40000` |
| **VBV Buffer Size** | VBV buffer in kbps, used with VBV Max Rate. 2× the max rate is the standard ratio for file-based playback. | `80000` |

---

## Audio

| Setting | Description | Default |
|---------|-------------|---------|
| **Enabled** | Master toggle for audio conversion. | `true` |
| **Anime Only** | Only process audio on anime content, skip everything else. Mutually exclusive with Live Action Only. | `false` |
| **Live Action Only** | Only process audio on live action content, skip anime. Mutually exclusive with Anime Only. | `false` |

### What to Convert

| Setting | Description | Default |
|---------|-------------|---------|
| **Convert DTS / DTS-HD** | Convert standard DTS, DTS-HD MA, and DTS-HD HRA to AC3/EAC3/AAC. | `true` |
| **Convert DTS:X** | Convert DTS:X (object-based, similar to Atmos). Disabled by default — DTS:X is high quality and has reasonable device support. | `false` |
| **Convert TrueHD** | Convert Dolby TrueHD (lossless). Off by default — TrueHD is a lossless Dolby format and generally desirable to keep. | `false` |

### Track Handling

| Setting | Description | Default |
|---------|-------------|---------|
| **Keep Original** | Keep the original DTS track alongside the new converted track. | `false` |
| **Keep Original (DTS:X)** | Keep the original DTS:X track alongside the converted track. | `false` |
| **Original as Secondary** | When keeping originals, place the converted track first so it is the default player selection. The original track becomes the secondary. | `true` |

### Format Preferences

| Setting | Description | Default |
|---------|-------------|---------|
| **Prefer AC3** | Use AC3 (Dolby Digital) for 5.1 surround instead of E-AC3. AC3 has the broadest device support. | `false` |

### Bitrate Caps

| Format | Setting | Max | Default |
|--------|---------|-----|---------|
| AC3 | `ac3_bitrate` | 640 kbps | `640` |
| E-AC3 | `eac3_bitrate` | 1536 kbps | `1536` |
| AAC (surround) | `aac_surround_bitrate` | — | `512` |
| AAC (stereo) | `aac_stereo_bitrate` | — | `320` |

### Conversion Logic

| Source | Channels | Target |
|--------|----------|--------|
| DTS / DTS-HD | 2ch (stereo) | AAC |
| DTS / DTS-HD | 6ch (5.1) | AC3 (or E-AC3 if Prefer AC3 is off) |
| DTS / DTS-HD | 8ch (7.1+) | E-AC3 |
| DTS:X | any | Same as above (when Convert DTS:X is on) |

---

## Cleanup

Stream cleanup removes audio and subtitle tracks that don't match your keep-languages list. It runs as a separate, lightweight pass (mux-only, no re-encoding).

| Setting | Description | Default |
|---------|-------------|---------|
| **Enabled** | Master toggle for stream cleanup. | `true` |
| **Anime Only** | Only run cleanup on anime content. Mutually exclusive with Live Action Only. | `false` |
| **Live Action Only** | Only run cleanup on live action content, skip anime. Mutually exclusive with Anime Only. | `false` |
| **Clean Audio** | Remove audio tracks in languages not in your keep list. | `true` |
| **Clean Subtitles** | Remove subtitle tracks in languages not in your keep list. | `true` |

### Keep Languages

The **Keep Languages** field is a searchable multi-select of ISO 639-2 language codes. Only tracks in these languages are kept. All others are removed.

Default: `eng` (English only).

To keep additional languages (e.g. French and Spanish alongside English), add `fre` and `spa`.

### Track Preservation

Certain tracks are always preserved regardless of language:

| Setting | Preserves | Default |
|---------|-----------|---------|
| **Keep Undefined** | Tracks with no language tag | `false` |
| **Keep Commentary** | Tracks flagged as commentary tracks | `true` |
| **Keep Audio Description** | Tracks flagged as audio description (for accessibility) | `true` |
| **Keep SDH** | Subtitles for the Deaf and Hard of Hearing | `true` |

### Anime Dual-Audio

| Setting | Description | Default |
|---------|-------------|---------|
| **Anime Keep Original Audio** | For anime content, keep the original-language audio track (e.g. Japanese) even if it's not in your keep-languages list. This enables dual-audio output (original + English). Has no effect on non-anime content. | `true` |
| **Keep Original Audio** | For live-action content with more than one audio track, always keep the detected original-language track even if it's not in your keep-languages list. Useful for foreign-language films in your library that you still want to process for other reasons. Defaults to off so English-only setups are unaffected. | `false` |

---

## Language Detection

remuXcode uses a multi-source chain to determine the original language of a file, which affects both the cleanup worker (which tracks to keep) and the video worker (anime detection).

| Setting | Description | Default |
|---------|-------------|---------|
| **NFO Enabled** | Read `.nfo` files alongside media files for original title and language metadata. | `true` |
| **API Enabled** | Query Sonarr/Radarr API for series/movie language and genre data. | `true` |
| **Path Fallback** | Infer language from folder path patterns (see below). | `true` |

Detection runs in order: NFO → API → path fallback → global default (`eng`).

### Path Patterns

Path patterns are regex patterns matched against the full file path. Each pattern maps to an ISO 639-2 language code. Default patterns:

| Pattern | Language |
|---------|---------|
| `(?i)/anime/` | Japanese (`jpn`) |
| `(?i)/korean/` | Korean (`kor`) |
| `(?i)/chinese/` | Chinese (`chi`) |
| `(?i)/spanish/` | Spanish (`spa`) |
| `(?i)/french/` | French (`fre`) |

Additional patterns can be added by editing `config/config.yaml` directly under `language.path_patterns`.

---

## System

| Setting | Description | Default |
|---------|-------------|---------|
| **Pin FFmpeg to P-Cores** | On Intel hybrid CPUs (12th gen Alder Lake and later), restrict FFmpeg processes to Performance cores only, bypassing the Efficiency cores. Improves encode throughput on hybrid CPUs by keeping the workload on the fastest cores. Detected automatically at startup; falls back silently if the system is not a hybrid CPU or no P-cores are found. | `false` |
| **Strip Cover Art** | Remove embedded poster images (attached picture streams) from output files during conversion. Prevents rare ffmpeg failures caused by malformed cover art metadata. When disabled, cover art passes through unchanged. You can also remove cover art from individual files in the Analyze modal. | `true` |
| **Fix Container Mismatch** | Video always encodes to a real Matroska file internally, even when the source (and tracked filename) is `.mp4` — the final write does not re-mux, so an `.mp4` that Video re-encoded ends up holding genuine Matroska content under an `.mp4` name. When enabled, remuXcode renames the file to match its real container (and triggers a Sonarr/Radarr refresh so they pick up the corrected name) whenever Video was the last phase to run in a job. **Off by default**: Sonarr/Radarr can only reconcile the rename by deleting and recreating the underlying moviefile/episodefile record, which permanently clears that record's Scene Name and Original File Path metadata (used by some subtitle tools) — this cannot be recovered afterward, by remuXcode or any other means. Custom format score and release group are preserved. A one-time library-wide sweep for files already affected by this (from before the setting existed) is available via `scripts/fix_container_mismatches.py` (dry-run by default; see the script's own `--help`). | `false` |

---

## Saving Settings

Changes are saved immediately when you click **Save** in each section. There is no page-wide save — each section saves independently. A brief confirmation toast appears after a successful save.

Settings take effect for the next job that starts. Jobs already in the queue use the settings active when they were created (for most parameters) but re-read config at the start of each phase.
