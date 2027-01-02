// Typed wrapper around the FastAPI backend. All calls go through the browser
// (with credentials so the MVP password cookie travels with the request).

const API_BASE =
  typeof window !== "undefined"
    ? (window as any).__API_BASE ||
      process.env.NEXT_PUBLIC_API_BASE ||
      "http://localhost:8000"
    : process.env.NEXT_PUBLIC_API_BASE || "http://localhost:8000";

/** Error thrown for a non-2xx response; the message keeps the old
 *  "<status>: <detail>" shape, and status / detail / headers are exposed
 *  for callers that branch on them (e.g. the duplicate-upload 409). */
export class ApiError extends Error {
  status: number;
  detail: string;
  headers: Headers;
  constructor(message: string, status: number, detail: string, headers: Headers) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.headers = headers;
  }
}

/** What to show the user for a failed call: the server's own sentence for a
 *  refusal it explains (a 4xx such as the safety check's 422, or a 503 when
 *  the queue is down), else the error's message. */
export function errorText(e: unknown, fallback = "Something went wrong"): string {
  if (e instanceof ApiError) {
    if (e.status >= 400 && e.status < 600 && e.status !== 500 && e.detail && !e.detail.trim().startsWith("[")) {
      return e.detail;
    }
    return e.message || fallback;
  }
  const m = (e as { message?: unknown } | null)?.message;
  return typeof m === "string" && m ? m : fallback;
}

/** A clip not sent yet (it waits for OpenRouter credit): nothing is billed
 * if it is cancelled. The server's note on the shot says so. */
export function waitsForCredit(shot: { status: string; error?: string | null }): boolean {
  return shot.status === "submitted" && (shot.error ?? "").startsWith("Waiting for OpenRouter credit");
}

/** The render's "ask first" refusal (409 {code: "seam_jump" | "seam_unmeasured"}), or null. */
export function seamAskOf(e: unknown): SeamAsk | null {
  if (!(e instanceof ApiError) || e.status !== 409) return null;
  try {
    const d = JSON.parse(e.detail);
    return d && (d.code === "seam_jump" || d.code === "seam_unmeasured") ? (d as SeamAsk) : null;
  } catch {
    return null;
  }
}

async function req<T>(
  path: string,
  init: RequestInit = {},
  raw = false
): Promise<T> {
  const r = await fetch(`${API_BASE}${path}`, {
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      ...(init.headers || {}),
    },
    ...init,
  });
  if (!r.ok) {
    // Session expiry mid-flow: bounce back to the AuthGate so the user can
    // re-authenticate instead of seeing a wall of 401 toasts. Skip for the
    // auth/status probe itself (which is *expected* to 401 when signed out).
    if (r.status === 401 && typeof window !== "undefined" && !path.startsWith("/api/auth/")) {
      window.dispatchEvent(new CustomEvent("avs:unauthenticated"));
    }
    const text = await r.text();
    const rid = r.headers.get("X-Request-ID");
    // Try to surface the backend's structured `detail` instead of dumping raw
    // JSON at the user, and tag the request id so an error toast becomes
    // copy-pasteable into a support ticket / log search.
    let detail = text;
    try {
      const parsed = JSON.parse(text);
      if (parsed?.detail) detail = typeof parsed.detail === "string" ? parsed.detail : JSON.stringify(parsed.detail);
    } catch {
      /* not JSON; fall through with the raw text */
    }
    const suffix = rid ? ` (req ${rid.slice(0, 8)}…)` : "";
    throw new ApiError(`${r.status}: ${detail}${suffix}`, r.status, detail, r.headers);
  }
  if (raw) return (await r.blob()) as unknown as T;
  if (r.status === 204) return undefined as unknown as T;
  return (await r.json()) as T;
}

export type Asset = {
  id: number;
  owner_kind: "avatar" | "ingredient";
  avatar_id: number | null;
  ingredient_id: number | null;
  asset_type: string;
  original_filename: string;
  mime_type: string;
  width: number;
  height: number;
  public_token: string;
  source: "upload" | "generated";
  created_at: string;
};

export type Avatar = {
  id: number;
  name: string;
  description: string;
  persona: string;
  visual_identity: string;
  default_disclosure_text: string;
  default_voice_provider: string;
  elevenlabs_voice_id: string;
  brand: string;
  created_at: string;
  updated_at: string;
  assets: Asset[];
  /** After an edit: why "Adult content allowed" was taken off (the new text failed the minors checks). */
  adult_ok_notice?: string | null;
};

export type Ingredient = {
  id: number;
  name: string;
  kind: "object" | "scene" | "style" | "prop";
  description: string;
  visual_identity: string;
  created_at: string;
  updated_at: string;
  assets: Asset[];
};

export type ApiKeySource = "app" | "env" | "none" | "unreadable";

export type ApiKeyStatus = {
  name: string;
  label: string;
  env_var: string;
  powers: string;
  docs_url: string;
  set: boolean;
  source: ApiKeySource;
  last4: string | null;
  updated_at: string | null;
  /** A problem visible from the key's shape alone (e.g. a Sogni worker key). */
  warning?: string | null;
  /** On/off switch: off hides the provider's models everywhere and refuses new work that needs it. */
  enabled?: boolean;
  /** True: on unless switched off. null: on once a key is set. */
  enabled_default?: boolean | null;
  enabled_explicit?: boolean;
  /** Set on the reply to switching off: active model kinds this provider was serving. */
  in_use?: string[];
  /** Provider options, e.g. Runware's { check_content }. */
  options?: Record<string, boolean>;
};

export type ApiKeysResponse = {
  mock_providers: boolean;
  keys: ApiKeyStatus[];
};

export type ApiKeyTestResult = { ok: boolean; detail: string };

export type SystemInfo = {
  version: string;
  mock_providers: boolean;
  ffmpeg_available: boolean;
  ffprobe_available: boolean;
  data_dir: string;
  public_base_url: string;
  redis_configured: boolean;
  keys: { openrouter: boolean; elevenlabs: boolean; gemini?: boolean; replicate?: boolean; sogni?: boolean; runware?: boolean };
  models: {
    chat: string | null;
    image: string | null;
    video: string | null;
    tts: string | null;
    music: string | null;
  };
  counts: {
    avatars: number;
    ingredients: number;
    brand_kits: number;
    projects: number;
    renders: number;
  };
};

export type BrandKit = {
  id: number;
  name: string;
  primary_color: string;
  end_card_bg_color: string;
  end_card_text_color: string;
  default_cta_text: string;
  default_disclosure_text: string;
  logo_public_token: string;
  created_at: string;
  updated_at: string;
};

export type CastMember = {
  id?: number;
  member_kind: "avatar" | "ingredient";
  avatar_id?: number | null;
  ingredient_id?: number | null;
  role: string;
};

export type Shot = {
  id: number;
  shot_order: number;
  shot_type: string;
  prompt: string;
  negative_prompt: string;
  duration_seconds: number;
  reference_asset_ids_json: number[] | null;
  reference_strategy: string;
  caption_text: string;
  camera_direction: string;
  model_override: string;
  provider: string;
  provider_model: string;
  status: string;
  clip_path: string;
  error: string;
  /** Edited since its clip was made: the next render makes a new clip. */
  clip_stale?: boolean;
  /** Aspect ratio the current clip was made at ("" = unknown or no clip). */
  clip_aspect_ratio?: string;
  /** Clips kept for this shot, the current one included (0 = no clip). */
  takes_count?: number;
  /** The picture the clip starts from; null = made from the prompt and references. */
  start_picture?: { kind: "studio" | "asset"; id: number; url: string; missing: boolean } | null;
  /** The clip check's verdict on the current clip; null = not checked. */
  inspection?: Inspection | null;
};

export type InspectionIssueKind = "likeness" | "anatomy" | "text" | "prompt_mismatch" | "artifact" | "other";

/** The clip check's verdict on one clip (a vision model looked at a few frames). */
export type Inspection = {
  /** skipped = the automatic check didn't run; summary says why. */
  verdict: "ok" | "problem" | "unsure" | "skipped";
  issues: { kind: InspectionIssueKind; detail: string }[];
  summary: string;
  checked_at: string | null;
  model: string;
  /** True = the automatic check after the clip landed. */
  auto: boolean;
  cost_estimate: number;
};

export type ClipCheckSettings = {
  auto_check: boolean;
  model: string;
  default_model: string;
  is_default: boolean;
  provider: string;
  /** null = the model isn't in the catalog. */
  takes_images: boolean | null;
  /** false = no OpenRouter key, so checks don't run. */
  available: boolean;
  /** true = adult mode is on: no clip is checked (automatic or manual). */
  adult_mode?: boolean;
  cost_per_check: number;
  currency: string;
};

export type ClipCheckModel = { id: string; name: string; usable: boolean; cost_per_check: number };

export type ClipCheckResult = { shot_id: number; take_id: number; inspection: Inspection; shot: Shot };

/** Result of adding, duplicating or deleting a shot. */
export type ShotEdit = {
  project: Project;
  /** The new shot; null after a delete. */
  shot: Shot | null;
  captions_resynced: boolean;
  /** Delete only: clip files thrown away. */
  clips_discarded: number;
};

export type AddShotType = "hero" | "b_roll" | "talking_head" | "transition";

/** Before adding, duplicating or deleting a shot: what it would put out of date. */
export type ShotEditImpact = {
  /** Lip-synced clips whose slice of the voiceover would move. */
  stale_shots: { id: number; shot_order: number; cost: number }[];
  stale_count: number;
  /** What the next Generate video would pay to make them again. */
  stale_cost: number;
  /** Add / duplicate: the new shot's own clip, made at the next Generate video. */
  new_clip_cost: number;
  currency: string;
  is_estimate: boolean;
};

/** One kept clip of a shot. */
export type Take = {
  id: number;
  shot_id: number;
  current: boolean;
  provider: string;
  provider_model: string;
  cost_usd: number | null;
  note: string;
  aspect_ratio: string;
  file_exists: boolean;
  /** Path under the API, e.g. /api/projects/1/shots/2/takes/3/clip */
  url: string;
  /** The clip check's verdict on this take; null = not checked. */
  inspection?: Inspection | null;
  created_at: string | null;
};

export type Voice = {
  voice_id: string;
  name: string;
  /** Free sample from the voice provider; "" when there is none. */
  preview_url?: string;
};

/** The voiceover the editor can play before any clip is paid for. */
export type VoiceoverPreview = {
  /** Path under the API, with a cache-buster. */
  url: string;
  source: "preview" | "render";
  fingerprint: string;
  /** Still matches the spoken script, voice and voice model. */
  current: boolean;
  duration_seconds: number;
  video_seconds: number;
  difference_seconds: number;
  /** "no_plan": no storyboard yet, so there are no shots to fit. */
  fit: "fits" | "too_long" | "too_short" | "no_plan";
  fit_text: string;
  /** Seconds of the voice's end the video would cut off (0: none). */
  cut_seconds: number;
  /** What a Re-compose with the current clips does, set only when it differs from Generate video. */
  recompose_fit?: "fits" | "too_long" | "too_short" | null;
  recompose_fit_text?: string;
  recompose_video_seconds?: number | null;
  recompose_cut_seconds?: number | null;
  /** Both in one plain sentence ("" when they agree). */
  recompose_note?: string;
  cost_estimate: number;
  /** POST only: an identical voiceover already existed, so nothing was paid. */
  reused: boolean;
  created_at: string | null;
};

/** What "Generate video" would do right now, before anything is paid for. */
export type RenderPlanShot = {
  id: number;
  shot_order: number;
  action: "reuse" | "in_flight" | "generate";
  reason: string;
  lipsync: boolean;
  cost: number;
  /** What a new clip of this shot costs, also when the current one is reused. */
  new_clip_cost: number;
  /** Lip-synced and the voiceover is out of date: only Generate video fixes it, a re-roll would not. */
  needs_new_voiceover?: boolean;
};
export type RenderPlan = {
  voiceover: "silent" | "upload" | "reuse" | "new";
  /** The voice in the latest video no longer matches the spoken script or voice. */
  voiceover_changed: boolean;
  voiceover_cost: number;
  shots: RenderPlanShot[];
  reuse: number;
  in_flight: number;
  generate: number;
  clip_cost: number;
  total: number;
  currency: string;
  is_estimate: boolean;
  /** Body shots whose current clip the check flagged, by shot order. */
  flagged?: { shot_id: number; shot_order: number; summary: string; first_issue: string }[];
  flagged_count?: number;
};

/** An uploaded voiceover's length against the shots, and what the render does with it. */
export type VoiceoverFit = {
  duration_seconds: number;
  video_seconds: number;
  difference_seconds: number;
  /** "no_plan": no storyboard yet, so there are no shots to fit. */
  fit: "fits" | "too_long" | "too_short" | "no_plan";
  fit_text: string;
  /** Seconds of the voice's end the video would cut off (0: none). */
  cut_seconds: number;
  /** What a Re-compose with the current clips does, set only when it differs from Generate video. */
  recompose_fit?: "fits" | "too_long" | "too_short" | null;
  recompose_fit_text?: string;
  recompose_video_seconds?: number | null;
  recompose_cut_seconds?: number | null;
  /** Both in one plain sentence ("" when they agree). */
  recompose_note?: string;
};

export type Render = {
  id: number;
  project_id: number;
  status: string;
  audio_path: string;
  final_video_path: string;
  thumbnail_path: string;
  render_log: string;
  error: string;
  share_token: string;
  estimated_cost: number;
  actual_cost: number;
  created_at: string;
  updated_at: string;
  /** Set when this render is another opening (hook lab) of a base render. */
  hook_variant_id?: number | null;
  /** A variant's base render (known while it is still being made). */
  hook_base_render_id?: number | null;
  /** What the render was put together from (null: composed before this was recorded). */
  composition_json?: Record<string, any> | null;
  /** The project's one version numbering: completed base renders 1, 2, 3…; a variant has its base's number. */
  version?: number | null;
  /** "Version 3", "Version 3 · opening B", "Failed attempt", "In progress". */
  version_label?: string;
};

/** Where the words on a story video's cover go. */
export type CoverPlace = "auto" | "top" | "middle" | "bottom";

/** A render that stopped itself to ask (an Ambient loop that jumps at the
 * join, or whose join couldn't be measured): status "cancelled" with the
 * reason in `error`. A cancel by the person leaves `error` empty. */
export function renderStopped(r: Pick<Render, "status" | "error">): boolean {
  return r.status === "cancelled" && !!r.error;
}

/** The label to show for a render, whatever the backend sent. */
export function renderLabel(r: Pick<Render, "status" | "version" | "version_label"> & { error?: string }): string {
  if (r.version_label) return r.version_label;
  if (r.version != null) return `Version ${r.version}`;
  if (r.status === "failed") return "Failed attempt";
  if (r.status === "cancelled") return r.error ? "Stopped: loop needs a look" : "Cancelled attempt";
  return r.status === "completed" ? "Version" : "In progress";
}

export type Project = {
  id: number;
  title: string;
  original_script: string;
  mode: "reel_montage" | "talking_head_beta" | "static_motion" | "ambient_loop" | "story_video";
  /** A story's video: its Sound Studio story (null once that is deleted). */
  story_id?: number | null;
  aspect_ratio: string;
  target_duration_seconds: number;
  /** Newest completed render, for list thumbnails (GET /projects only). */
  latest_render_id?: number | null;
  cta_text: string;
  caption_style: string;
  include_disclosure: boolean;
  disclosure_text: string;
  creative_direction: string;
  voiceover_source: "tts" | "upload" | "silent";
  voiceover_upload_path: string;
  music_upload_path: string;
  music_volume: number;
  status: string;
  primary_avatar_id: number | null;
  brand_kit_id: number | null;
  /** The project's own voice; null = the main character's voice. */
  voice_id?: string | null;
  generated_plan_json: any;
  created_at: string;
  updated_at: string;
  cast_members: CastMember[];
  shots: Shot[];
};

