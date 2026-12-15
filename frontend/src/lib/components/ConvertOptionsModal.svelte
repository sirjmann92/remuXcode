<script lang="ts">
import { onMount } from 'svelte';
import { convertFile, getConfig } from '#lib/api.ts';
import type { ConfigSummary, EncodeOptions, TargetResolution } from '#lib/types.ts';

interface Props {
  paths: string | string[];
  label?: string;
  poster_url?: string;
  media_type?: string;
  onclose: () => void;
  onqueued?: () => void;
}

const { paths, label, poster_url, media_type, onclose, onqueued }: Props = $props();

const pathArray = $derived(Array.isArray(paths) ? paths : [paths]);
const isBulk = $derived(pathArray.length > 1);

type HdrMode = 'keep' | 'keep_dv' | 'strip';

let targetResolution = $state<TargetResolution>('1080p');
let hdrMode = $state<HdrMode>('keep');
let queuing = $state(false);
let error = $state('');

// Encoding overrides — blank means "use the configured default".
let crfOverride = $state('');
let presetOverride = $state('');
let vbvOverride = $state('');

// Recommended VBV max for 4K software HEVC. The 40 Mbps default never binds at
// 1080p, but grainy/complex 4K sources at CRF 18 average 30–40 Mbps, so their
// peaks get clipped. CRF needs no 4K adjustment — keep the configured value.
const VBV_4K_KBPS = 80000;

// Configured defaults, shown as placeholders so a blank field is self-explanatory.
let videoConfig = $state<ConfigSummary['video'] | null>(null);
onMount(() => {
  getConfig()
    .then((c) => {
      videoConfig = c.video;
    })
    .catch(() => {
      // Non-fatal: placeholders fall back to "Default".
    });
});

// DV retention encodes with software x265 unless the configured encoder is
// VA-API: hevc_vaapi cannot carry per-frame RPUs, so the backend extracts them
// from the source and re-injects them after the GPU encode (Profile 8.1 only (HDR10 compatibility ID 1)).
const dvViaVaapi = $derived(hdrMode === 'keep_dv' && videoConfig?.active_encoder === 'hevc_vaapi');
const encoder = $derived(
  hdrMode === 'keep_dv' && !dvViaVaapi ? 'libx265' : (videoConfig?.active_encoder ?? ''),
);
const isSoftwareHevc = $derived(encoder === 'libx265');

/** "18" when live action and anime agree, else "18 / 19" (live / anime). */
function pair(live: string | number, anime: string | number): string {
  return live === anime ? String(live) : `${live} / ${anime}`;
}

const defaults = $derived.by(() => {
  const v = videoConfig;
  if (!v || !encoder) return { quality: 'Default', preset: 'Default', vbv: 'Default' };
  const vbv = isSoftwareHevc ? String(v.vbv_maxrate) : 'N/A';
  if (encoder.endsWith('_qsv'))
    return {
      quality: pair(v.qsv_live_action_quality, v.qsv_anime_quality),
      preset: v.qsv_preset,
      vbv,
    };
  if (encoder.endsWith('_vaapi'))
    return {
      quality: pair(v.vaapi_live_action_quality, v.vaapi_anime_quality),
      preset: 'N/A',
      vbv,
    };
  if (encoder.endsWith('_nvenc'))
    return {
      quality: pair(v.nvenc_live_action_quality, v.nvenc_anime_quality),
      preset: v.nvenc_preset,
      vbv,
    };
  if (encoder === 'libsvtav1')
    return {
      quality: pair(v.av1_live_action_crf, v.av1_anime_crf),
      preset: pair(v.av1_live_action_preset, v.av1_anime_preset),
      vbv,
    };
  return {
    quality: pair(v.live_action_crf, v.anime_crf),
    preset: pair(v.live_action_preset, v.anime_preset),
    vbv,
  };
});

// Only offer the 4K fill when output stays at source resolution (a 4K source
// downscaled to 1080p fits the default cap) and it would actually raise the
// cap (0 = uncapped).
const show4kHint = $derived(
  targetResolution === 'original' &&
    isSoftwareHevc &&
    videoConfig !== null &&
    videoConfig.vbv_maxrate !== 0 &&
    videoConfig.vbv_maxrate < VBV_4K_KBPS,
);

const stripHdr = $derived(hdrMode === 'strip');
const retainDv = $derived(hdrMode === 'keep_dv');

// DV retention keeps the RPU aligned to the source raster — no downscale.
$effect(() => {
  if (retainDv && targetResolution !== 'original') {
    targetResolution = 'original';
  }
});

function fileName(p: string): string {
  return p.split('/').pop() ?? p;
}

