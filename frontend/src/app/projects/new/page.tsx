"use client";
import { useEffect, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import clsx from "clsx";
import { AuthGate } from "@/components/AuthGate";
import { PageHeader } from "@/components/PageHeader";
import { EnhanceButton } from "@/components/EnhanceButton";
import { api, Avatar, BrandKit, CastMember, Ingredient, errorText } from "@/lib/api";
import { AutoTextarea } from "@/components/AutoTextarea";

const MODES = [
  { id: "reel_montage", label: "Reel montage", desc: "2 to 5 short clips cut together (most reliable)" },
  { id: "talking_head_beta", label: "Talking head", desc: "Your character talks to the camera (still being tested: the lips may not match perfectly)" },
  { id: "static_motion", label: "Static motion", desc: "One main picture that moves gently" },
];

const CAPTION_STYLES = [
  { id: "clean_white", label: "Clean white" },
  { id: "influencer_bold", label: "Influencer bold" },
  { id: "minimal_lower_third", label: "Minimal, near the bottom" },
];

// One-click briefs that prefill creative direction (and sensible mode/caption/disclosure)
// for common verticals — the engine is not dating-app specific.
const USE_CASE_PRESETS: {
  label: string;
  direction: string;
  mode?: string;
  caption?: string;
  disclosure?: string;
}[] = [
  {
    label: "Social creator",
    direction:
      "Punchy short-form social hook with a strong first line, fast energy, casual tone.",
    mode: "reel_montage",
    caption: "influencer_bold",
  },
  {
    label: "Product demo",
    direction:
      "Calm, trustworthy product demo. Show the value clearly, clean visuals, confident neutral tone.",
    mode: "reel_montage",
    caption: "clean_white",
    disclosure: "AI-generated demo",
  },
  {
    label: "Tutorial / explainer",
    direction:
      "Patient step-by-step tutorial. Clear sequencing, instructional cadence, no hype.",
    mode: "talking_head_beta",
    caption: "minimal_lower_third",
    disclosure: "AI-generated explainer",
  },
  {
    label: "Fitness",
    direction:
      "High-energy fitness motivation, fast cuts, bold and encouraging tone.",
    mode: "reel_montage",
    caption: "influencer_bold",
  },
  {
    label: "Music promo",
    direction:
      "Moody music-promo aesthetic, rhythmic cuts that hit the beat, atmospheric and stylish.",
    mode: "reel_montage",
    caption: "minimal_lower_third",
  },
  {
    label: "Brand mascot",
    direction:
      "Friendly brand-mascot spot. Warm, playful, on-brand and memorable.",
    mode: "static_motion",
    caption: "clean_white",
    disclosure: "AI-generated mascot",
  },
];

export default function NewProjectPage() {
  return (
    <AuthGate>
      <Inner />
    </AuthGate>
  );
}

function Inner() {
  const router = useRouter();
  const search = useSearchParams();
  const seedOwnerKind = search?.get("owner_kind") as "avatar" | "ingredient" | null;
  const seedOwnerId = search?.get("owner_id") ? Number(search.get("owner_id")) : null;

  const [avatars, setAvatars] = useState<Avatar[]>([]);
  const [ingredients, setIngredients] = useState<Ingredient[]>([]);
  const [title, setTitle] = useState("");
  const [script, setScript] = useState("");
  const [mode, setMode] = useState("reel_montage");
  const [duration, setDuration] = useState(25);
  const [aspectRatio, setAspectRatio] = useState("9:16");
  const [cta, setCta] = useState("");
  const [captionStyle, setCaptionStyle] = useState("clean_white");
  const [disclosure, setDisclosure] = useState(true);
  const [disclosureText, setDisclosureText] = useState("");
  const [creativeDirection, setCreativeDirection] = useState("");
  const [cast, setCast] = useState<CastMember[]>([]);
  const [primary, setPrimary] = useState<number | null>(null);
  const [brandKits, setBrandKits] = useState<BrandKit[]>([]);
  const [brandKitId, setBrandKitId] = useState<number | null>(null);
  // The closing line that came from a kit, to tell it from one you typed.
  const [kitCta, setKitCta] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.listAvatars().then((avs) => {
      setAvatars(avs);
      // Seed from query params if present, else pick the first avatar.
      if (seedOwnerKind === "avatar" && seedOwnerId) {
        const av = avs.find((a) => a.id === seedOwnerId);
        if (av) {
          setPrimary(av.id);
          setCast((cur) => {
            if (cur.some((c) => c.member_kind === "avatar" && c.avatar_id === av.id))
              return cur;
            return [...cur, { member_kind: "avatar", avatar_id: av.id, role: "host" }];
          });
          return;
        }
      }
      if (avs[0] && !seedOwnerKind) {
        setPrimary(avs[0].id);
        setCast([{ member_kind: "avatar", avatar_id: avs[0].id, role: "host" }]);
      }
    });
    api.listBrandKits().then(setBrandKits);
    api.listIngredients().then((ings) => {
      setIngredients(ings);
      if (seedOwnerKind === "ingredient" && seedOwnerId) {
        const ing = ings.find((i) => i.id === seedOwnerId);
        if (ing) {
          setCast((cur) => {
            if (
              cur.some((c) => c.member_kind === "ingredient" && c.ingredient_id === ing.id)
            )
              return cur;
            return [
              ...cur,
              {
                member_kind: "ingredient",
                ingredient_id: ing.id,
                role: ing.kind === "scene" ? "location" : ing.kind,
              },
            ];
          });
        }
      }
    });
  }, [seedOwnerKind, seedOwnerId]);

  const toggleAvatar = (av: Avatar, role = "host") => {
    setCast((cur) => {
      const exists = cur.find((c) => c.member_kind === "avatar" && c.avatar_id === av.id);
      if (exists) return cur.filter((c) => !(c.member_kind === "avatar" && c.avatar_id === av.id));
      return [...cur, { member_kind: "avatar", avatar_id: av.id, role }];
    });
  };

  const toggleIngredient = (ing: Ingredient) => {
    setCast((cur) => {
      const exists = cur.find(
        (c) => c.member_kind === "ingredient" && c.ingredient_id === ing.id
      );
      if (exists)
        return cur.filter(
          (c) => !(c.member_kind === "ingredient" && c.ingredient_id === ing.id)
        );
      return [
        ...cur,
        {
          member_kind: "ingredient",
          ingredient_id: ing.id,
          role: ing.kind === "scene" ? "location" : ing.kind,
        },
      ];
    });
  };

  // A kit brings its closing line, but never over one you typed.
  const pickBrandKit = (id: number | null) => {
    setBrandKitId(id);
    if (cta.trim() && cta !== kitCta) return;
    const line = brandKits.find((b) => b.id === id)?.default_cta_text ?? "";
    setCta(line);
    setKitCta(line);
  };

  const submit = async () => {
    if (!script.trim()) {
      setError("Write a short script first.");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const project = await api.createProject({
        title: title || "Untitled",
        original_script: script,
        mode,
        target_duration_seconds: duration,
        aspect_ratio: aspectRatio,
        cta_text: cta,
        caption_style: captionStyle,
        include_disclosure: disclosure,
        disclosure_text: disclosureText,
        creative_direction: creativeDirection,
        primary_avatar_id: primary,
        brand_kit_id: brandKitId,
        cast,
      });
      router.push(`/projects/${project.id}`);
    } catch (e: any) {
      setError(errorText(e));
      setSubmitting(false);
    }
  };

  return (
    <div className="p-4 sm:p-8 max-w-4xl">
      <PageHeader title="New project">Write what the video says and pick who is in it. You see the plan before any clips are made.</PageHeader>

      <div className="space-y-6">
        <div className="card p-4">
          <label className="label" htmlFor="new-project-title">Title</label>
          <input
            id="new-project-title"
            className="input"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="Three easy weeknight dinners"
          />
        </div>

        <div className="card p-4">
          <label className="label" htmlFor="new-project-script">Script</label>
          <AutoTextarea
            maxHeight="60dvh"
            id="new-project-script"
            className="input min-h-[140px]"
            value={script}
            onChange={(e) => setScript(e.target.value)}
            placeholder="Weeknight dinners don't have to be hard. Here are three you can make in 20 minutes…"
          />
          <EnhanceButton className="mt-2" text={script} kind="script" onUse={setScript} />
          <div className="text-xs text-ink-400 mt-2">
            This becomes the voiceover. The planner shortens it to fit the length you pick.
          </div>
        </div>

        <div className="card p-4">
          <label className="label" htmlFor="new-project-direction">Style and mood (optional)</label>
          <div className="flex flex-wrap gap-1.5 mb-2">
            {USE_CASE_PRESETS.map((p) => (
              <button
                key={p.label}
                type="button"
                className="chip text-xs py-1"
                title={p.direction}
                onClick={() => {
                  setCreativeDirection(p.direction);
                  if (p.mode) setMode(p.mode);
                  if (p.caption) setCaptionStyle(p.caption);
                  if (p.disclosure !== undefined) setDisclosureText(p.disclosure);
                }}
              >
                {p.label}
              </button>
            ))}
          </div>
          <AutoTextarea
            id="new-project-direction"
            className="input min-h-[80px]"
            value={creativeDirection}
            onChange={(e) => setCreativeDirection(e.target.value)}
            placeholder="Calm and friendly, bright kitchen, slow close-ups of the food"
          />
          <div className="text-xs text-ink-400 mt-2">
            How the video should look and feel. Tap an example above to fill this in; it also sets the kind of video
            and the captions.
          </div>
        </div>

        <div className="card p-4">
          <div className="label">Cast</div>
          <div className="text-xs text-ink-400 mb-2">
            Pick who is in the video. You can add places, styles and objects too.
          </div>
          <div className="text-xs uppercase text-ink-300 mt-3 mb-1">Characters</div>
          <div className="flex flex-wrap gap-2">
            {avatars.length === 0 && (
              <span className="text-xs text-ink-400">No characters yet. Make one in Cast.</span>
            )}
            {avatars.map((av) => {
              const on = cast.some(
                (c) => c.member_kind === "avatar" && c.avatar_id === av.id
              );
              const hero = av.assets.find((a) => a.asset_type === "hero") || av.assets[0];
              return (
                <button
                  key={av.id}
                  aria-pressed={on}
                  onClick={() => {
                    toggleAvatar(av);
                    if (!primary || primary === av.id) setPrimary(av.id);
                  }}
                  className={clsx("chip flex items-center gap-2 pl-1", on && "chip-active")}
                  title={av.persona || av.name}
                >
                  {hero ? (
                    <img
                      src={api.publicAsset(hero.public_token)}
                      alt=""
                      className="w-6 h-6 rounded-full object-cover border border-ink-700"
                    />
                  ) : (
                    <span
                      aria-hidden
                      className="w-6 h-6 rounded-full bg-ink-700 text-xs flex items-center justify-center text-ink-300"
                    >
                      {av.name.slice(0, 1).toUpperCase()}
                    </span>
                  )}
                  <span>{av.name}</span>
                </button>
              );
            })}
          </div>
          <div className="text-xs uppercase text-ink-300 mt-4 mb-1">Scenes, styles and objects</div>
          <div className="flex flex-wrap gap-2">
            {ingredients.length === 0 && (
              <span className="text-xs text-ink-400">None yet.</span>
            )}
            {ingredients.map((ing) => {
              const on = cast.some(
                (c) => c.member_kind === "ingredient" && c.ingredient_id === ing.id
              );
              const hero = ing.assets[0];
              return (
                <button
                  key={ing.id}
                  aria-pressed={on}
                  onClick={() => toggleIngredient(ing)}
                  className={clsx("chip flex items-center gap-2 pl-1", on && "chip-active")}
                  title={ing.visual_identity || ing.name}
                >
                  {hero ? (
                    <img
                      src={api.publicAsset(hero.public_token)}
                      alt=""
                      className="w-6 h-6 rounded-sm object-cover border border-ink-700"
                    />
                  ) : (
                    <span
                      aria-hidden
                      className="w-6 h-6 rounded-sm bg-ink-700 text-xs flex items-center justify-center text-ink-300"
                    >
                      {ing.kind.slice(0, 1).toUpperCase()}
                    </span>
                  )}
                  <span>{ing.name}</span>
                  <span className="text-xs opacity-75">{ing.kind}</span>
                </button>
              );
            })}
          </div>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
          <div className="card p-4 lg:col-span-2">
            <div className="label">Kind of video</div>
            <div role="group" aria-label="Kind of video" className="flex flex-col gap-2">
              {MODES.map((m) => (
                <button
                  key={m.id}
                  aria-pressed={mode === m.id}
                  onClick={() => setMode(m.id)}
                  className={clsx(
                    "text-left p-3 rounded-md border transition",
                    mode === m.id
                      ? "border-accent bg-accent/10"
                      : "border-ink-700 hover:border-ink-500"
                  )}
                >
                  <div className="text-sm font-medium">{m.label}</div>
                  <div className="text-xs text-ink-300 mt-0.5">{m.desc}</div>
                </button>
              ))}
            </div>
          </div>
          <div className="card p-4 space-y-4">
            <div>
              <label className="label" htmlFor="new-project-length">Length</label>
              <input
                id="new-project-length"
                aria-valuetext={`${duration} seconds`}
                type="range"
                min={10}
                max={60}
                step={5}
                value={duration}
                onChange={(e) => setDuration(parseInt(e.target.value))}
                className="w-full"
              />
              <div className="text-sm">{duration} seconds</div>
            </div>
            <div>
              <div className="label">Shape</div>
              <div role="group" aria-label="Shape" className="flex flex-wrap gap-2">
                {[
                  { id: "9:16", label: "9:16 upright" },
                  { id: "1:1", label: "1:1 square" },
                  { id: "16:9", label: "16:9 wide" },
                ].map((a) => (
                  <button
                    key={a.id}
                    aria-pressed={aspectRatio === a.id}
                    type="button"
                    onClick={() => setAspectRatio(a.id)}
                    className={clsx("chip text-xs", aspectRatio === a.id && "chip-active")}
                  >
                    {a.label}
                  </button>
                ))}
              </div>
            </div>
            <div>
              <label className="label" htmlFor="new-project-captions">Caption style</label>
              <select
                id="new-project-captions"
                className="input"
                value={captionStyle}
                onChange={(e) => setCaptionStyle(e.target.value)}
              >
                {CAPTION_STYLES.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.label}
                  </option>
                ))}
              </select>
            </div>
            <label className="text-sm flex items-center gap-2">
              <input
                type="checkbox"
                checked={disclosure}
                onChange={(e) => setDisclosure(e.target.checked)}
              />
              Show an “AI-made” note on the video
            </label>
            {disclosure && (
              <div>
                <label className="label" htmlFor="new-project-disclosure">Note text</label>
                <input
                  id="new-project-disclosure"
                  className="input"
                  value={disclosureText}
                  onChange={(e) => setDisclosureText(e.target.value)}
                  placeholder="AI-generated virtual creator"
                />
                <p className="mt-1 text-xs text-ink-400">
                  Small words on the picture that tell viewers it was made with AI.
                </p>
              </div>
            )}
          </div>
        </div>

        <div className="card p-4">
          <label className="label" htmlFor="new-project-cta">Closing line (optional)</label>
          <input
            id="new-project-cta"
            className="input"
            value={cta}
            onChange={(e) => setCta(e.target.value)}
            placeholder="Follow for more easy recipes"
          />
          <p className="mt-2 text-xs text-ink-400">
            Shown on its own screen at the end: what you want viewers to do next. Leave it empty for no closing screen.
          </p>
        </div>

        <div className="card p-4">
          <label className="label" htmlFor="new-project-brand">Brand kit (optional)</label>
          {brandKits.length === 0 ? (
            <div className="text-xs text-ink-400">
              No brand kits yet. Make one under <a href="/brand" className="underline">Brand</a> to put your logo
              and colors on the closing screen.
            </div>
          ) : (
            <select
              id="new-project-brand"
              className="input"
              value={brandKitId ?? ""}
              onChange={(e) => pickBrandKit(e.target.value ? Number(e.target.value) : null)}
            >
              <option value="">None</option>
              {brandKits.map((b) => (
                <option key={b.id} value={b.id}>
                  {b.name}
                </option>
              ))}
            </select>
          )}
          {brandKitId !== null && (
            <p className="mt-2 text-xs text-ink-400" role="status">
              {cta.trim() && cta === kitCta
                ? `The closing line above comes from this kit: “${cta}”. Change or clear it if you like.`
                : cta.trim()
                ? "Your own closing line above is kept."
                : "The closing line above is empty, so there is no closing screen and the logo isn't shown."}
            </p>
          )}
        </div>

        {error && <div role="alert" className="text-sm text-accent">{error}</div>}

        <div className="flex justify-end">
          <button className="btn-primary" disabled={submitting} onClick={submit}>
            {submitting ? "Creating…" : "Create and plan the video (about $0.01) →"}
          </button>
        </div>
      </div>
    </div>
  );
}