export type PreflightCheck = {
  id: string;
  label: string;
  status: "ok" | "warn" | "fail";
  message: string;
  detail: string;
};

export type PreflightResult = {
  ok: boolean;
  summary: "ok" | "warn" | "fail";
  checks: PreflightCheck[];
};

export type CostLine = {
  item: string;
  qty: number;
  unit: string;
  unit_cost: number;
  cost: number;
};

export type CostEstimate = {
  currency: string;
  total: number;
  lines: CostLine[];
  is_estimate: boolean;
  note: string;
  plan?: LoopPlan; // ambient estimates only
  /** Ambient: what the scene's picture alone costs, and what generating costs once it has one. */
  picture_cost?: number;
  after_picture_total?: number;
};

/** How an ambient loop is produced on the configured video model. */
export type LoopPlan = {
  model: string;
  max_clip_seconds: number;
  caps_known: boolean;
  supports_last_frame: boolean;
  strategy: "single" | "chain" | "drift";
  segments: number[];
  anchored: boolean;
  closed: boolean;
  join_crossfade: number;
  seam_crossfade: number;
  loop_seconds: number;
  unit_seconds: number;
  repeats: number;
  provider_calls: number;
  notes: string[];
  /** Less repetition: loop clips in the scene, their labels, exact-repeat period. */
  variants?: number;
  variant_labels?: string[];
  repeat_every_seconds?: number;
  /** False: the video model works from text alone, so a picture isn't used for the video. */
  picture_usable?: boolean;
};

/** Who a Studio result is for; "none" (id 0) = nobody yet. */
export type StudioOwnerKind = "avatar" | "ingredient" | "none";

/** A deleted character ("avatar") or scene, style or object that can still be put back. */
export type DeletedCast = {
  id: number;
  kind: "avatar" | "ingredient";
  /** Its id before, and again once it is put back. */
  ref_id: number;
  ingredient_kind: string;
  name: string;
  pictures: number;
  projects: number;
  deleted_at: string;
  /** Deleted for good after this. */
  gone_at: string;
};

export type StudioJob = {
  id: number;
  owner_kind: StudioOwnerKind;
  owner_id: number;
  output_kind: "image" | "video_clip";
  /** The owner's own name for it ("" = none). */
  name?: string;
  /** In the bin since (null = it isn't). */
  binned_at?: string | null;
  prompt: string;
  duration_seconds: number;
  provider: string;
  provider_model: string;
  status: string;
  result_path: string;
  result_asset_id: number | null;
  error: string;
  created_at: string;
  updated_at: string;
  /** What the user asked to avoid (the Settings defaults are added server-side). */
  negative_prompt?: string;
  reference_asset_ids?: number[];
  /** "" = the default for the owner (scene 16:9, anyone else 9:16). */
  aspect_ratio?: string;
  /** Only on the create response: every job id the request made (incl. this one). */
  batch_ids?: number[];
  favorite?: boolean;
  /** Short display tag, e.g. "Front view" on a character-sheet job; "" otherwise. */
  label?: string;
  /** Money recorded for this job so far; null = nothing recorded yet. */
  cost_usd?: number | null;
  cost_is_estimate?: boolean;
  /** "Animate this": the Studio picture or Cast picture the clip starts from. */
  first_frame_job_id?: number | null;
  first_frame_asset_id?: number | null;
  /** A finished clip's real size and length; null = not measured (show the requested values). */
  result_width?: number | null;
  result_height?: number | null;
  result_duration_seconds?: number | null;
  /** Ids in reference_asset_ids whose picture was deleted since. */
  missing_reference_ids?: number[];
  /** "" = made from a prompt; else the picture operation that made it
   *  ("extract_frame": a frame saved from a clip or an uploaded video;
   *  "join_clips": finished clips played back to back, see options.job_ids;
   *  "upload_video": a video uploaded from this device, kept as a clip;
   *  "upload_image": a photo from this device, kept as a picture;
   *  "edit": "Change this", a new version of a picture made from the picture
   *  and a sentence, its prompt). */
  operation?: "" | ImageOp | "extract_frame" | "join_clips" | "upload_video" | "upload_image" | "edit";
  /** The Studio picture (or, for a saved frame, the clip) an operation ran on ("from #12"). */
  source_job_id?: number | null;
  /** The Cast/ingredient picture an operation ran on. */
  source_asset_id?: number | null;
  /** The Studio folder it is in; null = none. */
  folder_id?: number | null;
  /** Who it is kept with (at most one of the two); owner_kind and owner_id are who it was made under. */
  for_avatar_id?: number | null;
  for_ingredient_id?: number | null;
  /** Operation options: {} for removal, {factor: 2|4} for upscale; for joined
   *  clips the clip ids in order, the transition and whether it has sound. */
  options?: {
    factor?: number;
    job_ids?: number[];
    transition?: JoinTransition;
    crossfade?: number;
    has_audio?: boolean;
    /** "Continue this clip": the clip this one carries on from, and whether
     *  it is joined after it once finished. */
    continues_job_id?: number;
    auto_join?: boolean;
    /** The join with the original once made, or why there is none
     *  ("Not joined: the original was deleted"). */
    join_job_id?: number;
    join_note?: string;
    /** On that join: the continuation it was made for. */
    auto_join_for?: number;
    /** An uploaded video: its file name. */
    upload?: string;
  } & Record<string, unknown>;
  /** A Sogni picture made from reference pictures runs on one of Sogni's
   *  editors: the one that really ran (name and id); null = the picked model ran. */
  ran_on_name?: string | null;
  ran_on_editor?: string | null;
  /** What the reference pictures are for when Sogni picks an editor:
   *  "identity" = one is a Cast character's picture; null = no references. */
  ref_intent?: PictureIntent | null;
  /** A clip: whether sound was asked for; null = a picture, or a clip made before the choice existed. */
  audio?: boolean | null;
};

/** What reference pictures are for when Sogni picks an editor. */
export type PictureIntent = "identity" | "guide";

/** A Sogni editor: what a Sogni picture model runs as when it gets reference pictures. */
export type SogniEditor = {
  id: string;
  name: string;
  /** The model's own edit version (not a default it falls back to). */
  own: boolean;
  /** One picture as Spend counts it: "free (Free Spark)" for a Sogni editor on Free Spark. */
  price_text: string;
  /** USD Spend counts for one picture (0 on Free Spark); each further picture adds usd_per_ref. */
  usd: number;
  usd_per_ref: number;
  max_refs: number;
  /** The editor used instead with more than max_refs pictures. */
  over_max?: SogniEditor | null;
};

/** Per intent, the editor a Sogni model runs as; null = it doesn't go to an editor. */
export type WithPictures = { identity: SogniEditor | null; guide: SogniEditor | null };

export type ImageOp = "remove_background" | "upscale";

/** How each joined clip leads into the next: a straight cut or a short dissolve. */
export type JoinTransition = "cut" | "dissolve";

/** Join clips: how many clips may be joined at once. */
export const JOIN_MIN_CLIPS = 2;
export const JOIN_MAX_CLIPS = 12;

/** GET /api/studio/jobs/{id}/continue: what "Continue this clip" starts from. */
export type ContinueInfo = {
  /** The prompt to prefill (a joined clip's last clip's; "" for an uploaded video). */
  prompt: string;
  negative_prompt: string;
  /** The aspect the new clip keeps ("" = the owner's default). */
  aspect_ratio: string;
  /** The model used when none is picked; "" = none can start from a picture. */
  model: string;
  duration_seconds: number;
  /** Whether the new clip asks for sound unless the Sound switch says: as the
   *  clip it continues (a joined clip's last clip; an uploaded video's own sound). */
  audio: boolean;
};

export type ContinueBody = {
  prompt: string;
  negative_prompt?: string;
  model?: string;
  duration_seconds?: number;
  /** Join the new clip after the original once it is finished (on by default). */
  auto_join?: boolean;
  /** Ask the model for its own sound; left out = as the clip it continues (ContinueInfo.audio). */
  audio?: boolean;
};

/** Which frame of a video to save as a picture: "first", "last" or a time in seconds. */
export type FrameAt = "first" | "last" | number;

/** GET /api/studio/operations/estimate: cost and output size before running. */
export type ImageOpEstimate = {
  op: ImageOp;
  model: string;
  model_name: string;
  provider: string;
  cost_usd: number;
  is_estimate: boolean;
  free: boolean;
  factor: number | null;
  output_width: number | null;
  output_height: number | null;
  too_large: boolean;
  message: string;
};

/** One model offered for a picture operation. */
export type ImageOpModel = {
  id: string;
  name: string;
  description: string;
  provider: string;
  price_text: string;
  free: boolean;
  usable: boolean;
  factors: number[];
  active: boolean;
};

/** Which picture an operation runs on: a Studio job or a Cast picture. */
export type ImageOpSource = { jobId: number } | { assetId: number };

/** Filters for the Studio library list. All optional and combinable; newest first. */
/** A Studio folder: only for finding things, never who they are for. */
export type StudioFolder = { id: number; name: string; count: number };

export type StudioFolders = {
  folders: StudioFolder[];
  everything: number;
  /** Kept with nobody, in no folder, and not failed. */
  unsorted: number;
  /** In the bin, and how many days it keeps something. */
  binned: number;
  bin_days: number;
};

export type StudioMoved = { id: number; from_folder_id: number | null };
export type StudioAssigned = { id: number; from_kind: StudioOwnerKind; from_id: number };

export type StudioJobsQuery = {
  folder_id?: number;
  /** Only results kept with nobody and in no folder. */
  unsorted?: boolean;
  /** Kept with them, or saved as one of their Cast pictures ("none", 0 = with nobody). */
  for_kind?: StudioOwnerKind;
  for_id?: number;
  /** Case-insensitive substring of the name, the prompt or the label. */
  q?: string;
  /** Only what is in the bin (left out: only what isn't). */
  binned?: boolean;
  favorite?: boolean;
  output_kind?: "image" | "video_clip";
  /** "active" = still pending/running; "completed" includes saved ones. */
  status?: "completed" | "failed" | "active";
  /** 1..200, default 50. */
  limit?: number;
  /** Only jobs with a smaller id (the next page). */
  before_id?: number;
  /** Default newest. By name: a result's name, or else its words. */
  sort?: StudioSort;
  /** The last result of the page before, in the same order. */
  after_id?: number;
  /** Comma-separated ids (max 200) to list before the others, on the first page. */
  top?: string;
};

export type StudioSort = "newest" | "oldest" | "name";

export type StudioBulkSaveResult = {
  saved: Asset[];
  skipped: { id: number; reason: string }[];
};

export type StudioRetryBody = {
  /** ""/null = keep the source job's model. */
  model?: string | null;
  prompt?: string | null;
  negative_prompt?: string | null;
  aspect_ratio?: "9:16" | "16:9" | "1:1" | null;
  /** A clip's sound; null/left out = as the source clip. */
  audio?: boolean | null;
};

export type CharacterSheetView = { id: string; label: string; aspect_ratio: string };

export type CharacterSheetBody = {
  avatar_id: number;
  folder_id?: number | null;
  views?: string[];
  /** null = the avatar's own pictures. */
  reference_asset_ids?: number[] | null;
  model?: string | null;
  style?: string;
  negative_prompt?: string;
};

export type StudioAspect = "" | "9:16" | "16:9" | "1:1";

export type StudioGenerateBody = {
  /** The Studio folder it goes in. */
  folder_id?: number | null;
  owner_kind: StudioOwnerKind;
  owner_id: number;
  prompt: string;
  negative_prompt?: string;
  reference_asset_ids?: number[];
  model?: string;
  duration_seconds?: number;
  /** null = the owner's default aspect. */
  aspect_ratio?: "9:16" | "16:9" | "1:1" | null;
  /** 1..4, images only. */
  variations?: number;
  /** Clips only, at most one: start from a finished Studio picture or a Cast picture. */
  first_frame_job_id?: number | null;
  first_frame_asset_id?: number | null;
  /** Clips only: ask the model for its own sound (default true; models that can't make sound ignore it). */
  audio?: boolean;
};

/** A Studio clip filed as a shot's take (POST …/takes/from-studio). */
export type TakeFromStudio = Take & {
  /** "" = the clip fits; otherwise one or two plain sentences. */
  warning: string;
  /** The length kept (a longer clip is trimmed to the shot). */
  duration_seconds: number | null;
};

/** One entry of the video model list. */
export type VideoModelOption = {
  id: string;
  name: string;
  description: string;
  /** The model can start a clip from a picture ("Animate this"). */
  first_frame?: boolean;
  /** Rough price in plain words ("about $0.30 per 5 s"); "" = unknown. */
  price_text?: string;
  /** The model makes its own sound when asked (Studio's Sound switch). */
  supports_audio?: boolean;
  /** Its rough price with sound (only when supports_audio). */
  audio_price_text?: string;
};

export type PromptDefaults = { image: string; video: string };
export type EnhanceKind = "image" | "video" | "script" | "scene";

/** Adult mode (Settings → Adult content). */
export type ContentMode = {
  /** false: adult content is turned off for this deployment (ADULT_FEATURES=false); hide every adult setting. */
  available?: boolean;
  adult: boolean;
  /** ADULT_MODE: what null goes back to. */
  default: boolean;
  /** Set in Settings (not following the default). */
  explicit: boolean;
  /** The text model adult mode uses (planning, Enhance, scene rewrites). */
  text_model: string;
  /** The planner chosen in Settings → Models (used while adult mode is off). */
  planner: string;
  /** The model that checks prompts (and Cast cards' text) for minors before they're sent, and the
   * model that looks at the pictures on Cast cards (CHARACTER_PICTURE_CHECK_MODEL, through OpenRouter). */
  safety_check?: {
    model: string;
    available: boolean;
    note?: string;
    picture_model?: string;
    picture_available?: boolean;
  };
  /** Cast characters marked "adult content allowed" (fictional, or the person consented), whose tick holds. */
  adult_ok_avatars?: number[];
  /** Ticked characters' pictures not checked yet, by character id (added since, or the check couldn't run):
   * they keep the filter until checked. */
  adult_ok_unchecked?: Record<string, number>;
  /** Ticked characters' pictures the picture model wouldn't judge, by character id: they keep the filter. */
  adult_ok_declined?: Record<string, { id: number; name: string }[]>;
  /** Ticked characters whose added pictures are being checked now. */
  adult_ok_checking?: number[];
  /** Why a check of an added picture took a character's tick off, by character id. */
  adult_ok_notices?: Record<string, string>;
  /** Ticks that no longer hold (the card changed, or it was ticked before the current check): tick again. */
  adult_ok_stale?: number[];
  /** Ticking (PUT …/avatars/{id}): the pictures the picture model wouldn't judge (they keep the filter). */
  notice?: string;
};

/** What the AI safety check remembers (Settings → Adult content). */
export type SafetyMemory = { refusals: number; oks: number };

export type PromptPreset = {
  id: string;
  name: string;
  kind: "image" | "video";
  prompt: string;
  negative_prompt: string;
  model: string;
  aspect_ratio: StudioAspect;
  created_at: string;
};
export type PromptPresetIn = Omit<PromptPreset, "id" | "created_at">;