const summaryLines = $derived.by(() => {
  const lines: string[] = [];
  if (targetResolution !== 'original') {
    lines.push(`Downscale to ${targetResolution} (source will not be upscaled)`);
  }
  if (stripHdr) {
    lines.push('Tone-map HDR/DV → SDR (BT.709)');
  }
  if (dvViaVaapi) {
    lines.push(
      'Retain Dolby Vision (Profile 8.1 only (HDR10 compatibility ID 1)): RPUs are extracted, re-injected after the encode and verified',
    );
  } else if (retainDv) {
    lines.push('Retain Dolby Vision as Profile 8.1 (HDR10 fallback included)');
  }
  lines.push(
    dvViaVaapi
      ? 'Force video re-encode to HEVC (VA-API)'
      : retainDv
        ? 'Force video re-encode to HEVC (software x265)'
        : 'Force video re-encode to configured codec (AV1/HEVC)',
  );
  if (crfOverride !== '')
    lines.push(`Quality/CRF override: ${crfOverride} (configured default otherwise)`);
  if (presetOverride !== '')
    lines.push(`Preset override: ${presetOverride} (configured default otherwise)`);
  if (vbvOverride !== '') {
    // `type="number"` inputs bind as an actual JS number once filled, not a
    // string, so this must be a numeric comparison, not `vbvOverride === '0'`.
    lines.push(
      Number(vbvOverride) === 0
        ? 'VBV cap disabled for this job (CRF-only, software HEVC)'
        : `VBV max bitrate override: ${vbvOverride} kbps, software HEVC only (buffer follows the standard 2× ratio)`,
    );
  }
  lines.push('Audio and cleanup run per your configuration settings');
  return lines;
});

async function handleQueue() {
  queuing = true;
  error = '';
  const opts: EncodeOptions = {
    target_resolution: targetResolution,
    strip_hdr: stripHdr,
    force_encode: true,
    retain_dv: retainDv,
  };
  if (crfOverride !== '') opts.crf = Number(crfOverride);
  if (presetOverride !== '') opts.preset = presetOverride;
  if (vbvOverride !== '') opts.vbv_maxrate = Number(vbvOverride);
  const errors: string[] = [];
  for (const p of pathArray) {
    try {
      await convertFile(p, 'full', poster_url, media_type, opts);
    } catch (e: unknown) {
      errors.push(e instanceof Error ? e.message : String(e));
    }
  }
  queuing = false;
  if (errors.length > 0) {
    error =
      errors.length === 1
        ? errors[0]
        : `${errors.length} of ${pathArray.length} files failed to queue`;
    if (errors.length === pathArray.length) return;
  }
  onqueued?.();
  onclose();
}
</script>

