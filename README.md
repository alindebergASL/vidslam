# AvatarVideoStudio

A hosted web app for creating short-form social videos (TikTok / Reels / Shorts) from
**reusable digital avatars** and a Flow-style **Cast** of visual ingredients.

You build a Cast (Characters + Scenes + Styles + Objects/Props), generate new images
and short clips from those references in the **Studio**, then assemble them into a
vertical 1080×1920 video with voiceover, captions, AI disclosure overlay, and an
optional CTA end card.

The full pipeline runs end-to-end **with zero API keys** via `MOCK_PROVIDERS=true` —
useful for demos, CI, and local development.

---

## Stack

- **Frontend** — Next.js 14 + TypeScript + Tailwind
- **Backend** — FastAPI + SQLAlchemy + Pydantic
- **Queue** — Redis + RQ (falls back to inline execution if Redis is unavailable)
- **DB** — Postgres 17 in production (`docker-compose.prod.yml`, migrations at boot); SQLite for local dev. See [`docs/postgres.md`](docs/postgres.md)
- **Renderer** — FFmpeg (H.264 + AAC, ASS subtitles)
- **Providers** — OpenRouter chat / image / video, ElevenLabs TTS — all behind clean
  adapter Protocols; pure mocks for fully offline operation.

---

## Quick start (Docker Compose)

```bash
cp .env.example .env          # MOCK_PROVIDERS=true is the default
make up                       # builds and starts redis + backend + both workers + frontend
make seed                     # creates demo Cast (Naina, Arjun, rooftop, 35mm) + sample project
make smoke                    # drives the full mock pipeline end-to-end and asserts a playable MP4
```

- Frontend → http://localhost:3000 (login with the password from `.env`, default `changeme`)
- Backend  → http://localhost:8000/health
- Tests    → `make test` (runs pytest inside the backend container)

### Going live with real providers

Edit `.env`:

```bash
MOCK_PROVIDERS=false
OPENROUTER_API_KEY=sk-or-...
OPENROUTER_CHAT_MODEL=openai/gpt-4o-mini
OPENROUTER_IMAGE_MODEL=...   # optional, leave blank to discover
OPENROUTER_VIDEO_MODEL=...   # optional, leave blank to discover
ELEVENLABS_API_KEY=...       # optional
ELEVENLABS_DEFAULT_VOICE_ID=...
```

Each channel (chat / image / video / tts) is mocked independently when its key is
missing — partial configs work fine. `GET /api/providers/status` reflects what's live.

Set `ADULT_FEATURES=false` for a clean deployment with no adult content: adult mode
stays off, every content filter is on and uncensored models are hidden (see `.env.example`).
On a clean deployment:

- no model of the adult text models' family can be the planner, whichever vendor publishes
  it (the family name anywhere in the id, e.g. `tngtech/deepseek-r1t2-chimera`, plus known
  derivatives under other names listed in `content_mode.FAMILY_DERIVATIVES`, e.g.
  `perplexity/r1-1776`; a derivative not on that list isn't recognised); the Cast picture check
  keeps its own model;
- the planner is asked whether text is sexually explicit before it is voiced or shown (the
  script, opening, end card, captions, Enhance rewrites) and before any prompt goes to a picture
  or video model (Studio pictures and clips, Continue this clip, Remix and Retry, character
  sheets, storyboard shots at plan, edit, render and re-roll time, ambient scenes, the hook
  lab's new shot 1, Enhance's picture, clip and scene rewrites), with its avoid list (some
  models get that inside the prompt text), and before a music or nature-sound prompt goes to
  its model (project music, ambient music and sound beds). An ambient loop checks every
  picture and clip prompt of every variation before its first paid call. A yes, or no answer,
  is a plain 422 before anything is paid for; answers that clear a text are cached;
- frames of an uploaded video are checked for nudity, and its sound is dropped;
- your own voiceover and music uploads are refused and their upload buttons hidden: there is
  no speech-to-text to check what a recording says (a music bed can carry speech as well as a
  voiceover can), so use a generated voice and generated music. A voiceover uploaded before
  the switch is refused by every render and recompose (Make video, Re-compose, Retry, re-rolls),
  and so is a render's copy of one that a recompose would fall back to. Music uploaded before
  the switch is **not** refused: an uploaded bed and a generated one are stored the same way,
  so they can't be told apart, and an old uploaded bed is still mixed in. Starting from an
  empty database (below) avoids this.

Start it from an empty database and data directory, not a copy of a deployment that allowed adult
content: what was made there (Studio results, renders, prompts) would still be shown. The app
logs a warning at startup when the database has saved Adult content settings.

---

## Architecture

```
                       ┌───────────────┐
                       │ Next.js (UI)  │
                       └──────┬────────┘
                              │  fetch (cookie auth)
                              ▼
                       ┌───────────────┐
                       │ FastAPI       │
                       │ /api/*        │
                       └──┬────────┬───┘
              enqueue     │        │ direct
                          ▼        ▼
        ┌─────────┐  ┌──────────────────┐
        │ RQ + Redis │ │ SQLite (data/)  │
        └─────┬─────┘  └─────────────────┘
              │
              ▼
   ┌───────────────────────┐
   │ Provider Registry     │
   │  chat  → mock | OR    │
   │  image → mock | OR    │
   │  video → mock | OR    │
   │  tts   → mock | EL    │
   └───────┬───────────────┘
           │ bytes
           ▼
       ┌───────┐
       │FFmpeg │
       └───────┘
```

### Ambient scenes (hour-long loops)

The **Ambient** section builds calm / landscape / spa videos — a waterfall,
fireplace, ocean, snowfall… — that run for 10 minutes to 3 hours from a
single 25/30/60-second clip that barely moves, under a spa-style music bed.
The cost is the loop, not the hour:

| Step | What happens | Who pays |
| --- | --- | --- |
| Loop clip | Video provider generates the loop — in one call if the model allows the full length, otherwise as **chained clips** (each starts on the previous clip's last frame). Models with last-frame support get an **anchor still** as clip 1's first frame and the final clip's last frame, so the loop closes natively. Or, with **Still + drift**, one image FFmpeg pushes in/out on a perfect period | provider, once per clip |
| Music bed | 45–90 s of spa / zen / piano / singing-bowl music from the music provider | provider, once |
| Seamless unit | `renderer.compose_ambient` crossfades the clip's tail into its own head (`xfade` of the clip against itself, then trim) so the unit ends on the frame it starts on | FFmpeg, seconds |
| Tiling | The unit is repeated with the concat demuxer and `-c:v copy`; only the first/last pieces are re-encoded for the fade in/out. Music gets the same `acrossfade`-against-itself treatment and loops under the video | FFmpeg, seconds |

A 1-hour 1080p30 render from a 30 s loop (28 s unit × 129) takes ~25 s of
video work on a 4-core box; with a music bed the AAC encode of the full hour
dominates (≈2–3 min total). Nothing in that time touches a provider. Scenes live in the same `VideoProject`/`Render` tables as
storyboard projects (`mode=ambient_loop`, config in `ambient_config_json`), so
render history, share links, export and S3 delivery all apply unchanged.

**Look & light:** a scene can be photoreal (the default), cinematic film,
painterly, watercolor, hand-drawn anime, claymation or dreamy, with a
strength slider from "mostly realistic" to "fully stylized", plus time of
day (dawn … night) and weather (clear, rain, snow, fog). These go into both
the anchor still and the video prompt; changing them asks for a new loop.
Photoreal prompts are written as a real photograph: the place, its light,
the camera (lens, aperture, shutter) and "natural colour, not an enhanced or
cinematic image", because words like "photorealistic, highly detailed" and
"golden hour" pulled every model toward a glossy AI look in a blind test.
Each preset keeps its scene, light and camera apart, so a chosen time of day
replaces the preset's light instead of contradicting it.
**Your own description** is rewritten as a real photograph by the planner
model (Settings → Models → Planner; one short call, about $0.001) when the
look is photoreal: hype words like "magical", "8k" or "crystal clear
turquoise" are dropped and the place is described plainly, with its light
and a camera. The typed text is kept; the scene page shows what the picture
model reads. Untick *Rewrite it as a real photograph* to send it as typed.
**Models:** step 2 has a *Picture model* (the still the video starts from)
and a *Video model*. Suggested choices come first, with notes; any other
catalog model can be picked. By default stills use GPT Image 2.6 Sunburst at
quality "max" (most realistic in a blind test, ~$0.13 each), falling back to
Nano Banana 2.1 at 2K if a call fails; video uses the deployment's video
model (Wan 3.0). Every still is requested at the model's best settings,
read from OpenRouter's per-model parameter list.
**Nature sound:** a separate looping bed (rain, fire, waves, birds…) mixed
under the music or on its own.
**Your own picture:** upload one, pick a Studio or Cast image (or use
"Ambient scene →" on a Studio image), or generate a preview on the scene
page and regenerate until it looks right, before paying for any video. A
video loop is then built from it (its first and last frame, so it closes on
your picture); a Still + drift scene uses it as the still, with no image
call. Pictures are center-cropped to the scene's aspect.
**Less repetition:** instead of one loop for the whole video, a scene can be
made of 2–5 loop clips. *Mix of takes* makes several clips of the same scene
(sharing one anchor frame) and plays them in turn, so the picture repeats
every few minutes instead of every 30 s. *Day to night* makes the same place
at several times of day (each still made from the first, so the framing
stays put) and plays each for an equal share of the video, with a slow
dissolve between them; it also works with Still + drift. Each variation is
its own loop clip, so the video cost scales with the count; the full-length
render is still local FFmpeg work.
**Overlays:** an optional title over the opening seconds (fading in and out),
a corner watermark, and a countdown or elapsed timer. Title and watermark
are drawn on pieces that are encoded anyway, so they're free; the timer
changes every second, so the finished video is re-encoded once (about 8 min
longer per hour of video on a small server; no provider cost). Overlays are
render-time settings: changing them keeps the loop.

Extras: **preset preview images** (one image call per preset, cached),
**long music beds** (3–20 min, generated in parts and crossfaded when
longer than a provider's per-call limit), **4K output** (a lanczos upscale
of the loop unit before tiling: free, and YouTube streams 4K uploads at a
higher bitrate), a **best-frame thumbnail** at 1280×720, and **batch
create** (one scene per preset, generated and rendered one at a time).

Which video models go past 10s, which can close a loop, and which to pick:
[`docs/ambient_providers.md`](docs/ambient_providers.md).

### Story videos

A finished Sound Studio story can become a video: on the story's page, choose
a picture (one for the whole story, or one per chapter) and press **Make
video**. It is free: it uses pictures you already have and the story's own
render, whose loudness is kept.

- Pictures are held still and dissolve at the chapters. An upright picture is
  shown whole over a dim blurred copy of itself. The screen can go black after
  a number of minutes, which sleep styles start with.
- A picture is encoded once and repeated by copying, so a 90-minute story with
  18 pictures took about 3 minutes and 510 MB here (1080p).
- The video is an ordinary project (`mode="story_video"`, linked to its story)
  and outlives the story. Its publish form has the chapters in YouTube's
  format, and asks whether the video is made for kids instead of assuming.
- It is refused while the story's render is missing or out of date.

### Publishing to YouTube

Settings → **YouTube** connects a channel through Google OAuth (needs
`YOUTUBE_CLIENT_ID` / `YOUTUBE_CLIENT_SECRET` from a Google Cloud OAuth
client of type *Web application*, with the YouTube Data API v3 enabled and
`{PUBLIC_BASE_URL}/api/youtube/callback` as an authorized redirect URI). The
refresh token is stored encrypted with a key derived from `SESSION_SECRET`
(rotating it forces a reconnect).

Any completed render has a **Publish to YouTube** panel with a drafted
title, description and tags (ambient drafts are written for sleep and
relaxation search terms), category, visibility, optional scheduling (uploads
as private with `publishAt`), made-for-kids, the best-frame thumbnail, and
YouTube's AI disclosure (`containsSyntheticMedia`, **on by default**).
Uploads use YouTube's resumable protocol in 8 MiB chunks; the session is
saved on the job, so **Retry** resumes from the last byte YouTube has.
Google's default quota allows 100 uploads per day. Custom thumbnails need
a verified channel; without one the upload still succeeds and the job
notes that the thumbnail wasn't set.

### Production hardening

Hosting and sizing notes: [docs/hosting.md](docs/hosting.md)

- **Every render has its own files** (`render_<id>.mp4` / `.jpg`). Before
  this, new renders overwrote one `final.mp4`, so render history and A/B
  compare showed the latest video for every version.
- **S3** (`S3_BUCKET`): renders and thumbnails are mirrored, and downloads
  and share links redirect to presigned S3 URLs.
- **Retention** (`RENDER_RETENTION_KEEP=N`): keeps the newest N completed
  renders per project; older ones are deleted locally and from S3, and
  marked `expired`. Compose scratch files are removed after every render.
- **Queue** (`QUEUE_MODE=required` in the prod overlay): jobs never run
  inside a web worker. If Redis is down the API returns 503, and `/readyz`
  reports not-ready until Redis answers and every queue has a worker. Jobs get
  `QUEUE_JOB_TIMEOUT_SECONDS` (default 4 h). Two workers run: `worker`
  (`default`, `director`, `inspect`) and `render-worker` (`render`), which puts
  whole videos together one at a time, so a long render never holds up other
  jobs.
- **Disk space**: an Ambient render starts only with room for 3x the finished
  video plus 1 GB; otherwise it's refused with how much is needed and free.
- **Video jobs** are event-driven. Every shot of a render is submitted in
  parallel and the worker returns; nothing sleeps in a poll loop. Each job
  is a `video_jobs` row with its own callback URL
  (`/api/webhooks/openrouter/videos/<token>`). The webhook (or a sweeper
  poll, when no webhook arrives) downloads the clip, and the render is
  composed exactly once, after its last shot lands. Webhooks need an HTTPS
  `PUBLIC_BASE_URL` (`VIDEO_WEBHOOKS=auto|on|off`). Set
  `OPENROUTER_WEBHOOK_SECRET` to verify signatures. Without webhooks, the
  sweeper polls every `VIDEO_POLL_SECONDS`. Jobs fail after
  `VIDEO_JOB_TIMEOUT_MINUTES`.
- **Waiting for credit.** OpenRouter refuses a clip while running clips hold
  the account's credit. The clip then waits as its `video_jobs` row, request
  included, with no worker held: it's sent when one of ours finishes, or
  tried about every 5 minutes (every minute when none of ours is running),
  for up to 45. The same refusal costs nothing and keeps its place. Several
  wait in line; each one taken lets the next try at once, and new clips join
  the end. A restart loses nothing, a clip OpenRouter may have
  taken is never sent again, and one nobody wants any more (cancelled, its
  render failed, its shot edited) is never sent.
- **Spend tracking.** Every paid provider call writes a row to the
  `spend_entries` ledger, attributed to its project and render. Costs come
  from the provider where it reports them: OpenRouter `usage.cost` on chat,
  image and streamed audio, and on video jobs via the webhook or poll.
  OpenRouter `/audio/speech` costs are looked up from `/generation`
  about a minute later. ElevenLabs and Gemini have no per-call price, so
  those rows are rate-card estimates (`COST_*`) and are flagged as such.
  `Render.actual_cost` is the sum of that render's rows. **Settings → Spend**
  shows the month by type, model and project, the recent charges, and
  OpenRouter's own usage figure for the key, to cross-check.
  It also holds the monthly budget: alerts fire at 80% and 100% (configurable)
  through `ALERT_WEBHOOK_URL`. With the hard stop on, paid generation
  endpoints return 402 at 100%; FFmpeg-only work (recompose, ambient
  render) is never blocked. API: `GET /api/spend/summary|entries|openrouter`,
  `GET|PUT /api/spend/budget`.
- **Backups** (`scripts/backup.sh`, nightly via cron): a verified
  `pg_dump` plus a mirror of `./data`, written to an Amazon S3 Files mount (or
  `s3://`). `scripts/restore.sh` restores either or both, taking a safety dump
  first. Setup, schedule and restore steps: [docs/backups.md](docs/backups.md).
- **Alerts** (`ALERT_WEBHOOK_URL`, Slack/Discord-compatible): render, loop
  and upload failures, a burst of provider errors (default 5 in 10 min),
  and an active model disappearing from the polled catalog. Duplicates are
  suppressed for `ALERT_DEDUPE_MINUTES`.

### Quality control

Before kicking off a real-provider video job (which spends money), the editor
runs a **preflight check** that confirms:

| Check | What it validates |
| --- | --- |
| `avatar_hero` | Every character in the cast has at least one `hero` asset |
| `script_length` | Word count is within ~1.2× of what fits the target duration at 150 wpm |
| `cta_or_disabled` | CTA text is set, or the user has explicitly left it blank |
| `providers_configured` | OpenRouter key is present, or `MOCK_PROVIDERS=true` |
| `output_writable` | `data/renders/{project_id}/` is writable with >100 MB free |

Failures block `POST /api/projects/{id}/generate-video` with a `422` whose body
includes the full check list. The UI shows a modal with traffic-light status per
check; the user can fix the issue or pick **Generate anyway** (sends `?force=true`).

### One-shot regeneration

`POST /api/projects/{id}/shots/{shot_id}/regenerate?recompose=true` (the default)
regenerates only that one clip and then re-runs the FFmpeg composition step
using the existing audio + other shots' clips. A new `Render` row is created so
version history is preserved, but no extra TTS / video provider calls are made
for the unchanged shots.

If you want to swap multiple shots before re-stitching, call regenerate with
`recompose=false` once per shot then `POST /api/projects/{id}/recompose` to
produce the final video in a single FFmpeg pass.

### Audio (voiceover + optional music bed)

Every project has three audio surfaces:

| Surface | Source | How |
| --- | --- | --- |
| **Voiceover** | `voiceover_source = "tts"` (default) | TTS provider (ElevenLabs if configured, mock silent otherwise) speaks `StoryboardPlan.cleaned_voice_script` |
| **Voiceover** | `voiceover_source = "upload"` | `POST /api/projects/{id}/voiceover` (mp3/m4a/wav/aac, ≤50 MB) — pipeline reads the file instead of calling TTS |
| **Voiceover** | `voiceover_source = "silent"` | renderer skips the voice track entirely |
| **Background music** | `POST /api/projects/{id}/music` (upload) **or** `POST /api/projects/{id}/music/generate` (prompt → MusicProvider) | optional; mp3/m4a/wav/aac, ≤50 MB. Loops to cover the full video, mixed under the voiceover at `music_volume` (0.0–1.0, default 0.25) via FFmpeg `amix` |

The renderer auto-routes:
- voice only → AAC voice with apad to video length
- voice + music → FFmpeg `[1:a]apad[v];[2:a]volume=X[m];[v][m]amix=...`
- music only → music at `music_volume` (handy when uploading a finished narration as the "music" track)
- neither → silent video

The editor's Audio panel exposes all three: voiceover source chips, audio
preview, music attach/replace/remove **or generate-from-prompt**, and a
music volume slider.

The MusicProvider is a clean Protocol like the other channels:

```python
class MusicProvider(Protocol):
    def generate(self, *, prompt: str, duration_seconds: float, settings: dict | None = None) -> bytes: ...
    def output_extension(self) -> str: ...
    def list_models(self) -> list[ModelInfo]: ...
```

Implementations: `MockMusicProvider` (deterministic FFmpeg lavfi triad pad,
used in `MOCK_PROVIDERS` mode and tests) and `ElevenLabsMusicProvider`
(real `POST /v1/music` adapter). Swap in Suno, Stable Audio, etc. by
adding another implementation to the registry without touching the UI.

### Not just one vertical

The engine is domain-agnostic — the dating-app seed data (`Naina` / `Kissmet`)
is only demo content. The Cast model (avatars + scene/style/object/prop
ingredients), the three modes, the renderer, and the provider adapters know
nothing about any particular use case. Two per-project fields let you target
any vertical without code changes:

- **`creative_direction`** — a free-text brief injected into the storyboard
  planner ("Calm B2B SaaS product demo, clean and trustworthy"; "High-energy
  fitness hook, fast cuts"; "Patient step-by-step tutorial"). The planner
  adapts shot list, pacing, and language to it.
- **`disclosure_text`** — overrides the burned-in overlay label (default
  "AI-generated virtual creator"; set "AI-generated product demo",
  "Virtual presenter", etc., or disable it entirely).

Both are editable in the New Project form and the project editor (re-plan to
apply a changed brief).

### Brand kits

A `BrandKit` saves a logo + colors (primary / end-card background / end-card
text) + default CTA and disclosure once, and a project can reference one via
`brand_kit_id`. At render time:

- the **end card** uses the kit's background/text colors and overlays the
  uploaded logo above the CTA;
- the **captions** are recolored to the kit's `primary_color` (converted to an
  ASS `&HAABBGGRR` value), so the whole video carries the palette — not just
  the end card;
- the **disclosure** falls back to the kit's value (precedence: project
  override → brand kit → planner → default).

CRUD + logo upload live at `/api/brand-kits`; the **Brand** page provides a
live end-card preview with color pickers. Deleting a kit detaches it from any
projects rather than breaking them.

### Cost estimation

`GET /api/projects/{id}/cost-estimate` returns a transparent rate-card
projection of real-provider spend (storyboard chat call + per-second video +
per-1k-char TTS + optional music), configurable via `COST_*` env vars. The
preflight modal shows this before you commit to a run. Each `Render` records
`estimated_cost` at creation and `actual_cost` at completion — `actual_cost`
is `0` in mock mode (nothing billed).

### Bulk shot re-roll

`POST /api/projects/{id}/shots/regenerate-bulk {shot_ids}` regenerates several
shots' clips in one pass, then runs a single FFmpeg recompose — so re-rolling
three bad shots costs three clip generations and one stitch, not three full
renders. The editor exposes this via a checkbox on each shot and a "Re-roll
selected" toolbar action.

### Provider key health probe

`POST /api/providers/health-check` validates credentials without generating
anything: OpenRouter (chat/image/video share one key) is checked via
`GET /models`, ElevenLabs (tts/music) via `GET /voices`. Each group reports
`ok` + latency, or `mock` when no key is needed. The dashboard's
**Test provider keys** button surfaces this so a bad key is caught before a
generation run rather than mid-pipeline.

### Cast model

| Entity      | What it is                                                |
| ----------- | --------------------------------------------------------- |
| `Avatar`    | Reusable character (name, persona, visual identity)       |
| `Ingredient`| Reusable non-character reference (`scene`, `style`, `object`, `prop`) |
| `Asset`     | An image file owned by either an avatar or an ingredient. Has a random `public_token` for provider-fetchable URLs. `source = upload | generated` |
| `ProjectCastMember` | Joins a Project to N avatars + N ingredients with role labels |

Generated outputs from the Studio (`AssetGenerationJob.result_path`) can be promoted
into the owner's asset library, which is the Flow-style "save to characters/scenes" loop.

### Pipeline statuses

```
draft → planning → planned → generating_audio → generating_shots
                              → rendering → completed | failed | cancelled
completed → regenerating (shots re-rolling) → generating (recompose) → completed
```

Each `VideoShot` has its own status (`submitted → running → completed | failed`,
driven by its video job). Failed shots can be regenerated without redoing the
whole pipeline.

---

## API surface

| Group     | Endpoints (selected) |
| --------- | -------------------- |
| Auth      | `POST /api/auth/login` · `POST /api/auth/logout` · `GET /api/auth/status` |
| Avatars   | `GET/POST/PATCH/DELETE /api/avatars[/{id}]` · `POST /api/avatars/{id}/assets` |
| Ingredients | mirror of avatars (`/api/ingredients`) |
| Assets    | `GET /api/public-assets/{token}` · `DELETE /api/assets/{id}` |
| Projects  | `GET/POST/PATCH/DELETE /api/projects[/{id}]` · `PATCH /api/projects/{id}/cast` · `PATCH /api/projects/{id}/shots/{shot_id}` · `POST /api/projects/{id}/shots/reorder` · `PATCH /api/projects/{id}/plan` (edit spoken script / end card / resync captions) |
| Generation | `POST /api/projects/{id}/generate-plan` · `GET /api/projects/{id}/preflight` · `GET /api/projects/{id}/cost-estimate` · `POST /api/projects/{id}/generate-video[?force=true]` · `POST /api/projects/{id}/recompose` · `POST /api/projects/{id}/retry` (smart retry after a failed render — recomposes when all clips+audio survived, otherwise resumes) · `GET /api/projects/{id}/status` · `GET /api/projects/{id}/renders` · `GET /api/projects/{id}/renders/export` (zip of all completed renders) · `GET /api/renders/recent` (latest completed across all projects) · `POST /api/projects/{id}/shots/{shot_id}/regenerate[?recompose=true]` · `POST /api/projects/{id}/shots/regenerate-bulk` · `GET /api/renders/{id}/download` |
| Public share | `GET /api/public-renders/{token}` · `GET /api/public-renders/{token}/thumbnail` · `GET /api/public-renders/{token}/meta` — **unauthenticated**, token-gated; backs the branded `/share/{token}` landing page so a finished video can be shared without exposing the app login |
| Studio    | `POST /api/studio/generate-image` · `POST /api/studio/generate-clip` · `GET /api/studio/jobs[/{id}]` · `POST /api/studio/jobs/{id}/save` |
| Ambient   | `GET /api/ambient/presets` · `POST /api/ambient/estimate` · `GET/POST /api/ambient` · `GET/PATCH /api/ambient/{id}` · `POST /api/ambient/{id}/generate-loop[?regenerate_music=false]` · `POST /api/ambient/{id}/render` · `POST/GET /api/ambient/{id}/sound` (regenerate / preview the nature sound) · `POST/GET/DELETE /api/ambient/{id}/picture`, `POST …/picture/generate`, `POST …/picture/from {asset_id|studio_job_id}` (the scene picture) — scenes are `VideoProject`s with `mode=ambient_loop`, so delete / cancel / renders / share / music preview reuse the project endpoints |
| Publishing | `GET /api/youtube/status` · `GET /api/youtube/connect` · `GET /api/youtube/callback` · `POST /api/youtube/disconnect` · `POST /api/renders/{id}/publish/youtube` · `GET /api/renders/{id}/publish-jobs` · `GET /api/publish-jobs` · `POST /api/publish-jobs/{id}/retry` · `GET /api/projects/{id}/publish-meta` (drafted title/description/tags) |
| Ambient extras | `POST /api/ambient/batch` · `POST /api/ambient/{id}/music` · `GET /api/ambient/presets/{id}/preview` · `POST /api/ambient/presets/previews` |
| Models | `GET /api/models/catalog[?kind=…&refresh=true]` · `POST /api/models/refresh` · `GET /api/models/active` · `PUT /api/models/active {kind, model, options?, allow_unlisted?}` — live catalog polled from OpenRouter (`/models`, `/images/models`, `/videos/models`) and Gemini, plus runtime switching of the active chat / image / video / voice / music / lip-sync model (stored in the DB, `.env` values are the defaults) |
| Providers | `GET /api/providers/status` · `POST /api/providers/health-check` · `GET /api/providers/openrouter/video-models` · `GET /api/providers/openrouter/image-models` · `GET /api/providers/elevenlabs/voices` |
| System | `GET /api/system/info` — non-secret deployment overview (version, mock flag, ffmpeg availability, configured model ids, key-presence booleans, entity counts); backs the **Settings & Status** page |

### Rate limiting

Generation routes call paid providers, so they share a per-client token bucket
(default: burst of 10, refilling 10/minute — tune with
`RATE_LIMIT_GENERATION_BURST` / `RATE_LIMIT_GENERATION_PER_MINUTE`, or disable
with `RATE_LIMIT_ENABLED=false`). Throttled routes: `generate-plan`,
`generate-video`, `recompose`, `retry`, `shots/regenerate`,
`shots/regenerate-bulk`, `studio/generate-image`, `studio/generate-clip`, and
`music/generate`. They all draw from **one** bucket, so alternating endpoints
doesn't dodge the limit. `cancel` is deliberately exempt — it's the escape
hatch for a runaway render. Over-limit calls get `429` with a `Retry-After`
header and a human-readable `detail` (which the frontend's toast surfaces).

Clients are keyed by a hash of the session cookie (IP fallback). The limiter is
in-process behind a tiny `check()` surface (`app/services/ratelimit.py`); swap
in a Redis-backed implementation for multi-process deploys without touching
the route dependencies.

### Request tracing & structured errors

Every request gets an `X-Request-ID` (echoed on the response). An inbound id of
8–64 ASCII chars is honoured so a load balancer / SDK can correlate calls
across services; otherwise a fresh `uuid.hex` is minted. Every non-probe
request emits a single structured access-log line —
`method=... path=... status=... duration_ms=... request_id=...` — under the
`avs.access` logger; the `/health`, `/healthz`, `/readyz` probes are skipped so
the log stays signal-dense.

Uncaught exceptions become a structured `500 {detail, request_id, error_type}`
JSON response (instead of FastAPI's opaque `Internal Server Error`) plus a
single `log.exception` line that ties the traceback to the same id. The
frontend's `api.ts` reads `X-Request-ID` on failed responses and surfaces it in
toast errors as `(req 1a2b3c4d…)`, so a user pasting their toast text into a
support ticket gives the operator a direct log handle.

### Health probes

| Route | What it proves | Use it for |
| --- | --- | --- |
| `GET /health` | Process up (back-compat alias) | scripts/legacy clients |
| `GET /healthz` | Process up (liveness) | k8s `livenessProbe`, load-balancer health |
| `GET /readyz` | DB reachable + ffmpeg present + data dir writable (readiness) | k8s `readinessProbe` — returns `503` with a per-check breakdown if any of them is broken so traffic is routed away from a degraded pod |

`docker-compose.yml` wires the backend's compose healthcheck to `/healthz`, so
`docker compose ps` reports the container as `unhealthy` when the process wedges.

All routes except `GET /api/public-assets/{token}`, `/health`, `/healthz`, and `/readyz` are gated by the MVP
password cookie.

---

## Running locally without Docker

```bash
# Backend
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
DATABASE_URL=sqlite:///./data/app.db DATA_DIR=./data MOCK_PROVIDERS=true \
  uvicorn app.main:app --reload

# In another terminal
cd frontend
npm install && npm run dev
```

When Redis isn't reachable, jobs run inline in the request thread — fine for demos.

### Tests

```bash
cd backend
PYTHONPATH=. python -m pytest -q
```

The suite is fully hermetic: no network calls, no real provider keys required.
HTTP adapters are exercised via `respx`.

For a single end-to-end sanity check (auth → avatar+asset → project →
preflight → plan → cost → render → valid MP4 → public share link), run the
smoke script — it exits non-zero on any failure, so it's CI/deploy-gate ready:

```bash
cd backend && PYTHONPATH=. python -m scripts.smoke   # or: make smoke
```

### Verifying a live deployment

`scripts.smoke` runs the app in-process. To confirm an actually-running
instance (local Compose, or a deployed EC2/Nginx host) works end-to-end over
real HTTP — real auth cookie, async render polling, MP4 download with an
`ftyp` sanity check, and the unauthenticated share link — run the deploy
verifier. It creates a throwaway project, drives it to a finished video, then
deletes it (use `--keep` to leave it):

```bash
make verify BASE_URL=https://avs.example.com MVP_PASSWORD=...
# or directly:
cd backend && python -m scripts.verify_deploy --base-url http://localhost:8000 --password changeme
```

It exits non-zero on any failure, so it can gate a deploy pipeline. It also
fails fast if `ffmpeg` is missing on the host (a common deploy mistake) by
checking `/api/system/info` before attempting a render.

To answer the bigger question — *does this whole docker-compose stack actually
deploy?* — `make verify-up` boots the stack ephemerally, waits for the host
port to become reachable, runs the verifier *inside* the backend container, and
tears everything down (with volumes) on the way out. It captures
`docker compose logs` on failure and uses a randomized COMPOSE_PROJECT_NAME so
it doesn't disturb a running `make up`. Refuses to run if a `.env` already
exists at the repo root, so it can't clobber your local config.

```bash
make verify-up                           # full ephemeral boot + verify + teardown
TIMEOUT=600 make verify-up               # extend the /health wait
```

### CI

`.github/workflows/ci.yml` runs on every pull request commit and every push to
main. The **backend** tests are split over six runners, and again over six
against Postgres (**backend-postgres**); `TEST_SHARD=2/6 pytest` runs one part
locally. **backend-checks** has the ruff lint, the clean-deployment tests and
`python -m scripts.smoke`; **frontend** type-checks, tests and builds; and
**ui-smoke** walks the built app in a browser. All of it runs fully mocked, so
no provider secrets are needed in CI.

---

## Deploying to EC2

Full single-host recipe — works on Ubuntu 22.04 / 24.04, t3.large or bigger
(FFmpeg + Next.js build want ≥4 GB RAM, 20 GB disk for `data/` to start).

### 1. Pick an instance + DNS

```bash
# Security group: 80/443 from 0.0.0.0/0, 22 from your IP only.
# Allocate an Elastic IP and point an A record at it.
DOMAIN=avs.example.com
```

### 2. Install Docker + Nginx + certbot on the host

```bash
sudo apt update
sudo apt install -y docker.io docker-compose-plugin nginx certbot python3-certbot-nginx git
sudo usermod -aG docker $USER  # log out + back in so docker works without sudo
```

### 3. Clone + configure secrets

```bash
git clone https://github.com/alindebergasl/vidslam.git
cd vidslam
cp .env.example .env

# Generate a real session secret (≥32 random bytes — the boot guard refuses
# the dev default in production-flavored config).
SESSION_SECRET=$(openssl rand -hex 32)
MVP_PASSWORD=$(openssl rand -hex 16)

cat > .env <<EOF
MOCK_PROVIDERS=false
MVP_PASSWORD=${MVP_PASSWORD}
SESSION_SECRET=${SESSION_SECRET}
PUBLIC_BASE_URL=https://${DOMAIN}
FRONTEND_ORIGIN=https://${DOMAIN}
NEXT_PUBLIC_API_BASE=https://${DOMAIN}

# Provider keys — leave blank to keep that surface mocked even with
# MOCK_PROVIDERS=false. Real chat/image/video planning needs OPENROUTER;
# real voiceover needs ELEVENLABS.
OPENROUTER_API_KEY=
ELEVENLABS_API_KEY=
ELEVENLABS_DEFAULT_VOICE_ID=

DATA_DIR=/data
DATABASE_URL=sqlite:////data/app.db
EOF
chmod 600 .env  # secrets — owner-read only

# Note: $MVP_PASSWORD is what creators type to sign in — save it somewhere
# safe; this is the only time it's printed.
echo "Sign-in password: ${MVP_PASSWORD}"
```

#### Two-step sign-in

After the first sign-in, turn on two-step sign-in in **Settings → Security**:
scan the QR code with an authenticator app, confirm one code, and save the
backup codes. Sign-ins then need the password plus a 6-digit code (or a
backup code, each usable once). Sessions last 12 hours and are tracked on
the server, so signing out (or "Sign out everywhere") ends them for real.
Sign-in attempts are limited per IP (10, then one every 3 minutes).

The authenticator secret is encrypted with `SESSION_SECRET`: rotating that
secret, or losing both the phone and the backup codes, locks the code step.
Reset it from the server shell, then sign in with the password and set it up
again:

```bash
docker compose exec backend python -m app.services.mfa reset
```

### 4. Boot the prod stack

The prod compose overlay swaps the frontend from `next dev` (HMR, source
mounted) to a built `next start`, drops `--reload` on the backend, and
binds the 8000/3000 ports to 127.0.0.1 so only host Nginx can reach them.

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build

# Apply schema migrations. Safe on a fresh install (just creates everything)
# and idempotent on an existing one (no-op when up to date).
make db-upgrade

# One-shot demo cast + sample project — skip if you want a blank slate.
docker compose exec backend python -m app.seed
```

### 5. Put Nginx + TLS in front

```bash
sudo cp nginx/avatarvideostudio.conf /etc/nginx/sites-available/${DOMAIN}
sudo ln -s /etc/nginx/sites-available/${DOMAIN} /etc/nginx/sites-enabled/
# Edit server_name in the conf to match your $DOMAIN.
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d ${DOMAIN} --non-interactive --agree-tos -m you@example.com
```

### 6. Verify

```bash
curl -sf https://${DOMAIN}/healthz       # {"status":"ok"}
curl -sf https://${DOMAIN}/readyz        # 200 + per-check breakdown
# Browser: https://${DOMAIN}/ → sign in with the password from step 3.
```

### 7. Backups

The `./data` host volume holds all uploads, generated assets, the SQLite DB,
and final MP4s. Nothing else is durable.

```bash
# Snapshot before maintenance:
sudo tar czf "/tmp/avs-backup-$(date +%F).tar.gz" -C /var/lib/docker/volumes data
# Or simpler if you bind-mounted to ./data:
sudo tar czf "/tmp/avs-backup-$(date +%F).tar.gz" ./data

# Cron a daily snapshot to S3:
0 4 * * * tar czf - ./data | aws s3 cp - s3://my-avs-backups/$(date +\%F).tar.gz
```

### Rotating SESSION_SECRET

Rotating the secret invalidates every signed cookie → every signed-in user
gets bounced to the login form on their next request. No DB cleanup needed.

```bash
SESSION_SECRET=$(openssl rand -hex 32)
sed -i "s/^SESSION_SECRET=.*/SESSION_SECRET=${SESSION_SECRET}/" .env
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

### Optional: S3-backed asset delivery

When `S3_BUCKET` is set, uploaded assets are mirrored to S3 and the
public-asset URL (which providers fetch from for reference images) 302s
to a presigned S3 URL instead of streaming through the app. This
off-loads provider-fetch bandwidth and lets a CDN front it. The local
filesystem stays the source of truth for app-side reads.

```bash
# In .env on the EC2 host:
S3_BUCKET=my-avs-assets
S3_REGION=us-east-1
S3_PREFIX=assets
S3_PRESIGN_TTL_SECONDS=3600

# Install boto3 (optional extra):
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  build --build-arg PIP_EXTRA=".[s3]" backend worker render-worker
```

Boto3 picks credentials from the standard chain (env, ~/.aws,
instance profile, ECS task role). The instance profile needs
`s3:PutObject` + `s3:GetObject` on the bucket. Verify via the
[real-provider runbook](scripts/test_real_providers.md#6-s3-backed-asset-delivery-optional).
If boto3 isn't installed or `S3_BUCKET` is empty, the app silently falls
back to local-fs delivery — no migration needed.

### Verifying real providers + S3

`scripts/test_real_providers.md` is a step-by-step manual runbook for
flipping `MOCK_PROVIDERS=false` and confirming the real OpenRouter /
ElevenLabs / S3 paths end-to-end. The CI suite doesn't exercise these
(they cost money and need keys) — the runbook is the gate before a
production deploy.

### Production considerations still on the roadmap

- Real auth (OAuth / magic links) replacing the shared MVP password.
- Sentry or similar to alert on `ProviderLog.status == 'error'`.
- Move rate-limit token buckets from in-process to Redis so multi-worker /
  multi-host deployments share one budget per client.

---

## Safety

- A pre-generation script filter rejects obvious disallowed content.
- The storyboard system prompt enforces "AI-generated virtual creator" framing and
  refuses to claim avatars are real people.
- Every uploaded asset requires a "I own or have rights to use these assets" checkbox.
- API keys never leave the backend; the frontend bundle is grep-clean.
- The default render burns a small bottom-left "AI-generated virtual creator"
  disclosure overlay; users can disable per-project.

---

## Repo layout

See the rest of the directory tree for details; the high-level shape is in the plan
file under `/root/.claude/plans/`.

---

## License

MIT-style; do not ship videos that misrepresent a real person.