export type CustomModel = {
  id: number;
  name: string;
  kind: "character_lora" | "style_lora" | "voice_clone";
  owner_kind: "avatar" | "ingredient";
  owner_id: number;
  training_asset_ids_json: number[];
  config_json: Record<string, unknown>;
  provider: string;
  provider_model_id: string;
  provider_job_id: string;
  status: "pending" | "training" | "completed" | "failed" | "cancelled";
  progress: number;
  error: string;
  cost_usd: number;
  created_at: string;
  updated_at: string;
  completed_at?: string | null;
};

// --- Ambient (hour-long seamless-loop scenes) ---

export type AmbientSource = "video" | "image_drift";
export type AmbientLook = "photoreal" | "cinematic" | "painterly" | "watercolor" | "anime" | "claymation" | "dreamy";

/** A typed scene description rewritten as a real photograph (server-made). */
export type PhotoRewrite = { source: string; scene: string; light: string; camera: string };

export type AmbientConfig = {
  scene_preset: string;
  scene_prompt: string;
  /** Photoreal: rewrite a typed description as a photograph for the image model. */
  rewrite_prompt: boolean;
  photo?: PhotoRewrite | null;
  source: AmbientSource;
  loop_seconds: number;
  total_seconds: number;
  crossfade_seconds: number;
  /** Render-time: "auto" sizes the seam blend from the measured join (and a
   *  jumping loop asks before rendering); "blend" uses crossfade_seconds as set. */
  seam_mode?: SeamMode;
  slow_factor: number;
  fade_seconds: number;
  music_mood: string;
  music_prompt: string;
  music_volume: number;
  /** Video model for the loop clip ("" = the deployment default). */
  model_override: string;
  /** Image model for the scene's stills ("" = recommended, with a fallback). */
  still_model: string;
  chain_segments: boolean;
  music_bed_seconds: number;
  output_resolution: "1080p" | "4k";
  look: AmbientLook;
  look_strength: number;
  time_of_day: string;
  weather: string;
  sound: string; // "none" | "auto" | sound preset id
  sound_prompt: string;
  sound_volume: number;
  /** Set by the /picture endpoints: "" = generated at loop time. */
  picture_origin: "" | "upload" | "generated" | "studio" | "asset";
  /** Less repetition: several takes of the scene, or day → night. */
  variety: "none" | "takes" | "day_night";
  variations: number;
  /** Overlays (render-time; changing them keeps the loop). */
  overlay_title: string;
  title_seconds: number;
  watermark: string;
  watermark_position: Corner;
  watermark_opacity: number;
  timer: "none" | "countdown" | "elapsed";
  timer_position: Corner;
};

export type Corner = "top_left" | "top_right" | "bottom_left" | "bottom_right";

export type ScenePreset = {
  id: string;
  label: string;
  emoji: string;
  tagline: string;
  prompt: string;
  music_mood: string;
  palette: [string, string];
  preview_url: string | null;
};

export type MusicMood = { id: string; label: string; prompt: string };
export type AmbientOption = { id: string; label: string };

/** A model offered up front in the scene builder, with what it's like. */
export type ModelChoice = {
  id: string;
  label: string;
  note: string;
  est_cost: number | null;
  recommended: boolean;
  experimental: boolean;
};

export type AmbientPresets = {
  scenes: ScenePreset[];
  music_moods: MusicMood[];
  sounds?: MusicMood[];
  /** What "Match the scene" picks: by weather first, then by preset. */
  auto_sound_by_scene?: Record<string, string>;
  auto_sound_by_weather?: Record<string, string>;
  looks?: AmbientOption[];
  times_of_day?: AmbientOption[];
  weathers?: AmbientOption[];
  loop_options: number[];
  total_options: number[];
  aspect_options: string[];
  still_models?: ModelChoice[];
  video_models?: ModelChoice[];
  /** What "" means on this deployment. */
  default_still_model?: string;
  default_video_model?: string;
  /** The default's provider is switched off in Settings → API keys. */
  default_still_off?: boolean;
  default_video_off?: boolean;
};

export type LoopLevel = "good" | "warn" | "bad";
export type SeamMode = "auto" | "blend";
export type SeamVerdict = "seamless" | "slight_jump" | "visible_jump" | "snap";

/** What the render does at the loop's join (backend seam_treatment). */
export type SeamTreatment = {
  blend_seconds: number;
  /** The measured join (worst of the scene's clips); null before a reading and for Still + drift. */
  verdict: SeamVerdict | null;
  ratio: number | null;
  /** measured: from the reading; plan: not measured yet (the setting); drift: no blend needed. */
  basis: "measured" | "plan" | "drift";
  /** False: the blend won't hide the jump, so a render asks first. */
  covers: boolean;
  /** True: the render loops a found stretch of the clip (see LoopPoint); verdict and ratio are its join's. */
  loop_point?: boolean;
};

/** The stretch of the loop clip the render loops (backend loop_point), in clip seconds. */
export type LoopPoint = {
  in_seconds: number;
  out_seconds: number;
  /** out − in in the finished video (slow-down applied). */
  loop_seconds: number;
  crossfade: number;
  ratio: number;
  raw_ratio: number | null;
  verdict: SeamVerdict;
  calm: boolean;
  /** Grey RMS (0-255) between the two pictures the dissolve mixes; above ~30 a double image. */
  mismatch: number | null;
  mismatch_ok: boolean;
  /** The take snaps to its last frame; its snapping tail is left out of the loop. */
  snap: boolean;
  /** The video opens on the clip's own first frames before the first loop. */
  intro: boolean;
  /** "Use the whole clip": kept but not used. */
  off: boolean;
  /** False with variations: they loop whole clips. */
  applies: boolean;
};

/** The last "find a better loop point" run. */
export type LoopPointState = {
  status: "running" | "done" | "failed";
  found: boolean | null;
  message: string;
  started_at?: string | null;
  finished_at?: string | null;
};

/** POST /render's 409 for a loop that visibly jumps (see SeamTreatment.covers). */
export type SeamJump = {
  code: "seam_jump";
  /** Names the clip that jumps (a variation can, while the loop clip is clean) and says how. */
  message: string;
  ratio: number | null;
  /** Which clip: 0 the loop clip, 1.. its variations. Absent from older servers. */
  clip?: number;
  blend_seconds: number;
  repeat_every_seconds: number;
};

/** POST /render's 409 when the loop clip's join couldn't be measured (the
 *  measurement failed or took too long): it may jump; render anyway? */
export type SeamUnmeasured = {
  code: "seam_unmeasured";
  message: string;
  blend_seconds: number;
};

export type SeamAsk = SeamJump | SeamUnmeasured;

/** Local measurement of one loop clip: how it joins, flickers, freezes, drifts. */
export type LoopHealth = {
  shot_id: number;
  measured_at: string;
  clip_seconds: number;
  sample_fps: number;
  seam: {
    verdict: SeamVerdict;
    /** After the render's blend is considered; raw_level is the clip's own. */
    level: LoopLevel;
    raw_level?: LoopLevel | null;
    treatment?: SeamTreatment | null;
    text: string;
    difference: number;
    typical: number;
    max_step?: number | null;
    ratio: number;
    blend_seconds?: number;
  };
  flicker: { verdict: "none" | "slight" | "strong"; level: LoopLevel; text: string; percent: number };
  frozen: {
    verdict: "none" | "some" | "long" | "not_checked";
    level: LoopLevel;
    text: string;
    longest_seconds: number;
    total_seconds: number;
    at_seconds: number | null;
  };
  drift: { verdict: "none" | "slight" | "strong"; level: LoopLevel; text: string; distance: number };
  /** Path under the API: the last seconds of the loop, then its first seconds. */
  seam_preview_url: string;
  /** Where the join plays in the seam preview. */
  join_at_seconds: number;
};

export type LoopHealthResult = { loop_health: LoopHealth | null; variant_loop_health: (LoopHealth | null)[] };

export type AmbientScene = {
  id: number;
  title: string;
  status: string; // draft | generating | planned | completed | failed | cancelled
  aspect_ratio: string;
  total_seconds: number;
  config: AmbientConfig;
  loop_status: string; // pending | submitted | polling | completed | failed
  loop_error: string;
  loop_shot: Shot | null;
  /** Variations 2..N (variation 1 is loop_shot). */
  variant_shots?: Shot[];
  /** Loop health of the loop clip as it is now; null = not measured, or the clip changed since. */
  loop_health?: LoopHealth | null;
  /** One per variant_shots item, same order. */
  variant_loop_health?: (LoopHealth | null)[];
  /** Per clip (loop clip first): a reading exists but from older checks, so it isn't shown. */
  loop_health_outdated?: boolean[];
  /** The blend the render will use at the loop's join, and why. */
  seam_treatment?: SeamTreatment | null;
  /** The found loop stretch of the loop clip (null: the whole clip loops), and the last search. */
  loop_point?: LoopPoint | null;
  loop_point_state?: LoopPointState | null;
  /** Whether "find a better loop point" applies (single-clip video loops only). */
  loop_point_applies?: boolean;
  music_ready: boolean;
  sound_ready?: boolean;
  picture_ready?: boolean;
  /** Changes whenever the picture file is replaced (image cache-bust). */
  picture_version?: string;
  /** Changes whenever the loop clip file is replaced (video cache-bust). */
  clip_version?: string;
  /** "Generating" with nothing making it: offer a reset (cancelRender). */
  stuck?: boolean;
  repeats: number;
  plan: LoopPlan;
  /** Rate-card estimate of what Generate loop would buy now (USD). */
  generate_cost?: number;
  /** Rate-card prices of Generate music, Generate sound and a generated picture (USD). */
  music_cost?: number;
  sound_cost?: number;
  /** Whether Generate sound has a sound to make ("Match the scene" can have nothing to match). */
  sound_resolved?: boolean;
  picture_cost?: number;
  /** Loop clips already made: a new picture or a setting that needs a new clip discards them. */
  loop_at_stake?: { cost: number; from_ledger: boolean; partial: boolean } | null;
  /** A loop that failed part-way and can be continued from the failed clip. */
  resume?: {
    clip: number;
    clips: number;
    take: number;
    takes: number;
    kept_clips: number;
    cost: number;
    error: string;
    /** Resuming keeps the video model the kept clips were made with. */
    model?: string;
    /** Starting over would use a different model (the default changed since). */
    model_changed?: boolean;
  } | null;
  latest_render: Render | null;
  render_count: number;
  created_at: string;
  updated_at: string;
};

export const DEFAULT_AMBIENT_CONFIG: AmbientConfig = {
  scene_preset: "waterfall",
  scene_prompt: "",
  rewrite_prompt: true,
  photo: null,
  source: "video",
  loop_seconds: 30,
  total_seconds: 3600,
  crossfade_seconds: 2,
  seam_mode: "auto",
  slow_factor: 1,
  fade_seconds: 4,
  music_mood: "spa",
  music_prompt: "",
  music_volume: 0.7,
  model_override: "",
  still_model: "",
  chain_segments: true,
  music_bed_seconds: 0,
  output_resolution: "1080p",
  look: "photoreal",
  look_strength: 0.6,
  time_of_day: "any",
  weather: "any",
  sound: "none",
  sound_prompt: "",
  sound_volume: 0.6,
  picture_origin: "",
  variety: "none",
  variations: 3,
  overlay_title: "",
  title_seconds: 8,
  watermark: "",
  watermark_position: "bottom_right",
  watermark_opacity: 0.6,
  timer: "none",
  timer_position: "top_right",
};

export type PublishMeta = {
  title: string;
  description: string;
  tags: string[];
  category_id: string;
  contains_synthetic_media: boolean;
  /** null: not known, the person has to say (a story's video). */
  made_for_kids: boolean | null;
  /** Things to know before publishing this one. */
  notes?: string[];
};

export type YouTubeStatus = {
  configured: boolean;
  connected: boolean;
  channel: { id: string; title: string; thumbnail?: string | null } | null;
  redirect_uri: string;
  connected_at?: string | null;
};

export type PublishJob = {
  id: number;
  render_id: number;
  platform: string;
  status: "queued" | "uploading" | "processing" | "scheduled" | "published" | "failed";
  title: string;
  privacy: string;
  publish_at: string | null;
  contains_synthetic_media: boolean;
  bytes_total: number;
  bytes_sent: number;
  external_id: string;
  external_url: string;
  error: string;
  created_at: string;
  updated_at: string;
  uploaded_at: string | null;
  /** What YouTube says now; read this instead of `status` for the label. */
  state: PublishState;
  /** "" or a plain-language mismatch warning (private lock, removed, processing). */
  warning: string;
  yt_privacy_status: string;
  yt_upload_status: string;
  yt_publish_at: string | null;
  yt_title: string;
  yt_removed: boolean;
  yt_checked_at: string | null;
};

export type PublishState =
  | "uploading" | "published" | "scheduled" | "private" | "processing" | "removed" | "failed";

export type ProjectKind = "storyboard" | "ambient" | "story";

export type PublishFilter = "all" | "scheduled" | "published" | "failed" | "uploading";

export type PublishOverviewItem = {
  id: number;
  render_id: number;
  render_version: number | null;
  /** "Version 3" / "Version 3 · opening B" ("" when unknown). */
  render_version_label?: string;
  project_id: number;
  project_title: string;
  project_kind: ProjectKind;
  project_url: string;
  /** The page with the publish form for this job's render. */
  render_url: string;
  title: string;
  youtube_title: string;
  thumbnail_url: string | null;
  status: PublishJob["status"];
  state: PublishState;
  warning: string;
  error: string;
  privacy: string;
  youtube_privacy: string;
  youtube_upload_status: string;
  publish_at: string | null;
  youtube_publish_at: string | null;
  youtube_reason: string;
  removed: boolean;
  external_id: string;
  external_url: string;
  bytes_total: number;
  bytes_sent: number;
  uploaded_at: string | null;
  checked_at: string | null;
  created_at: string;
};

export type PublishOverviewPage = {
  items: PublishOverviewItem[];
  next_before_id: number | null;
  counts: Record<PublishFilter, number>;
};

export type NotPostedItem = {
  render_id: number;
  render_version: number | null;
  render_version_label?: string;
  project_id: number;
  project_title: string;
  project_kind: ProjectKind;
  project_url: string;
  publish_url: string;
  thumbnail_url: string | null;
  file_available: boolean;
  failed_attempts: number;
  created_at: string;
};

export type NotPostedPage = { items: NotPostedItem[]; next_before_id: number | null };

export type PublishRefreshResult = {
  items: PublishOverviewItem[];
  checked: number;
  removed: number;
  skipped: number;
};

export type ResultsGroupBy = "type" | "preset" | "time_weather" | "length" | "character" | "model" | "aspect" | "hook";

export type ResultRow = {
  publish_job_id: number;
  render_id: number;
  render_version: number | null;
  render_version_label?: string;
  /** "project": the project's spend (without its other openings); "render": an opening's own spend. */
  cost_scope?: "project" | "render";
  hook_variant_id?: number | null;
  hook_base_render_id?: number | null;
  /** "A" for the original opening, "B", "C"… for the hook lab's. */
  hook_label?: string;
  hook_style_key?: string;
  hook_style?: string;
  hook_text?: string;
  project_id: number;
  project_title: string;
  project_kind: ProjectKind;
  project_url: string;
  title: string;
  external_url: string;
  thumbnail_url: string | null;
  state: PublishState;
  warning: string;
  published_at: string;
  age_days: number;
  views: number | null;
  likes: number | null;
  comments: number | null;
  views_per_day: number | null;
  stats_fetched_at: string | null;
  /** Whole-project ledger total. */
  cost_usd: number;
  cost_is_estimate: boolean;
  cost_per_1k_views: number | null;
  views_before: number | null;
  views_change: number | null;
  trend_days: number | null;
  /** Up to the last 30 daily view counts, oldest first. */
  sparkline: number[];
  duration_seconds: number | null;
  length_bucket: string;
  preset: string;
  time_weather: string;
  character: string;
  model: string;
  aspect_ratio: string;
};