<div class="modal modal-open" role="dialog" aria-modal="true">
  <div class="modal-box max-w-md">
    <button
      class="btn btn-sm btn-circle btn-ghost absolute right-2 top-2"
      onclick={onclose}
    >✕</button>

    <h3 class="text-lg font-semibold mb-1">Custom Encode</h3>
    {#if isBulk}
      <p class="text-xs text-base-content/85 mb-4">{label ?? `${pathArray.length} files`} &middot; {pathArray.length} episode{pathArray.length !== 1 ? 's' : ''}</p>
    {:else}
      <p class="text-xs text-base-content/85 truncate mb-4" title={pathArray[0]}>{fileName(pathArray[0])}</p>
    {/if}

    <!-- Resolution -->
    <div class="mb-4">
      <div class="text-sm font-medium mb-2">Target Resolution</div>
      <div class="flex gap-2">
        {#each [['original', 'Original'], ['1080p', '1080p'], ['720p', '720p']] as [val, label]}
          <button
            class="btn btn-sm flex-1 {targetResolution === val ? 'btn-primary' : 'btn-ghost border border-base-300'}"
            disabled={retainDv && val !== 'original'}
            onclick={() => targetResolution = val as TargetResolution}
          >
            {label}
          </button>
        {/each}
      </div>
      {#if retainDv}
        <p class="text-xs text-base-content/85 mt-1">Locked to original resolution while retaining Dolby Vision.</p>
      {:else if targetResolution !== 'original'}
        <p class="text-xs text-base-content/85 mt-1">Source files already at or below {targetResolution} will not be upscaled.</p>
      {/if}
    </div>

    <!-- HDR -->
    <div class="mb-5">
      <div class="text-sm font-medium mb-2">HDR Handling</div>
      <div class="flex gap-2">
        <button
          class="btn btn-sm flex-1 {hdrMode === 'keep' ? 'btn-primary' : 'btn-ghost border border-base-300'}"
          onclick={() => hdrMode = 'keep'}
        >
          Keep HDR
        </button>
        <button
          class="btn btn-sm flex-1 {hdrMode === 'keep_dv' ? 'btn-primary' : 'btn-ghost border border-base-300'}"
          onclick={() => hdrMode = 'keep_dv'}
        >
          Keep HDR + DV
        </button>
        <button
          class="btn btn-sm flex-1 {hdrMode === 'strip' ? 'btn-warning' : 'btn-ghost border border-base-300'}"
          onclick={() => hdrMode = 'strip'}
        >
          Strip to SDR
        </button>
      </div>
      {#if hdrMode === 'strip'}
        <p class="text-xs text-base-content/85 mt-1">HDR (including Dolby Vision) will be tone-mapped to BT.709 SDR.</p>
      {:else if dvViaVaapi}
        <p class="text-xs text-base-content/85 mt-1">Dolby Vision is kept on the VA-API encode: the RPUs are extracted from the source, re-injected after encoding and checked for matching frame/RPU counts and an RPU round trip before the original is replaced; this does not prove each RPU temporal association. Profile 8.1 only (HDR10 compatibility ID 1; Profile 5/7 will fail); forces original resolution. Takes longer than a plain encode because of the extra read/verify passes.</p>
      {:else if hdrMode === 'keep_dv'}
        <p class="text-xs text-base-content/85 mt-1">Dolby Vision is re-encoded as Profile 8.1 (dynamic metadata kept, HDR10 fallback included). Requires a DV source and software HEVC encoding (or VA-API for Profile 8.1 (HDR10 compatibility ID 1)); forces original resolution.</p>
      {:else}
        <p class="text-xs text-base-content/85 mt-1">HDR10 metadata is preserved. Dolby Vision RPU is stripped (HDR10 base layer kept).</p>
      {/if}
    </div>

    <!-- Encoding overrides -->
    <div class="mb-5">
      <div class="flex items-center justify-between mb-2">
        <div class="text-sm font-medium">Encoding Overrides <span class="text-xs font-normal text-base-content/75">(optional)</span></div>
        {#if show4kHint}
          <button
            type="button"
            class="btn btn-xs btn-soft btn-primary"
            title="Sets VBV Max to {VBV_4K_KBPS} kbps. Quality and preset stay at your defaults."
            onclick={() => (vbvOverride = String(VBV_4K_KBPS))}
          >
            Use 4K recommendations
          </button>
        {/if}
      </div>
      <div class="grid grid-cols-3 gap-2">
        <label class="form-control">
          <span class="label-text text-xs mb-1">Quality / CRF</span>
          <input
            type="number"
            class="input input-sm input-bordered w-full"
            placeholder={defaults.quality}
            title="Default: {defaults.quality} (live action / anime when they differ)"
            bind:value={crfOverride}
          />
        </label>
        <label class="form-control">
          <span class="label-text text-xs mb-1">Preset</span>
          <input
            type="text"
            class="input input-sm input-bordered w-full"
            placeholder={defaults.preset}
            title="Default: {defaults.preset} (live action / anime when they differ)"
            bind:value={presetOverride}
          />
        </label>
        <label class="form-control">
          <span class="label-text text-xs mb-1">VBV Max (kbps)</span>
          <input
            type="number"
            class="input input-sm input-bordered w-full"
            placeholder={defaults.vbv}
            title="Default: {defaults.vbv} kbps. Software HEVC only."
            bind:value={vbvOverride}
          />
        </label>
      </div>
      <p class="text-xs text-base-content/85 mt-1">Leave blank to use your configured defaults (shown greyed; "live / anime" when they differ). VBV applies to software HEVC only — enter <code>0</code> to disable the cap entirely for this job.</p>
      {#if show4kHint}
        <p class="text-xs text-base-content/85 mt-1"><span class="font-medium">4K:</span> your {videoConfig?.vbv_maxrate} kbps VBV cap can clip grainy or complex 4K scenes — use {VBV_4K_KBPS}. Keep CRF at your default; it already scales with resolution.</p>
      {/if}
    </div>

    <!-- Summary -->
    <div class="bg-base-200 rounded-box p-3 mb-4">
      <p class="text-xs font-medium text-base-content/95 mb-1">This job will:</p>
      <ul class="text-xs text-base-content/95 space-y-0.5">
        {#each summaryLines as line}
          <li class="flex items-start gap-1.5"><span class="text-primary mt-0.5">›</span>{line}</li>
        {/each}
      </ul>
    </div>

    {#if error}
      <div class="alert alert-error alert-sm mb-3 text-sm py-2">{error}</div>
    {/if}

    <div class="modal-action">
      <button class="btn btn-ghost btn-sm" onclick={onclose}>Cancel</button>
      <button
        class="btn btn-primary btn-sm"
        onclick={handleQueue}
        disabled={queuing}
      >
        {#if queuing}
          <span class="loading loading-spinner loading-xs"></span>
        {:else}
          Queue {isBulk ? `${pathArray.length} Encodes` : 'Encode'}
        {/if}
      </button>
    </div>
  </div>
  <div
    class="modal-backdrop"
    role="button"
    tabindex="-1"
    aria-label="Close"
    onclick={onclose}
    onkeydown={(e) => { if (e.key === 'Enter' || e.key === ' ') onclose(); }}
  ></div>
</div>