export type ResultGroup = {
  key: string;
  videos: number;
  /** Videos with YouTube numbers: views, median, cost per 1k and too_few use only these. */
  videos_with_numbers: number;
  total_views: number;
  median_views: number | null;
  total_cost_usd: number;
  cost_is_estimate: boolean;
  cost_per_1k_views: number | null;
  too_few: boolean;
};

export type ResultsOut = {
  configured: boolean;
  connected: boolean;
  /** Last successful fetch of the numbers. */
  last_refreshed_at: string | null;
  /** Last attempt (successful or not); failed = it ended in an error. */
  last_attempt_at?: string | null;
  last_attempt_failed?: boolean;
  last_attempt_error?: string;
  has_numbers: boolean;
  rows: ResultRow[];
  group_by: ResultsGroupBy;
  group_label: string;
  groups: ResultGroup[];
  /** Base videos with other openings on YouTube, compared at equal age. */
  hook_tests?: HookTest[];
};

export type HookTestEntry = {
  hook_label: string;
  hook_style: string;
  hook_style_key: string;
  hook_text: string;
  is_base: boolean;
  hook_variant_id: number | null;
  render_id: number;
  render_version_label: string;
  publish_job_id: number;
  title: string;
  external_url: string;
  thumbnail_url: string | null;
  published_at: string;
  age_days: number;
  views: number | null;
  likes: number | null;
  views_at_equal_age: number | null;
  views_per_day_equal_age: number | null;
  likes_per_1k_views: number | null;
  cost_usd: number;
  cost_scope: "project" | "render";
  cost_is_estimate: boolean;
  /** How many times this video was uploaded (one entry stands for them all). */
  uploads?: number;
};

export type HookTest = {
  base_render_id: number;
  project_id: number;
  project_title: string;
  project_url: string;
  base_version_label: string;
  equal_age_days: number | null;
  ready: boolean;
  verdict: string;
  leader: string | null;
  entries: HookTestEntry[];
};

// ---------- hook lab (other openings) ----------

export type HookStyle = "question" | "bold_claim" | "stat" | "story" | "contrarian" | "custom" | "original";
export type Shot1Source = "keep" | "take" | "new" | "lipsync";
export type HookVariantStatus = "draft" | "making" | "ready" | "composing" | "completed" | "failed";

export type HookVariant = {
  id: number;
  project_id: number;
  base_render_id: number;
  label: string;
  style: HookStyle | string;
  style_label: string;
  hook_text: string;
  window_seconds: number;
  shot1_source: Shot1Source;
  shot1_take_id: number | null;
  shot1_prompt: string;
  status: HookVariantStatus | string;
  error: string;
  render_id: number | null;
  render_status: string | null;
  version_label: string;
  video_url: string | null;
  thumbnail_url: string | null;
  cost_estimate: number;
  /** Finished renders only. */
  actual_cost: number | null;
  audio_url: string | null;
  /** A guess from the text length, before any audio is made. */
  estimated_seconds: number;
  fits: boolean;
  overflow_seconds: number;
  published: boolean;
  publish_jobs: { id: number; status: string; external_url: string }[];
  created_at: string | null;
  updated_at: string | null;
};

export type HookShot1 = {
  shot_id: number | null;
  shot_order: number;
  shot_type: string;
  seconds: number;
  take_id: number | null;
  lipsynced: boolean;
  prompt: string;
  clip_url: string | null;
  takes: Take[];
  can_redo_talking_head: boolean;
  single_shot: boolean;
};

export type HookBase = {
  render_id: number;
  version: number | null;
  version_label: string;
  created_at: string | null;
  video_url: string;
  thumbnail_url: string | null;
  duration_seconds: number | null;
  audio_seconds: number;
  hook_text: string;
  script: string;
  /** Where the original opening ends (snapped to a pause). */
  window_seconds: number | null;
  opening_audio_url: string | null;
  reusable: boolean;
  reuse_error: string;
  /** How many more openings this version can get (live ones count, labels run out at Z). */
  room: number;
  max_per_base: number;
  shot1: HookShot1 | null;
  published: boolean;
  publish_jobs: { id: number; status: string; external_url: string }[];
  variants: HookVariant[];
};

export type HookLab = {
  project_id: number;
  bases: HookBase[];
  styles: { key: string; label: string }[];
  max_per_request: number;
  suggest_cost_estimate: number;
  tts_cost_per_1k_chars: number;
  youtube_note: string;
};

export type HookSuggestion = {
  style: string;
  style_label: string;
  text: string;
  estimated_seconds: number;
  fits: boolean;
  overflow_seconds: number;
};

export type HookPlanRow = {
  id: number;
  label: string;
  ok: boolean;
  error: string;
  tts_cost: number;
  shot1: { source: Shot1Source; seconds: number; cost: number; lipsync: boolean } | null;
  extra_lipsync: { index: number; shot_id: number; shot_order: number; start: number; seconds: number; cost: number; reason: string }[];
  needed: number[];
  total: number;
  notes: string[];
  warnings: string[];
  lipsync_available: boolean;
  /** Known (from Listen) to be this much too long for the original's time; Make refuses it. */
  too_long_seconds: number;
};

export type HookPlan = {
  variants: HookPlanRow[];
  count: number;
  total: number;
  currency: string;
  is_estimate: boolean;
  summary: string;
};

export type HookVariantSpec = {
  hook_text: string;
  style?: string;
  shot1_source?: Shot1Source;
  shot1_take_id?: number | null;
  shot1_prompt?: string;
};

export type HookPreviewAudio = {
  url: string;
  fits: boolean;
  overflow_seconds: number;
  message: string;
  cost: number;
  reused?: boolean;
  hook_seconds?: number | null;
  tempo?: number | null;
  window_seconds: number;
  duration_seconds?: number;
};

export type StatsRefreshOut = {
  videos: number;
  snapshots: number;
  removed: number;
  skipped: string;
  refreshed_at: string;
};

// --- Model catalog + runtime switching ---

export type ModelKind =
  | "chat" | "image" | "video" | "tts" | "music" | "lipsync" | "bg_removal" | "upscale";

export type CatalogEntry = {
  id: string;
  kind: ModelKind;
  name: string;
  provider: "openrouter" | "gemini" | "elevenlabs" | "sogni" | "runware" | (string & {});
  description: string;
  usable: boolean;
  /** False when its provider is switched off in Settings → API keys (pickers hide it). */
  enabled?: boolean;
  new: boolean;
  active?: boolean;
  created?: number | null;
  context_length?: number | null;
  pricing?: Record<string, number>;
  supported_parameters?: string[];
  supported_voices?: string[];
  output_modalities?: string[];
  durations?: number[];
  max_seconds?: number | null;
  frame_images?: string[];
  resolutions?: string[];
  pricing_skus?: Record<string, string>;
  also_via?: string;
  /** Short catalog note (e.g. Sogni: "Premium Spark", "first frame"). */
  notes?: string;
  /** Rough price in plain words, when the catalog knows it. */
  price_text?: string;
  /** Upscale models: the factors they take (e.g. [2, 4]). */
  factors?: number[];
  suggested?: boolean;
};

export type ActiveModel = {
  model: string;
  provider: string;
  default: string;
  is_default: boolean;
  options: Record<string, string>;
};

export type ModelCatalog = {
  fetched_at: string | null;
  entries: CatalogEntry[];
  errors: Record<string, string>;
  counts: Partial<Record<ModelKind, number>>;
  new_count: number;
  active: Record<ModelKind, ActiveModel>;
};

export type SpendBucket = { key: string; cost_usd: number; count: number };
export type SpendBudget = { monthly_usd: number; hard_stop: boolean; alert_pcts: number[] };
export type SpendSummary = {
  month: string;
  currency: string;
  total_usd: number;
  estimated_usd: number;
  pending: number;
  budget: SpendBudget;
  budget_pct: number | null;
  blocked: boolean;
  mock_mode: boolean;
  by_kind: SpendBucket[];
  by_provider: SpendBucket[];
  by_model: SpendBucket[];
  top_projects: { project_id: number; title: string; project_mode?: string | null; cost_usd: number }[];
  daily: { date: string; cost_usd: number }[];
};
export type SpendEntry = {
  id: number;
  created_at: string;
  provider: string;
  kind: string;
  model: string;
  project_id: number | null;
  render_id: number | null;
  ref: string;
  cost_usd: number;
  is_estimate: boolean;
  source: string;
  note: string;
  project_mode?: string | null;
};
export type OpenRouterAccount = {
  available: boolean;
  reason?: string;
  usage?: number;
  usage_daily?: number;
  usage_monthly?: number;
  limit?: number | null;
  limit_remaining?: number | null;
};

// Most ids one Studio bulk request may carry (the backend's limit).
export const STUDIO_BULK_MAX = 200;

function chunks<T>(xs: T[], size: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < xs.length; i += size) out.push(xs.slice(i, i + size));
  return out;
}

/** Changes results STUDIO_BULK_MAX at a time. When a later part fails, `failed` says why and `moved` has what changed before it. */
async function inParts<T>(ids: number[], change: (part: number[]) => Promise<T[]>): Promise<{ moved: T[]; failed: unknown }> {
  const moved: T[] = [];
  for (const part of chunks(ids, STUDIO_BULK_MAX)) {
    try {
      moved.push(...(await change(part)));
    } catch (failed) {
      if (moved.length === 0) throw failed;
      return { moved, failed };
    }
  }
  return { moved, failed: null };
}

// ---------- live progress (events + activity) ----------

export type AppEventKind =
  | "render"
  | "plan"
  | "ambient_loop"
  | "ambient_render"
  | "studio_job"
  | "training"
  | "publish"
  | "budget"
  | "hook_lab"
  | "sound_story";

/** needs_look: work that stopped to ask (a batch loop that jumps); counts toward the badge. */
export type AppEventStatus = "started" | "progress" | "completed" | "failed" | "cancelled" | "needs_look";

/** One row of the events table, as the stream and /api/events/recent send it. */
export type AppEvent = {
  id: number;
  kind: AppEventKind | string;
  entity_type: string;
  entity_id: number;
  project_id: number | null;
  status: AppEventStatus | string;
  title: string;
  detail: string;
  url: string;
  severity: "info" | "warning" | "error" | string;
  read: boolean;
  created_at: string | null;
};

export type RecentEvents = {
  events: AppEvent[];
  has_more: boolean;
  /** Unread finished / failed events (the badge). */
  unread: number;
  latest_id: number;
};

export type ActivityItem = {
  kind: AppEventKind | string;
  entity_type: string;
  entity_id: number;
  project_id: number | null;
  title: string;
  url: string;
  stage: string;
  status: string;
  started_at: string | null;
};

export type Activity = {
  items: ActivityItem[];
  studio: {
    count: number;
    jobs: { id: number; output_kind: string; status: string; stage: string; prompt: string; label: string; started_at: string | null }[];
  };
  counts: { projects: number; ambient: number; studio: number; training: number; publish: number; sound: number };
};

/** The largest video "Frame from a video" may upload, in MB: the same as the
 *  server's MAX_UPLOAD_BYTES default (backend/app/config.py, 50 MB). */
export const FRAME_VIDEO_MAX_MB = 50;

/** POST a video from this device with its owner (and any other fields) as a
 *  form; answers the new Studio job. */
const inFolder = (id?: number | null): Record<string, string> => (id ? { folder_id: String(id) } : {});

async function postFile(
  path: string,
  file: File,
  owner: { kind: StudioOwnerKind; id: number },
  fields: Record<string, string>,
  fallback: string,
  what: "video" | "photo" = "video",
): Promise<StudioJob> {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("owner_kind", owner.kind);
  fd.append("owner_id", String(owner.id));
  for (const [k, v] of Object.entries(fields)) fd.append(k, v);
  const r = await fetch(`${API_BASE}${path}`, { method: "POST", credentials: "include", body: fd });
  if (!r.ok) {
    const text = await r.text();
    // A proxy in front of the API may refuse a large upload with its own
    // HTML page: never show that, say what went wrong instead. Its limit
    // may be lower than the API's, so no size is named.
    let detail = r.status === 413 ? `This ${what} is too large for the server to accept. Pick a ${what === "video" ? "shorter or " : ""}smaller one.` : fallback;
    try {
      const parsed = JSON.parse(text);
      if (parsed?.detail) detail = typeof parsed.detail === "string" ? parsed.detail : JSON.stringify(parsed.detail);
    } catch {
      /* not JSON: keep the plain message */
    }
    throw new ApiError(`${r.status}: ${detail}`, r.status, detail, r.headers);
  }
  return (await r.json()) as StudioJob;
}


// ---------- Sound Studio (audio stories) ----------

export type SoundStyle =
  | ""
  | "asmr"
  | "whisper"
  | "sleep"
  | "meditation"
  | "cozy"
  | "spooky"
  | "romance"
  | "drama"
  | "adventure"
  | "podcast";
export type SfxDensity = "none" | "low" | "medium" | "high";
export type StoryEnhanceAction = "tighten" | "lengthen" | "asmr" | "sfx" | "sleep" | "reduce_sfx" | "slower" | "adult";
export type StoryEnhanceScope = "selection" | "chapter" | "story";

/** A rain or fire bed under an ASMR or sleep story with no @bed cue ("": none). */
export type BedPreset = "" | "rain" | "fire";

export type StorySettings = {
  style: SoundStyle | string;
  sfx_density: SfxDensity;
  /** The script's @bed cues are made and mixed (default on). */
  beds?: boolean;
  bed_preset?: BedPreset;
  voice_provider?: string;
  voice_model?: string;
  /** Music under the whole story ("": none). */
  music_prompt?: string;
};

export type StoryParse = {
  chapters: { index: number; title: string; line: number; items: number; est_seconds: number }[];
  cast: { name: string; pan: string | null; description: string; declared: boolean }[];
  warnings: { line: number; message: string }[];
  est_seconds: number;
  voiced_chars: number;
  words: number;
  sfx: number;
};

export type StoryEnhanceProposal = {
  status: "running" | "ready" | "failed" | "cancelled";
  action: StoryEnhanceAction;
  scope: StoryEnhanceScope;
  start: number;
  end: number;
  before: string;
  after: string;
  script_version: number;
  done?: number;
  total?: number;
  error?: string;
};

export type SoundStorySummary = {
  id: number;
  title: string;
  kind: "story" | "asmr";
  premise: string;
  target_minutes: number;
  settings: StorySettings;
  script_version: number;
  /** draft | scripting | ready | generating | rendering | completed | failed | cancelled */
  status: string;
  error: string;
  estimated_cost: number;
  actual_cost: number;
  /** What a job is doing while the story is busy: "writer" | "enhance". */
  task: string | null;
  /** In the list of stories: the furthest finished thing past the script. */
  made?: "" | "audio" | "video";
  writer: {
    chapters_done: number;
    chapters: number;
    has_outline: boolean;
    finished: boolean;
    /** The model that wrote the newest chapter ("" for a story from before this was shown). */
    model?: string;
    /** The general writer wrote it, because the story mentions a child. */
    child?: boolean;
  };
  /** Whether the writer's Resume applies (a part-written story). */
  can_resume: boolean;
  /** The voices and sounds (a clips run): progress, and whether its Resume applies. */
  clips: StoryClipsProgress;
  /** The render running now, if any. */
  render?: StoryRenderProgress;
  /** How each character is voiced (NAME → its own choice). */
  cast_voices: Record<string, CastVoice>;
  created_at: string | null;
  updated_at: string | null;
};

export type SoundStory = SoundStorySummary & {
  script_text: string;
  enhance: StoryEnhanceProposal | null;
  parsed: StoryParse;
};

/** A voice a character can be given; `about`: "female, young, british". */
export type StoryVoice = { voice_id: string; name: string; preview_url: string; about: string };

export type SoundConfig = {
  max_minutes: number;
  styles: string[];
  enhance_sync_max: number;
  /** Adult mode is on: the "More adult" rewrite is offered. */
  adult_mode?: boolean;
  minutes_per_chapter: number;
  voices?: {
    default: { provider: string; model: string };
    providers: string[];
    elevenlabs_models: string[];
    openrouter_models: { id: string; name: string }[];
  };
  preview_max_minutes?: number;
  max_clip_chars?: number;
};

/** How one character is voiced (its own choice; else the story's). */
export type CastVoice = {
  provider?: string;
  model?: string;
  voice_id?: string;
  seed?: number;
  voice_settings?: { stability?: number; similarity_boost?: number; style?: number; speed?: number };
  loudness?: number;
  /** How fast the character reads (0.7-1.2, step 0.05); unset: the style's pace. */
  speed?: number;
};

export type StoryClipsProgress = {
  total: number;
  done: number;
  flagged: number;
  made: number;
  reused: number;
  finished: boolean;
  can_resume: boolean;
  preview: { duration: number; clips: number; created_at: string | null } | null;
};

export type SoundClipTake = {
  id: number;
  take_no: number;
  selected: boolean;
  /** done | flagged (failed its check twice: listen before using it) */
  status: string;
  error: string;
  duration: number | null;
  provider: string;
  model: string;
  cost_usd: number;
  attempts: number;
  fingerprint: string;
  lufs: number | null;
  url: string;
  created_at: string | null;
};

/** One cue block: a voice clip (lines merged) or a sound effect. */
export type SoundClipBlock = {
  key: string;
  kind: "voice" | "sfx" | "bed" | "music";
  chapter: number;
  seq: number;
  lines: number[];
  part: number;
  /** The price of a new take. */
  cost: number;
  est_seconds: number;
  speaker?: string;
  tags?: string[];
  text?: string;
  chars?: number;
  provider?: string;
  model?: string;
  prompt?: string;
  seconds?: number;
  placement?: string;
  asset_id?: number | null;
  /** A bed or the music: its layer (ambience | music), whether it is an ambient preset, how many calls make it. */
  layer?: string;
  preset?: boolean;
  parts?: number;
  loop?: boolean;
  /** missing | done | flagged | outdated (made with another voice or model) */
  state: string;
  selected: number | null;
  takes: SoundClipTake[];
};

export type StoryClips = {
  clips: SoundClipBlock[];
  progress: StoryClipsProgress;
  chapters: { index: number; title: string }[];
};

export type StoryPreviewScope = { chapter?: number; start_line?: number; end_line?: number; first_minutes?: number };

export type StoryPreviewResult = {
  duration: number;
  clips: number;
  made: number;
  reused: number;
  flagged: number;
  price: ClipEstimate;
  url: string;
};

export type ClipEstimate = CostEstimate & { clips?: number; missing?: number; stale?: number };

export type SoundAsset = {
  id: number;
  kind: string;
  name: string;
  prompt: string;
  seconds: number;
  loop: boolean;
  provider: string;
  model: string;
  source: string;
  story_id: number | null;
  cost_usd: number;
  created_at: string | null;
  url: string;
  cached?: boolean;
};

export type EffectsRequest = { prompt: string; seconds: number; loop: boolean; variations: number };

export type CallPrice = { calls: number; unit_cost: number; cost: number };

export type StoryEstimate = {
  /** What Generate pays now: the clips still missing. */
  generate: ClipEstimate;
  /** The whole story's price with beds and music (as if nothing were made yet, less what is). */
  full?: CostEstimate & { minutes?: number; voiced_chars?: number };
  write: CallPrice;
  enhance?: CallPrice;
  regenerate?: ClipEstimate;
  preview?: ClipEstimate;
  minutes: number;
};

/** A finished render's file: the whole story (chapter null) or one chapter. */
export type StoryRenderFile = {
  format: "m4a" | "mp3" | "wav";
  chapter: number | null;
  index?: number;
  title?: string;
  bytes: number | null;
  /** Seconds. */
  duration: number | null;
  /** Stream it; add &download=1 to save it. */
  url: string;
};

/** One render of a story (free: the clips already made, mixed, mastered, exported). */
export type StoryRender = {
  id: number;
  /** rendering | completed | failed | cancelled */
  status: string;
  error: string;
  script_version: number;
  /** Made from other takes, timing or settings than the story has now (render again). */
  outdated?: boolean;
  duration: number | null;
  /** M4A and MP3 always; WAV on request. */
  files: StoryRenderFile[];
  /** One file per chapter and format, on request. */
  chapter_files: StoryRenderFile[];
  chapters_txt: { url: string; bytes: number | null } | null;
  chapters: { index: number; title: string; start: number; end: number }[];
  loudness: {
    profile: string;
    target_I: number;
    target_TP: number;
    in: { I: number | null; LRA: number | null; TP: number | null };
    out: { I: number | null; LRA: number | null; TP: number | null };
    gain_db: number;
    sample_rate: number;
    passes: number;
  } | null;
  wav: boolean;
  per_chapter: boolean;
  created_at: string | null;
  updated_at: string | null;
};

export type StoryRenderProgress = {
  running: boolean;
  render_id: number | null;
  /** planning | mixing | mastering | measuring | checking | encoding M4A ... */
  step: string;
  blocks_done: number;
  blocks_total: number;
  /** The chapter being mixed (1-based). */
  chapter: number;
};

/** The video of a finished story: what it can be made of, and the newest one. */
export type StoryVideo = {
  project_id: number | null;
  /** The story's render the chapters are from. */
  sound_render_id: number | null;
  /** Why it can't be made now, in words; "" when it can. */
  blocked: string;
  busy: boolean;
  chapters: {
    index: number;
    title: string;
    start: number;
    end: number;
    /** Chosen last time and still there. `url` is a path on the API. */
    picture: { kind: "studio" | "asset"; id: number; url: string } | null;
  }[];
  duration: number | null;
  dark_after_minutes: number | null;
  /** Gets darker little by little until then, instead of a short fade. */
  night: boolean;
  /** Clips marked to check that are in the story's render. */
  flagged: number;
  error: string;
  video: { render_id: number; created_at: string; outdated: boolean } | null;
};

export type StoryRenders = {
  /** The newest finished render, if any. */
  render: StoryRender | null;
  /** The newest render whatever its outcome (a failed or cancelled one says why). */
  last: StoryRender | null;
  progress: StoryRenderProgress;
};

/** What a render costs ($0) and what would block it now. */
export type StoryRenderEstimate = CostEstimate & {
  blockers: { key: string; kind: string; chapter: number; lines: number[]; speaker: string; text: string; reason: string }[];
  /** Why it can't render now ("" when it can). */
  blocked: string;
  can_render: boolean;
  /** Takes marked to check that are used as they are. */
  flagged_used: number;
  /** A job holds the story, or a cancelled one is still stopping. */
  busy: boolean;
  in_flight: boolean;
  /** Nothing but such a wait blocks it: asking again shortly may find it free. */
  waiting_only: boolean;
  warnings: string[];
  duration: number;
  chapters: number;
  profile: string;
  sizes: { m4a: number; mp3: number; wav: number; per_chapter: number };
  disk: { free: number; needed: number; ok: boolean };
};

export type StoryEnhanceResult =
  | { mode: "sync"; start: number; end: number; before: string; after: string; script_version: number; price: CallPrice }
  | { mode: "job"; job_id: string; start: number; end: number; price: CallPrice };

export const api = {
  base: API_BASE,

  // live progress
  /** The SSE stream's URL (`after` resumes after that event id). */
  eventStreamUrl: (after?: number | null) =>
    `${API_BASE}/api/events/stream${after ? `?after=${after}` : ""}`,
  recentEvents: (opts: { limit?: number; before_id?: number } = {}) => {
    const q = new URLSearchParams();
    if (opts.limit) q.set("limit", String(opts.limit));
    if (opts.before_id) q.set("before_id", String(opts.before_id));
    return req<RecentEvents>(`/api/events/recent?${q}`);
  },
  markEventsRead: (body: { ids: number[] } | { all: true }) =>
    req<{ updated: number; unread: number }>("/api/events/read", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  activeWork: () => req<Activity>("/api/activity/active"),

  // model catalog
  modelCatalog: (kind?: ModelKind) =>
    req<ModelCatalog>(`/api/models/catalog${kind ? `?kind=${kind}` : ""}`),
  refreshModels: () => req<ModelCatalog>("/api/models/refresh", { method: "POST" }),
  activeModels: () => req<Record<ModelKind, ActiveModel>>("/api/models/active"),
  setActiveModel: (
    kind: ModelKind,
    model: string | null,
    opts: { allow_unlisted?: boolean; options?: Record<string, string> } = {}
  ) =>
    req<Record<ModelKind, ActiveModel>>("/api/models/active", {
      method: "PUT",
      body: JSON.stringify({ kind, model, allow_unlisted: !!opts.allow_unlisted, options: opts.options }),
    }),

  // ambient
  ambientPresets: () => req<AmbientPresets>("/api/ambient/presets"),
  ambientEstimate: (config: AmbientConfig) =>
    req<CostEstimate>("/api/ambient/estimate", {
      method: "POST",
      body: JSON.stringify({ config }),
    }),
  listAmbient: () => req<AmbientScene[]>("/api/ambient"),
  getAmbient: (id: number) => req<AmbientScene>(`/api/ambient/${id}`),
  createAmbient: (body: {
    title?: string;
    aspect_ratio?: string;
    config: AmbientConfig;
    generate?: boolean;
  }) => req<AmbientScene>("/api/ambient", { method: "POST", body: JSON.stringify(body) }),
  // discardLoop: go ahead even though the change discards loop clips that are
  // already made (the server answers 409 without it). Same for the picture calls.
  updateAmbient: (
    id: number,
    body: { title?: string; aspect_ratio?: string; config?: AmbientConfig },
    discardLoop = false
  ) =>
    req<AmbientScene>(`/api/ambient/${id}${discardLoop ? "?discard_loop=true" : ""}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  generateAmbientLoop: (id: number, regenerateMusic = true) =>
    req<{ scene_id: number; job_id: string; status: string }>(
      `/api/ambient/${id}/generate-loop?regenerate_music=${regenerateMusic}`,
      { method: "POST" }
    ),
  resumeAmbientLoop: (id: number) =>
    req<{ scene_id: number; job_id: string; status: string }>(`/api/ambient/${id}/resume-loop`, {
      method: "POST",
    }),
  regenerateAmbientMusic: (id: number) =>
    req<AmbientScene>(`/api/ambient/${id}/music`, { method: "POST" }),
  regenerateAmbientSound: (id: number) =>
    req<AmbientScene>(`/api/ambient/${id}/sound`, { method: "POST" }),
  uploadAmbientPicture: async (id: number, file: File, discardLoop = false) => {
    const fd = new FormData();
    fd.append("file", file);
    const r = await fetch(`${API_BASE}/api/ambient/${id}/picture${discardLoop ? "?discard_loop=true" : ""}`, {
      method: "POST",
      credentials: "include",
      body: fd,
    });
    if (!r.ok) {
      let detail = await r.text();
      try {
        detail = JSON.parse(detail).detail ?? detail;
      } catch {
        /* not JSON */
      }
      throw new Error(`${r.status}: ${detail}`);
    }
    return (await r.json()) as AmbientScene;
  },
  generateAmbientPicture: (id: number, discardLoop = false) =>
    req<AmbientScene>(`/api/ambient/${id}/picture/generate${discardLoop ? "?discard_loop=true" : ""}`, {
      method: "POST",
    }),
  ambientPictureFrom: (id: number, body: { asset_id?: number; studio_job_id?: number }, discardLoop = false) =>
    req<AmbientScene>(`/api/ambient/${id}/picture/from${discardLoop ? "?discard_loop=true" : ""}`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  clearAmbientPicture: (id: number, discardLoop = false) =>
    req<AmbientScene>(`/api/ambient/${id}/picture${discardLoop ? "?discard_loop=true" : ""}`, { method: "DELETE" }),
  ambientPictureUrl: (id: number, v?: string | number) =>
    `${API_BASE}/api/ambient/${id}/picture${v ? `?v=${encodeURIComponent(String(v))}` : ""}`,
  ambientSoundUrl: (id: number, v?: string) => `${API_BASE}/api/ambient/${id}/sound${v ? `?v=${encodeURIComponent(v)}` : ""}`,
  generatePresetPreviews: (missingOnly = true) =>
    req<{ presets: string[]; job_id: string | null; status: string }>(
      `/api/ambient/presets/previews?missing_only=${missingOnly}`,
      { method: "POST" }
    ),
  presetPreviewUrl: (path: string) => `${API_BASE}${path}`,
  ambientBatch: (body: { presets: string[]; aspect_ratio: string; config: AmbientConfig; render: boolean }) =>
    req<{ scene_ids: number[]; job_id: string; estimated_total: number; scenes: AmbientScene[] }>(
      "/api/ambient/batch",
      { method: "POST", body: JSON.stringify(body) }
    ),

  // publishing
  publishMeta: (projectId: number, renderId?: number | null) =>
    req<PublishMeta>(
      `/api/projects/${projectId}/publish-meta${renderId ? `?render_id=${renderId}` : ""}`
    ),

  // hook lab (other openings of a finished video)
  hookLab: (projectId: number) => req<HookLab>(`/api/projects/${projectId}/hook-lab`),
  hookSuggest: (projectId: number, baseRenderId: number, n = 3) =>
    req<{
      base_render_id: number;
      original: { text: string; window_seconds: number | null };
      suggestions: HookSuggestion[];
      cost_estimate: number;
    }>(`/api/projects/${projectId}/hook-lab/suggest`, {
      method: "POST",
      body: JSON.stringify({ base_render_id: baseRenderId, n }),
    }),
  hookCreateVariants: (
    projectId: number,
    body: { base_render_id: number; window_seconds?: number | null; variants: HookVariantSpec[] }
  ) =>
    req<{ variants: HookVariant[]; plan: HookPlan }>(`/api/projects/${projectId}/hook-lab/variants`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  hookPlan: (projectId: number, variantIds: number[]) =>
    req<HookPlan>(`/api/projects/${projectId}/hook-lab/plan`, {
      method: "POST",
      body: JSON.stringify({ variant_ids: variantIds }),
    }),
  hookMake: (projectId: number, variantIds: number[]) =>
    req<{ project_id: number; job_id: string; status: string; variant_ids: number[]; plan: HookPlan }>(
      `/api/projects/${projectId}/hook-lab/make`,
      { method: "POST", body: JSON.stringify({ variant_ids: variantIds }) }
    ),
  hookVariant: (id: number) => req<HookVariant>(`/api/hook-variants/${id}`),
  hookPatchVariant: (
    id: number,
    body: Partial<HookVariantSpec> & { window_seconds?: number }
  ) =>
    req<HookVariant & { plan: HookPlanRow }>(`/api/hook-variants/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  hookDeleteVariant: (id: number, deleteRender = false) =>
    req<{ id: number; deleted: boolean; render_kept: boolean; render_id: number | null }>(
      `/api/hook-variants/${id}${deleteRender ? "?delete_render=true" : ""}`,
      { method: "DELETE" }
    ),
  hookCancelVariant: (id: number) =>
    req<HookVariant>(`/api/hook-variants/${id}/cancel`, { method: "POST" }),
  hookPreviewAudio: (id: number) =>
    req<HookPreviewAudio>(`/api/hook-variants/${id}/preview-audio`, { method: "POST" }),
  youtubeStatus: () => req<YouTubeStatus>("/api/youtube/status"),
  youtubeConnectUrl: () => req<{ url: string }>("/api/youtube/connect"),
  youtubeDisconnect: () => req<YouTubeStatus>("/api/youtube/disconnect", { method: "POST" }),
  publishYouTube: (
    renderId: number,
    body: {
      title: string;
      description: string;
      tags: string[];
      category_id: string;
      privacy: "private" | "unlisted" | "public";
      publish_at?: string | null;
      made_for_kids: boolean;
      contains_synthetic_media: boolean;
      set_thumbnail: boolean;
      /** Required to upload a render that is already on (or uploading to) YouTube. */
      confirm_duplicate?: boolean;
    }
  ) =>
    req<PublishJob>(`/api/renders/${renderId}/publish/youtube`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  renderPublishJobs: (renderId: number) => req<PublishJob[]>(`/api/renders/${renderId}/publish-jobs`),
  /** Resume a failed upload. `confirmNewUpload` is needed when it would make
   * a new YouTube video (YouTube rejected the old one, or the render is
   * already on YouTube by another upload). */
  retryPublishJob: (jobId: number, confirmNewUpload = false) =>
    req<PublishJob>(`/api/publish-jobs/${jobId}/retry`, {
      method: "POST",
      body: JSON.stringify({ confirm_new_upload: confirmNewUpload }),
    }),
  publishingJobs: (
    opts: { status?: PublishFilter; q?: string; limit?: number; before_id?: number | null; ids?: number[] } = {}
  ) => {
    const p = new URLSearchParams();
    if (opts.status && opts.status !== "all") p.set("status", opts.status);
    if (opts.q) p.set("q", opts.q);
    if (opts.limit) p.set("limit", String(opts.limit));
    if (opts.before_id != null) p.set("before_id", String(opts.before_id));
    for (const id of opts.ids ?? []) p.append("ids", String(id));
    const qs = p.toString();
    return req<PublishOverviewPage>(`/api/publishing/jobs${qs ? `?${qs}` : ""}`);
  },
  publishingNotPosted: (opts: { limit?: number; before_id?: number | null } = {}) => {
    const p = new URLSearchParams();
    if (opts.limit) p.set("limit", String(opts.limit));
    if (opts.before_id != null) p.set("before_id", String(opts.before_id));
    const qs = p.toString();
    return req<NotPostedPage>(`/api/publishing/not-posted${qs ? `?${qs}` : ""}`);
  },
  refreshPublishJob: (jobId: number) =>
    req<PublishOverviewItem>(`/api/publish-jobs/${jobId}/refresh`, { method: "POST" }),
  refreshPublishJobs: (ids: number[]) =>
    req<PublishRefreshResult>("/api/publish-jobs/refresh", {
      method: "POST",
      body: JSON.stringify({ ids }),
    }),
  results: (groupBy: ResultsGroupBy = "type") =>
    req<ResultsOut>(`/api/results?group_by=${encodeURIComponent(groupBy)}`),
  refreshResults: () => req<StatsRefreshOut>("/api/results/refresh", { method: "POST" }),
  /** Backend-relative paths (e.g. thumbnail_url) → absolute URL. */
  backendUrl: (path: string) => `${API_BASE}${path}`,

  /** 409 with a SeamAsk detail (see seamAskOf) when the loop visibly jumps or its join couldn't be
   *  measured; acceptSeam renders anyway (and the worker won't stop on a jump it finds). */
  renderAmbient: (id: number, acceptSeam = false) =>
    req<{ scene_id: number; job_id: string; status: string }>(
      `/api/ambient/${id}/render${acceptSeam ? "?accept_seam=true" : ""}`,
      { method: "POST" },
    ),
  publicAsset: (token: string) => `${API_BASE}/api/public-assets/${token}`,
  studioPreview: (jobId: number) => `${API_BASE}/api/studio/jobs/${jobId}/preview`,
  /** A small copy of a picture, or a still image of a clip, from its full address (studioPreview, publicAsset):
   *  "s" for a small tile, "m" for a large one. */
  small: (url: string, size: "s" | "m") => `${url}${url.includes("?") ? "&" : "?"}thumb=${size}`,
  /** A Studio or Cast picture converted to JPG or PNG. */
  pictureAs: (of: { jobId?: number; assetId?: number }, ext: "jpg" | "png") =>
    `${API_BASE}/api/${of.jobId ? `studio/jobs/${of.jobId}` : `assets/${of.assetId}`}/preview?as=${ext}`,
  renderDownload: (id: number) => `${API_BASE}/api/renders/${id}/download`,
  /** `v`: the cover's version (composition_json.cover), so a changed one is shown at once. */
  renderThumb: (id: number, v?: number) => `${API_BASE}/api/renders/${id}/thumbnail${v ? `?v=${v}` : ""}`,
  /** The words on a story video's cover now, and the ones to start with. */
  getCover: (id: number) => req<{ words: string; place: CoverPlace; suggested: string }>(`/api/renders/${id}/cover`),
  previewCover: (id: number, body: { words: string; place: CoverPlace }) =>
    req<{ image: string; cut: boolean }>(`/api/renders/${id}/cover/preview`, { method: "POST", body: JSON.stringify(body) }),
  /** No words: the picture as it was. */
  saveCover: (id: number, body: { words: string; place: CoverPlace }) =>
    req<Render>(`/api/renders/${id}/cover`, { method: "PUT", body: JSON.stringify(body) }),
  exportRendersUrl: (projectId: number) =>
    `${API_BASE}/api/projects/${projectId}/renders/export`,
  shotClip: (projectId: number, shotId: number, v?: string) =>
    `${API_BASE}/api/projects/${projectId}/shots/${shotId}/clip${v ? `?v=${encodeURIComponent(v)}` : ""}`,
  publicRender: (token: string) => `${API_BASE}/api/public-renders/${token}`,
  publicRenderThumb: (token: string) => `${API_BASE}/api/public-renders/${token}/thumbnail`,
  publicRenderMeta: (token: string) =>
    req<{ title: string; aspect_ratio: string; created_at: string; disclosure: string }>(
      `/api/public-renders/${token}/meta`
    ),

  // auth
  authStatus: () => req<{ authenticated: boolean }>("/api/auth/status"),
  login: (password: string, code?: string) =>
    req<{ ok: boolean; mfa_required?: boolean }>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify(code ? { password, code } : { password }),
    }),
  logout: () => req<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),
  logoutAll: () => req<{ ok: boolean }>("/api/auth/logout-all", { method: "POST" }),
  mfaStatus: () =>
    req<{
      enabled: boolean;
      backup_codes_left: number;
      enabled_at?: string;
      session_hours: number;
      active_sessions: number;
    }>("/api/auth/mfa"),
  mfaSetup: () =>
    req<{ secret: string; otpauth_uri: string; qr_svg: string }>("/api/auth/mfa/setup", {
      method: "POST",
    }),
  mfaEnable: (code: string) =>
    req<{ ok: boolean; backup_codes: string[] }>("/api/auth/mfa/enable", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),
  mfaBackupCodes: (code: string) =>
    req<{ ok: boolean; backup_codes: string[] }>("/api/auth/mfa/backup-codes", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),
  mfaDisable: (password: string, code: string) =>
    req<{ ok: boolean }>("/api/auth/mfa/disable", {
      method: "POST",
      body: JSON.stringify({ password, code }),
    }),

  // providers
  providerStatus: () => req<Record<string, any>>("/api/providers/status"),
  videoModels: () => req<VideoModelOption[]>(
    "/api/providers/openrouter/video-models"
  ),
  imageModels: () =>
    req<
      {
        id: string;
        name: string;
        description: string;
        price_text?: string;
        with_pictures?: WithPictures | null;
        /** It can change a picture it is sent ("Change this"). */
        takes_pictures?: boolean;
      }[]
    >("/api/providers/openrouter/image-models"),
  voices: () => req<Voice[]>("/api/providers/elevenlabs/voices"),
  captionStyles: () => req<string[]>("/api/providers/caption-styles"),
  healthCheck: () =>
    req<{
      ok: boolean;
      results: {
        group: string;
        mode: string;
        ok: boolean;
        message: string;
        latency_ms?: number;
      }[];
    }>("/api/providers/health-check", { method: "POST" }),
  systemInfo: () => req<SystemInfo>("/api/system/info"),

  // in-app API keys (values are write-only: the server never returns them)
  listApiKeys: () => req<ApiKeysResponse>("/api/settings/keys"),
  setApiKey: (name: string, value: string) =>
    req<ApiKeyStatus>(`/api/settings/keys/${encodeURIComponent(name)}`, {
      method: "PUT",
      body: JSON.stringify({ value }),
    }),
  clearApiKey: (name: string) =>
    req<ApiKeyStatus>(`/api/settings/keys/${encodeURIComponent(name)}`, { method: "DELETE" }),
  testApiKey: (name: string) =>
    req<ApiKeyTestResult>(`/api/settings/keys/${encodeURIComponent(name)}/test`, { method: "POST" }),
  setProviderOptions: (name: string, options: Record<string, boolean | null>) =>
    req<ApiKeyStatus>(`/api/settings/keys/${encodeURIComponent(name)}/options`, {
      method: "PUT",
      body: JSON.stringify(options),
    }),
  setProviderEnabled: (name: string, enabled: boolean | null) =>
    req<ApiKeyStatus>(`/api/settings/keys/${encodeURIComponent(name)}/enabled`, {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    }),
  seedDemo: () =>
    req<{ ok: boolean; already_seeded: boolean; counts: { avatars: number; projects: number } }>(
      "/api/system/seed",
      { method: "POST" }
    ),

  // avatars
  listAvatars: () => req<Avatar[]>("/api/avatars"),
  getAvatar: (id: number) => req<Avatar>(`/api/avatars/${id}`),
  createAvatar: (body: Partial<Avatar>) =>
    req<Avatar>("/api/avatars", { method: "POST", body: JSON.stringify(body) }),
  updateAvatar: (id: number, body: Partial<Avatar>) =>
    req<Avatar>(`/api/avatars/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  /** A character goes to "Recently deleted" (castBin), its pictures with it. */
  deleteAvatar: (id: number) => req<void>(`/api/avatars/${id}`, { method: "DELETE" }),
  uploadAvatarAsset: async (
    id: number,
    file: File,
    asset_type: string,
    rights: boolean
  ) => {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("asset_type", asset_type);
    fd.append("rights_confirmed", String(rights));
    const r = await fetch(`${API_BASE}/api/avatars/${id}/assets`, {
      method: "POST",
      credentials: "include",
      body: fd,
    });
    if (!r.ok) throw new Error(await r.text());
    return (await r.json()) as Asset;
  },

  // Settings, "Recently deleted"
  castBin: () => req<DeletedCast[]>("/api/cast-bin"),
  castBinPicture: (id: number) => `${API_BASE}/api/cast-bin/${id}/picture`,
  restoreCast: (id: number) => req<void>(`/api/cast-bin/${id}/restore`, { method: "POST" }),
  deleteCastForGood: (id: number) => req<void>(`/api/cast-bin/${id}`, { method: "DELETE" }),

  // ingredients
  listIngredients: () => req<Ingredient[]>("/api/ingredients"),
  getIngredient: (id: number) => req<Ingredient>(`/api/ingredients/${id}`),
  createIngredient: (body: Partial<Ingredient>) =>
    req<Ingredient>("/api/ingredients", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateIngredient: (id: number, body: Partial<Ingredient>) =>
    req<Ingredient>(`/api/ingredients/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteIngredient: (id: number) =>
    req<void>(`/api/ingredients/${id}`, { method: "DELETE" }),
  uploadIngredientAsset: async (
    id: number,
    file: File,
    asset_type: string,
    rights: boolean
  ) => {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("asset_type", asset_type);
    fd.append("rights_confirmed", String(rights));
    const r = await fetch(`${API_BASE}/api/ingredients/${id}/assets`, {
      method: "POST",
      credentials: "include",
      body: fd,
    });
    if (!r.ok) throw new Error(await r.text());
    return (await r.json()) as Asset;
  },

  // brand kits
  listBrandKits: () => req<BrandKit[]>("/api/brand-kits"),
  createBrandKit: (body: Partial<BrandKit>) =>
    req<BrandKit>("/api/brand-kits", { method: "POST", body: JSON.stringify(body) }),
  updateBrandKit: (id: number, body: Partial<BrandKit>) =>
    req<BrandKit>(`/api/brand-kits/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteBrandKit: (id: number) =>
    req<void>(`/api/brand-kits/${id}`, { method: "DELETE" }),
  brandLogoUrl: (id: number) => `${API_BASE}/api/brand-kits/${id}/logo`,
  uploadBrandLogo: async (id: number, file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    const r = await fetch(`${API_BASE}/api/brand-kits/${id}/logo`, {
      method: "POST",
      credentials: "include",
      body: fd,
    });
    if (!r.ok) throw new Error(await r.text());
    return (await r.json()) as BrandKit;
  },

  // projects
  listProjects: () => req<Project[]>("/api/projects"),
  getProject: (id: number) => req<Project>(`/api/projects/${id}`),
  createProject: (body: any) =>
    req<Project>("/api/projects", { method: "POST", body: JSON.stringify(body) }),
  duplicateProject: (p: Project) =>
    req<Project>("/api/projects", {
      method: "POST",
      body: JSON.stringify({
        title: `${p.title || "Untitled"} (copy)`,
        original_script: p.original_script,
        mode: p.mode,
        aspect_ratio: p.aspect_ratio,
        target_duration_seconds: p.target_duration_seconds,
        cta_text: p.cta_text,
        caption_style: p.caption_style,
        include_disclosure: p.include_disclosure,
        disclosure_text: p.disclosure_text,
        creative_direction: p.creative_direction,
        primary_avatar_id: p.primary_avatar_id,
        brand_kit_id: p.brand_kit_id,
        cast: p.cast_members,
      }),
    }),
  updateProject: (id: number, body: any) =>
    req<Project>(`/api/projects/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  updateCast: (id: number, cast: CastMember[]) =>
    req<Project>(`/api/projects/${id}/cast`, {
      method: "PATCH",
      body: JSON.stringify(cast),
    }),
  updateShot: (projectId: number, shotId: number, body: any) =>
    req<Shot>(`/api/projects/${projectId}/shots/${shotId}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  reorderShots: (projectId: number, shotIds: number[]) =>
    req<Project>(`/api/projects/${projectId}/shots/reorder`, {
      method: "POST",
      body: JSON.stringify({ shot_ids: shotIds }),
    }),
  addShot: (
    projectId: number,
    body: { after_shot_id?: number | null; shot_type?: AddShotType; prompt?: string; duration_seconds?: number }
  ) =>
    req<ShotEdit>(`/api/projects/${projectId}/shots`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  shotEditImpact: (
    projectId: number,
    q: {
      op: "add" | "duplicate" | "delete";
      shot_id?: number | null;
      after_shot_id?: number | null;
      duration_seconds?: number;
      shot_type?: string;
    }
  ) => {
    const params = new URLSearchParams({ op: q.op });
    if (q.shot_id != null) params.set("shot_id", String(q.shot_id));
    if (q.after_shot_id != null) params.set("after_shot_id", String(q.after_shot_id));
    if (q.duration_seconds != null) params.set("duration_seconds", String(q.duration_seconds));
    if (q.shot_type) params.set("shot_type", q.shot_type);
    return req<ShotEditImpact>(`/api/projects/${projectId}/shots/edit-impact?${params.toString()}`);
  },
  duplicateShot: (projectId: number, shotId: number) =>
    req<ShotEdit>(`/api/projects/${projectId}/shots/${shotId}/duplicate`, { method: "POST" }),
  deleteShot: (projectId: number, shotId: number) =>
    req<ShotEdit>(`/api/projects/${projectId}/shots/${shotId}`, { method: "DELETE" }),
  /** The pictures made for this shot, newest first. */
  shotPictures: (projectId: number, shotId: number) =>
    req<StudioJob[]>(`/api/projects/${projectId}/shots/${shotId}/pictures`),
  /** Make a still picture of the shot (paid). Not used until it is chosen. */
  makeShotPicture: (projectId: number, shotId: number, body: { prompt?: string; model?: string }) =>
    req<StudioJob>(`/api/projects/${projectId}/shots/${shotId}/pictures`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** The picture the shot's next clip starts from; {} = none. */
  chooseShotPicture: (projectId: number, shotId: number, body: { studio_job_id?: number; asset_id?: number }) =>
    req<Shot>(`/api/projects/${projectId}/shots/${shotId}/picture`, { method: "PUT", body: JSON.stringify(body) }),
  shotTakes: (projectId: number, shotId: number) =>
    req<{ takes: Take[]; keep: number }>(`/api/projects/${projectId}/shots/${shotId}/takes`),
  useTake: (projectId: number, shotId: number, takeId: number) =>
    req<Shot>(`/api/projects/${projectId}/shots/${shotId}/takes/${takeId}/use`, { method: "POST" }),
  deleteTake: (projectId: number, shotId: number, takeId: number) =>
    req<void>(`/api/projects/${projectId}/shots/${shotId}/takes/${takeId}`, { method: "DELETE" }),
  /** Check a clip now (paid, about cost_per_check). Without takeId: the shot's current clip. */
  checkClip: (projectId: number, shotId: number, takeId?: number) =>
    req<ClipCheckResult>(`/api/projects/${projectId}/shots/${shotId}/check`, {
      method: "POST",
      body: JSON.stringify(takeId != null ? { take_id: takeId } : {}),
    }),
  clipCheckSettings: () => req<ClipCheckSettings>("/api/settings/clip-check"),
  setClipCheckSettings: (body: { auto_check?: boolean; model?: string; reset_model?: boolean; allow_unlisted?: boolean }) =>
    req<ClipCheckSettings>("/api/settings/clip-check", { method: "PUT", body: JSON.stringify(body) }),
  clipCheckModels: () => req<{ models: ClipCheckModel[]; active: string }>("/api/settings/clip-check/models"),
  /** Look for the stretch of the loop clip that joins best. Free; runs as a job (see loop_point_state). */
  findLoopPoint: (id: number) =>
    req<{ scene_id: number; job_id: string; status: string }>(`/api/ambient/${id}/find-loop-point`, { method: "POST" }),
  /** Loop the whole clip again (the found stretch is kept). */
  useWholeClip: (id: number) => req<AmbientScene>(`/api/ambient/${id}/find-loop-point`, { method: "DELETE" }),
  /** Measure the loop (and each variation) again. Free. */
  measureLoopHealth: (id: number) => req<LoopHealthResult>(`/api/ambient/${id}/loop-health`, { method: "POST" }),
  /** A path the API returned (e.g. a take's or a voiceover's `url`) as a full URL. */
  mediaUrl: (path: string) => `${API_BASE}${path}`,
  voiceoverPreview: (id: number) => req<VoiceoverPreview>(`/api/projects/${id}/voiceover/preview`),
  makeVoiceoverPreview: (id: number) =>
    req<VoiceoverPreview>(`/api/projects/${id}/voiceover/preview`, { method: "POST" }),
  castAssets: (projectId: number) =>
    req<Asset[]>(`/api/projects/${projectId}/cast-assets`),
  deleteProject: (id: number) =>
    req<void>(`/api/projects/${id}`, { method: "DELETE" }),

  voiceoverFit: (id: number) => req<VoiceoverFit>(`/api/projects/${id}/voiceover/fit`),
  voiceoverUrl: (id: number) => `${API_BASE}/api/projects/${id}/voiceover`,
  musicUrl: (id: number) => `${API_BASE}/api/projects/${id}/music`,
  uploadVoiceover: async (id: number, file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    const r = await fetch(`${API_BASE}/api/projects/${id}/voiceover`, {
      method: "POST",
      credentials: "include",
      body: fd,
    });
    if (!r.ok) throw new Error(await r.text());
    return (await r.json()) as Project;
  },
  deleteVoiceover: (id: number) =>
    req<Project>(`/api/projects/${id}/voiceover`, { method: "DELETE" }),
  uploadMusic: async (id: number, file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    const r = await fetch(`${API_BASE}/api/projects/${id}/music`, {
      method: "POST",
      credentials: "include",
      body: fd,
    });
    if (!r.ok) throw new Error(await r.text());
    return (await r.json()) as Project;
  },
  deleteMusic: (id: number) =>
    req<Project>(`/api/projects/${id}/music`, { method: "DELETE" }),
  generateMusic: (id: number, prompt: string, duration_seconds?: number) =>
    req<Project>(`/api/projects/${id}/music/generate`, {
      method: "POST",
      body: JSON.stringify({ prompt, duration_seconds }),
    }),
  generatePlan: (id: number, opts: { preserveEdits?: boolean } = {}) =>
    req<any>(
      `/api/projects/${id}/generate-plan${opts.preserveEdits ? "?preserve_edits=true" : ""}`,
      { method: "POST" }
    ),
  editPlan: (
    id: number,
    body: {
      cleaned_voice_script?: string;
      /** The opening line: a changed one replaces the script's first sentence. */
      hook?: string;
      end_card_text?: string;
      disclosure_text?: string;
      resync_captions?: boolean;
    }
  ) => req<Project>(`/api/projects/${id}/plan`, { method: "PATCH", body: JSON.stringify(body) }),
  preflight: (id: number) =>
    req<PreflightResult>(`/api/projects/${id}/preflight`),
  costEstimate: (id: number) =>
    req<CostEstimate>(`/api/projects/${id}/cost-estimate`),
  renderPlan: (id: number) => req<RenderPlan>(`/api/projects/${id}/render-plan`),
  regenerateShotsBulk: (id: number, shotIds: number[]) =>
    req<any>(`/api/projects/${id}/shots/regenerate-bulk`, {
      method: "POST",
      body: JSON.stringify({ shot_ids: shotIds }),
    }),
  generateVideo: (id: number, force = false) =>
    req<any>(
      `/api/projects/${id}/generate-video${force ? "?force=true" : ""}`,
      { method: "POST" }
    ),
  recompose: (id: number) =>
    req<any>(`/api/projects/${id}/recompose`, { method: "POST" }),
  retryRender: (id: number) =>
    req<{
      project_id: number;
      job_id: string;
      action: "recompose" | "resume";
      status: string;
      clips_in_flight?: number;
      voiceover?: "silent" | "upload" | "reuse" | "new";
      voiceover_cost?: number;
    }>(`/api/projects/${id}/retry`, { method: "POST" }),
  cancelRender: (id: number) =>
    req<{
      render_id: number | null;
      status: string;
      action: "noop" | "signalled" | "released";
      clips_in_flight?: number;
    }>(
      `/api/projects/${id}/cancel`,
      { method: "POST" }
    ),
  listRenders: (id: number) => req<Render[]>(`/api/projects/${id}/renders`),
  recentRenders: (limit = 12) =>
    req<
      {
        render_id: number;
        project_id: number;
        project_title: string;
        project_mode?: string;
        aspect_ratio?: string;
        share_token: string;
        created_at: string;
      }[]
    >(`/api/renders/recent?limit=${limit}`),
  getRender: (id: number) => req<Render>(`/api/renders/${id}`),
  projectStatus: (id: number) =>
    req<{
      project_id: number;
      project_status: string;
      // Held by the hook lab making other openings (no render of its own).
      hook_lab_making: boolean;
      // The version whose openings are being made (null when unknown).
      hook_lab_base_render_id?: number | null;
      latest_render: Render | null;
      shots: Shot[];
    }>(`/api/projects/${id}/status`),
  regenerateShot: (projectId: number, shotId: number, recompose = true) =>
    req<any>(
      `/api/projects/${projectId}/shots/${shotId}/regenerate?recompose=${recompose}`,
      { method: "POST" }
    ),

  // custom model training
  startTraining: (
    ownerKind: "avatar" | "ingredient",
    ownerId: number,
    body: {
      name: string;
      kind: CustomModel["kind"];
      training_asset_ids: number[];
      config?: Record<string, unknown>;
    }
  ) =>
    req<CustomModel>(`/api/cast/${ownerKind}/${ownerId}/train`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  listTrainingJobs: (q?: {
    owner_kind?: "avatar" | "ingredient";
    owner_id?: number;
    kind?: CustomModel["kind"];
  }) => {
    const params = new URLSearchParams();
    if (q?.owner_kind) params.set("owner_kind", q.owner_kind);
    if (q?.owner_id != null) params.set("owner_id", String(q.owner_id));
    if (q?.kind) params.set("kind", q.kind);
    const qs = params.toString();
    return req<CustomModel[]>(`/api/training-jobs${qs ? `?${qs}` : ""}`);
  },
  getTrainingJob: (id: number) => req<CustomModel>(`/api/training-jobs/${id}`),
  cancelTraining: (id: number) =>
    req<CustomModel>(`/api/training-jobs/${id}/cancel`, { method: "POST" }),
  deleteTraining: (id: number) =>
    req<void>(`/api/training-jobs/${id}`, { method: "DELETE" }),

  // prompting: default avoid lists, enhance, presets
  getPromptDefaults: () => req<PromptDefaults>("/api/prompts/defaults"),
  setPromptDefaults: (body: PromptDefaults) =>
    req<PromptDefaults>("/api/prompts/defaults", { method: "PUT", body: JSON.stringify(body) }),
  resetPromptDefaults: () => req<PromptDefaults>("/api/prompts/defaults", { method: "DELETE" }),
  getContentMode: () => req<ContentMode>("/api/settings/content"),
  /** null = back to ADULT_MODE. */
  setContentMode: (adult: boolean | null) =>
    req<ContentMode>("/api/settings/content", { method: "PUT", body: JSON.stringify({ adult }) }),
  setAvatarAdultOk: (avatarId: number, adultOk: boolean) =>
    req<ContentMode>(`/api/settings/content/avatars/${avatarId}`, {
      method: "PUT",
      body: JSON.stringify({ adult_ok: adultOk }),
    }),
  getSafetyMemory: () => req<SafetyMemory>("/api/settings/content/safety-memory"),
  /** Forget the AI safety check's refusals (word-filter refusals aren't remembered). */
  clearSafetyRefusals: () =>
    req<SafetyMemory & { cleared: number }>("/api/settings/content/safety-memory/clear-refusals", {
      method: "POST",
    }),
  enhancePrompt: (body: { text: string; kind: EnhanceKind; model?: string | null }) =>
    req<{ text: string; model: string }>("/api/prompts/enhance", {
      method: "POST",
      body: JSON.stringify({ text: body.text, kind: body.kind, model: body.model || null }),
    }),
  listPresets: () => req<PromptPreset[]>("/api/prompts/presets"),
  createPreset: (p: PromptPresetIn) =>
    req<PromptPreset>("/api/prompts/presets", { method: "POST", body: JSON.stringify(p) }),
  updatePreset: (id: string, p: PromptPresetIn) =>
    req<PromptPreset>(`/api/prompts/presets/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(p),
    }),
  deletePreset: (id: string) =>
    req<void>(`/api/prompts/presets/${encodeURIComponent(id)}`, { method: "DELETE" }),

  // studio
  listStudioJobs: (params: StudioJobsQuery = {}) => {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v === undefined || v === null || v === "") continue;
      q.set(k, String(v));
    }
    const qs = q.toString();
    return req<StudioJob[]>(`/api/studio/jobs${qs ? `?${qs}` : ""}`);
  },
  updateStudioJob: (id: number, body: { favorite?: boolean; label?: string; name?: string }) =>
    req<StudioJob>(`/api/studio/jobs/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  // The bulk endpoints take at most STUDIO_BULK_MAX ids, so bigger
  // selections go in several requests and the answers are merged.
  // For what is in the bin or still being made: the server puts one that has
  // finished, or was put back, since the page looked in the bin (`binned`).
  bulkDeleteStudioJobs: async (ids: number[]) => {
    const out = { deleted: [] as number[], missing: [] as number[], binned: [] as number[] };
    for (const part of chunks(ids, STUDIO_BULK_MAX)) {
      const r = await req<{ deleted: number[]; missing: number[]; binned: number[] }>("/api/studio/jobs/bulk-delete", {
        method: "POST",
        body: JSON.stringify({ ids: part, unfinished: true }),
      });
      out.binned.push(...r.binned);
      out.deleted.push(...r.deleted);
      out.missing.push(...r.missing);
    }
    return out;
  },
  /** Move results to a folder (null = out of theirs); each comes back with the folder it was in.
   *  When a later request fails, `failed` says why and `moved` still has what moved before it. */
  bulkMoveStudioJobs: (ids: number[], folder_id: number | null) =>
    inParts(ids, async (part) => {
      const r = await req<{ moved: StudioMoved[] }>("/api/studio/jobs/bulk-move", {
        method: "POST",
        body: JSON.stringify({ ids: part, folder_id }),
      });
      return r.moved;
    }),
  /** Put finished results in the bin, or (false) back. Answers the ids it changed. As bulkMoveStudioJobs.
   *  `keep`: the version they are put aside for; nothing moves when it was deleted. `chosen`: Delete was
   *  pressed on these themselves, so the starred and named ones go in too. */
  bulkBinStudioJobs: (ids: number[], binned: boolean, { keep, chosen }: { keep?: number; chosen?: boolean } = {}) =>
    inParts(ids, async (part) => {
      const r = await req<{ changed: number[] }>("/api/studio/jobs/bulk-bin", {
        method: "POST",
        body: JSON.stringify({ ids: part, binned, keep, chosen }),
      });
      return r.changed;
    }),
  /** What is in the bin now: `in_use` stay (a storyboard or a story uses them), `picked` of the others have a star or a name. */
  studioBin: () => req<{ count: number; in_use: number; picked: number; until: string }>("/api/studio/bin"),
  /** Delete for good what went in the bin up to `until` (from `studioBin`), but for what a storyboard or a story uses. */
  emptyStudioBin: async (until: string) => {
    let deleted = 0;
    for (;;) {
      const r = await req<{ deleted: number; in_use: number; more: boolean }>(
        `/api/studio/bin/empty?until=${encodeURIComponent(until)}`,
        { method: "POST" }
      );
      deleted += r.deleted;
      if (!r.more) return { deleted, in_use: r.in_use };
    }
  },
  /** Keep results with a character or scene ("none", 0 = with nobody): only a label. As bulkMoveStudioJobs. */
  bulkAssignStudioJobs: (ids: number[], to: { kind: StudioOwnerKind; id: number }) =>
    inParts(ids, async (part) => {
      const r = await req<{ assigned: StudioAssigned[] }>("/api/studio/jobs/bulk-assign", {
        method: "POST",
        body: JSON.stringify({ ids: part, for_kind: to.kind, for_id: to.id }),
      });
      return r.assigned;
    }),
  /** Results Studio once filed under someone nobody had picked. */
  studioGuessed: () => req<{ ids: number[] }>("/api/studio/guessed"),
  studioFolders: () => req<StudioFolders>("/api/studio/folders"),
  createStudioFolder: (name: string) =>
    req<StudioFolder>("/api/studio/folders", { method: "POST", body: JSON.stringify({ name }) }),
  renameStudioFolder: (id: number, name: string) =>
    req<StudioFolder>(`/api/studio/folders/${id}`, { method: "PATCH", body: JSON.stringify({ name }) }),
  deleteStudioFolder: (id: number) => req<void>(`/api/studio/folders/${id}`, { method: "DELETE" }),
  bulkFavoriteStudioJobs: async (ids: number[], favorite: boolean) => {
    const out = { updated: [] as number[], missing: [] as number[] };
    for (const part of chunks(ids, STUDIO_BULK_MAX)) {
      const r = await req<{ updated: number[]; missing: number[] }>("/api/studio/jobs/bulk-favorite", {
        method: "POST",
        body: JSON.stringify({ ids: part, favorite }),
      });
      out.updated.push(...r.updated);
      out.missing.push(...r.missing);
    }
    return out;
  },
  bulkSaveStudioJobs: async (body: {
    ids: number[];
    owner_kind: "avatar" | "ingredient";
    owner_id: number;
    asset_type: string | null;
  }) => {
    const out: StudioBulkSaveResult = { saved: [], skipped: [] };
    for (const part of chunks(body.ids, STUDIO_BULK_MAX)) {
      const r = await req<StudioBulkSaveResult>("/api/studio/jobs/bulk-save", {
        method: "POST",
        body: JSON.stringify({ ...body, ids: part }),
      });
      out.saved.push(...r.saved);
      out.skipped.push(...r.skipped);
    }
    return out;
  },
  // Makes a NEW job from a finished or failed one, with any overrides.
  retryStudioJob: (id: number, body: StudioRetryBody = {}) =>
    req<StudioJob>(`/api/studio/jobs/${id}/retry`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  characterSheetViews: () => req<CharacterSheetView[]>("/api/studio/character-sheet/views"),
  makeCharacterSheet: (body: CharacterSheetBody) =>
    req<{ batch_ids: number[]; jobs: StudioJob[] }>("/api/studio/character-sheet", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  generateImage: (body: StudioGenerateBody) =>
    req<StudioJob>("/api/studio/generate-image", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  generateClip: (body: StudioGenerateBody) =>
    req<StudioJob>("/api/studio/generate-clip", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getStudioJob: (id: number) => req<StudioJob>(`/api/studio/jobs/${id}`),
  /** These jobs only (at most 200; deleted ones are left out), whatever the filters. */
  studioJobsByIds: (ids: number[]) =>
    ids.length === 0
      ? Promise.resolve([] as StudioJob[])
      : req<StudioJob[]>(`/api/studio/jobs?ids=${ids.slice(0, 200).join(",")}`),
  /** Stop waiting for a running job (it becomes failed, "Cancelled"); a finished one comes back unchanged. */
  cancelStudioJob: (id: number) => req<StudioJob>(`/api/studio/jobs/${id}/cancel`, { method: "POST" }),
  /** File a finished Studio clip as this shot's current take (free). */
  takeFromStudio: (projectId: number, shotId: number, studioJobId: number) =>
    req<TakeFromStudio>(`/api/projects/${projectId}/shots/${shotId}/takes/from-studio`, {
      method: "POST",
      body: JSON.stringify({ studio_job_id: studioJobId }),
    }),
  // Files a COPY of a finished Studio image as a new cast asset. With no
  // options it goes to the job's own owner in the backend's default slot; a
  // bare string is still accepted as the slot for older callers.
  saveStudioJob: (
    id: number,
    opts?: string | { owner_kind?: "avatar" | "ingredient"; owner_id?: number; asset_type?: string }
  ) => {
    const body = typeof opts === "string" ? { asset_type: opts } : opts || {};
    return req<Asset>(`/api/studio/jobs/${id}/save`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  },
  /** A new Studio job: the picture with its background removed, or ×2/×4 larger. */
  runImageOp: (
    op: ImageOp,
    source: ImageOpSource,
    body: { model?: string; factor?: number } = {}
  ) => {
    const base = "jobId" in source ? `/api/studio/jobs/${source.jobId}` : `/api/studio/assets/${source.assetId}`;
    const path = op === "remove_background" ? "remove-background" : "upscale";
    const payload = op === "upscale" ? body : { model: body.model };
    return req<StudioJob>(`${base}/${path}`, { method: "POST", body: JSON.stringify(payload) });
  },
  /** A new Studio job: the picture changed as `prompt` says ("make the coat red"). */
  changePicture: (source: ImageOpSource, body: { prompt: string; model?: string }) =>
    req<StudioJob>(
      `${"jobId" in source ? `/api/studio/jobs/${source.jobId}` : `/api/studio/assets/${source.assetId}`}/change`,
      { method: "POST", body: JSON.stringify(body) }
    ),
  /** A new Studio picture: a frame of a finished Studio clip (free; usually finished at once). */
  frameToPicture: (jobId: number, at: FrameAt) =>
    req<StudioJob>(`/api/studio/jobs/${jobId}/frame-to-picture`, { method: "POST", body: JSON.stringify({ at }) }),
  /** A new Studio clip: finished Studio clips played back to back in this order
   *  (free; queued, so it is usually still being made when this answers). */
  joinClips: (jobIds: number[], transition: JoinTransition, crossfade?: number) =>
    req<StudioJob>("/api/studio/join-clips", {
      method: "POST",
      body: JSON.stringify({ job_ids: jobIds, transition, ...(crossfade !== undefined ? { crossfade } : {}) }),
    }),
  /** What "Continue this clip" would start from (nothing is made). */
  continueInfo: (jobId: number) => req<ContinueInfo>(`/api/studio/jobs/${jobId}/continue`),
  /** A new (paid) clip starting from this clip's last frame (saved as a picture too). */
  continueClip: (jobId: number, body: ContinueBody) =>
    req<StudioJob>(`/api/studio/jobs/${jobId}/continue`, { method: "POST", body: JSON.stringify(body) }),
  /** A new finished Studio clip: a video from this device (the picture safety
   *  check looks at frames across it first). */
  uploadVideo: (file: File, owner: { kind: StudioOwnerKind; id: number }, folderId?: number | null) =>
    postFile("/api/studio/upload-video", file, owner, inFolder(folderId), "Couldn't upload the video. Please try again."),
  /** A new Studio picture: a photo from this device (the picture safety check looks at it first). */
  uploadPhoto: (file: File, owner: { kind: StudioOwnerKind; id: number }, folderId?: number | null) =>
    postFile("/api/studio/upload-photo", file, owner, inFolder(folderId), "Couldn't add the photo. Please try again.", "photo"),
  /** A new Studio picture: a frame of a video from this device (the video isn't kept;
   *  the picture safety check looks at the frame first). */
  frameFromVideo: (file: File, owner: { kind: StudioOwnerKind; id: number }, at: FrameAt, folderId?: number | null) =>
    postFile(
      "/api/studio/frame-from-video",
      file,
      owner,
      // To the microsecond (rounded down by the caller): never into the next frame.
      { at: typeof at === "number" ? at.toFixed(6) : at, ...inFolder(folderId) },
      "Couldn't save the frame. Please try again.",
    ),
  /** What an operation would cost and make (nothing is queued or billed). */
  imageOpEstimate: (op: ImageOp, opts: { model?: string; factor?: number; source?: ImageOpSource } = {}) => {
    const q = new URLSearchParams({ op });
    if (opts.model) q.set("model", opts.model);
    if (op === "upscale" && opts.factor) q.set("factor", String(opts.factor));
    if (opts.source && "jobId" in opts.source) q.set("source_job_id", String(opts.source.jobId));
    if (opts.source && "assetId" in opts.source) q.set("source_asset_id", String(opts.source.assetId));
    return req<ImageOpEstimate>(`/api/studio/operations/estimate?${q}`);
  },
  imageOpModels: (op: ImageOp) => req<ImageOpModel[]>(`/api/studio/operations/models?op=${op}`),

  // cast assets (images on a character / scene)
  updateAsset: (id: number, body: { asset_type: string }) =>
    req<Asset>(`/api/assets/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteAsset: (id: number) => req<void>(`/api/assets/${id}`, { method: "DELETE" }),
  spendSummary: (month?: string) =>
    req<SpendSummary>(`/api/spend/summary${month ? `?month=${month}` : ""}`),
  spendEntries: (opts: { month?: string; project_id?: number; limit?: number } = {}) => {
    const q = new URLSearchParams();
    if (opts.month) q.set("month", opts.month);
    if (opts.project_id) q.set("project_id", String(opts.project_id));
    if (opts.limit) q.set("limit", String(opts.limit));
    return req<SpendEntry[]>(`/api/spend/entries?${q}`);
  },
  setSpendBudget: (b: SpendBudget) =>
    req<SpendBudget>("/api/spend/budget", { method: "PUT", body: JSON.stringify(b) }),
  openRouterAccount: () => req<OpenRouterAccount>("/api/spend/openrouter"),

  // Sound Studio (audio stories)
  soundConfig: () => req<SoundConfig>("/api/sound/config"),
  /** The voices of a service ("": the default) and the name of the usual one. Free. */
  soundVoices: (provider = "", model = "") =>
    req<{ voices: StoryVoice[]; usual: string; usual_ok: boolean }>(
      `/api/sound/voices?provider=${encodeURIComponent(provider)}&model=${encodeURIComponent(model)}`,
    ),
  listStories: () => req<SoundStorySummary[]>("/api/sound/stories"),
  getStory: (id: number) => req<SoundStory>(`/api/sound/stories/${id}`),
  createStory: (body: {
    title?: string;
    kind?: "story" | "asmr";
    premise?: string;
    target_minutes?: number;
    settings?: StorySettings;
    script_text?: string;
  }) => req<SoundStory>("/api/sound/stories", { method: "POST", body: JSON.stringify(body) }),
  updateStory: (
    id: number,
    body: {
      title?: string;
      premise?: string;
      target_minutes?: number;
      settings?: StorySettings;
      script_text?: string;
      script_version?: number;
      cast?: Record<string, CastVoice>;
    }
  ) => req<SoundStory>(`/api/sound/stories/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  deleteStory: (id: number) => req<void>(`/api/sound/stories/${id}`, { method: "DELETE" }),
  parseStory: (script_text: string, style = "") =>
    req<StoryParse>("/api/sound/parse", { method: "POST", body: JSON.stringify({ script_text, style }) }),
  storyEstimate: (body: {
    story_id?: number;
    premise?: string;
    target_minutes?: number;
    settings?: StorySettings;
    script_text?: string;
    enhance_scope?: StoryEnhanceScope;
    start?: number;
    end?: number;
    chapter_line?: number;
    cue_key?: string;
    preview?: StoryPreviewScope;
  }) => req<StoryEstimate>("/api/sound/estimate", { method: "POST", body: JSON.stringify(body) }),
  writeStory: (id: number, replace = false) =>
    req<{ story_id: number; job_id: string; status: string; price: CallPrice }>(`/api/sound/stories/${id}/write`, {
      method: "POST",
      body: JSON.stringify({ replace }),
    }),
  /** Resume one stopped task: the writer, or the clips run. */
  resumeStory: (id: number, task: "writer" | "clips") =>
    req<{ story_id: number; job_id: string; status: string; price: CallPrice }>(`/api/sound/stories/${id}/resume`, {
      method: "POST",
      body: JSON.stringify({ task }),
    }),
  cancelStory: (id: number) =>
    req<{ status: string; action: string }>(`/api/sound/stories/${id}/cancel`, { method: "POST" }),
  enhanceStory: (
    id: number,
    body: {
      action: StoryEnhanceAction;
      scope: StoryEnhanceScope;
      start?: number;
      end?: number;
      text?: string;
      chapter_line?: number;
      script_version?: number;
      minutes?: number;
    }
  ) => req<StoryEnhanceResult>(`/api/sound/stories/${id}/enhance`, { method: "POST", body: JSON.stringify(body) }),
  dismissStoryEnhance: (id: number) => req<SoundStory>(`/api/sound/stories/${id}/enhance`, { method: "DELETE" }),

  // Sound Studio: voices and sound effects of a story
  generateStoryClips: (id: number) =>
    req<{ story_id: number; job_id: string; status: string; price: ClipEstimate }>(
      `/api/sound/stories/${id}/generate`,
      { method: "POST" }
    ),
  storyClips: (id: number) => req<StoryClips>(`/api/sound/stories/${id}/clips`),
  regenerateClip: (id: number, cue_key: string) =>
    req<{ take: SoundClipTake; price: ClipEstimate }>(`/api/sound/stories/${id}/clips/regenerate`, {
      method: "POST",
      body: JSON.stringify({ cue_key }),
    }),
  selectClipTake: (id: number, takeId: number) =>
    req<SoundClipTake>(`/api/sound/stories/${id}/clips/${takeId}/select`, { method: "POST" }),
  /** A take's audio (its url from the API, made absolute). */
  soundUrl: (path: string, v?: string | number) =>
    `${API_BASE}${path}${v !== undefined ? `?v=${encodeURIComponent(String(v))}` : ""}`,
  previewStory: (id: number, scope: StoryPreviewScope) =>
    req<StoryPreviewResult>(`/api/sound/stories/${id}/preview`, { method: "POST", body: JSON.stringify(scope) }),
  storyPreviewUrl: (id: number, v?: string | null) =>
    `${API_BASE}/api/sound/stories/${id}/preview/audio${v ? `?v=${encodeURIComponent(v)}` : ""}`,

  // Sound Studio: the render of a story (free)
  storyRenderEstimate: (id: number, opts: { wav: boolean; per_chapter: boolean }) =>
    req<StoryRenderEstimate>(
      `/api/sound/stories/${id}/render/estimate?wav=${opts.wav ? "true" : "false"}&per_chapter=${opts.per_chapter ? "true" : "false"}`
    ),
  renderStory: (id: number, body: { wav: boolean; per_chapter: boolean }) =>
    req<{ story_id: number; job_id: string; status: string; price: { currency: string; total: number } }>(
      `/api/sound/stories/${id}/render`,
      { method: "POST", body: JSON.stringify(body) }
    ),
  storyRenders: (id: number) => req<StoryRenders>(`/api/sound/stories/${id}/renders`),
  storyVideo: (id: number) => req<StoryVideo>(`/api/sound/stories/${id}/video`),
  makeStoryVideo: (
    id: number,
    body: {
      sound_render_id: number;
      pictures: { chapter: number; kind: "studio" | "asset"; id: number }[];
      dark_after_minutes: number | null;
      night: boolean;
    }
  ) =>
    req<{ project_id: number; job_id: string; status: string }>(`/api/sound/stories/${id}/video`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** A render file's URL (from the API), made absolute. */
  renderFileUrl: (path: string) => `${API_BASE}${path}`,

  // Sound Studio: the effects tool and the library
  effectsEstimate: (body: EffectsRequest) =>
    req<CostEstimate>("/api/sound/effects/estimate", { method: "POST", body: JSON.stringify(body) }),
  makeEffects: (body: EffectsRequest) =>
    req<{ assets: SoundAsset[]; price: CostEstimate }>("/api/sound/effects", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  soundAssets: () => req<SoundAsset[]>("/api/sound/assets"),
  deleteSoundAsset: (assetId: number) => req<void>(`/api/sound/assets/${assetId}`, { method: "DELETE" }),
};
