"use client";
import Link from "next/link";
import { useEffect, useState } from "react";
import { AuthGate } from "@/components/AuthGate";
import { OnboardingChecklist } from "@/components/OnboardingChecklist";
import { PageHeader } from "@/components/PageHeader";
import { PictureInFrame } from "@/components/PictureInFrame";
import { StatusBadge } from "@/components/StatusBadge";
import { useToast } from "@/components/Toaster";
import { api, Avatar, Ingredient, Project } from "@/lib/api";
import { formatDuration, modeLabel, projectHref } from "@/lib/labels";

const PROVIDER_NAMES: Record<string, string> = {
  openrouter: "OpenRouter", elevenlabs: "ElevenLabs", gemini: "Google", replicate: "Replicate",
  sogni: "Sogni", runware: "Runware",
};
// Every kind that can call a paid provider, or "nothing is billed" could lie
// (e.g. a live lip-sync model while the video model is still a mock).
const KIND_NAMES: Record<string, string> = {
  chat: "planning", image: "images", video: "video", tts: "voice", music: "music",
  lipsync: "lip-sync", bg_removal: "background removal", upscale: "enlarging", training_lora: "look training", training_voice: "voice cloning",
};

/** One sentence for the provider status instead of raw flags. */
function providerSummary(st: Record<string, any>): { live: boolean; text: string } {
  const kinds = Object.keys(KIND_NAMES).filter((k) => typeof st[k] === "string");
  // "local" runs in this app (the free basic upscale): not a paid provider.
  const real = kinds.filter((k) => !["mock", "off", "unavailable", "local"].includes(st[k]));
  // Kinds that only lack their provider's API key (e.g. no Runware key yet):
  // not switched off, so say they need a key instead.
  const needsKeyKinds: string[] = Array.isArray(st.needs_key) ? st.needs_key : [];
  const needsKey = kinds.filter((k) => st[k] === "unavailable" && needsKeyKinds.includes(k)).map((k) => KIND_NAMES[k]);
  const needsKeyText = needsKey.length ? ` Needs a key: ${needsKey.join(", ")}.` : "";
  // Kinds whose provider is switched off in Settings → API keys.
  const switchedOff = kinds
    .filter((k) => st[k] === "unavailable" && !needsKeyKinds.includes(k))
    .map((k) => KIND_NAMES[k]);
  if (st.mock_providers_env === true || real.length === 0) {
    if (switchedOff.length && st.mock_providers_env !== true) {
      const placeholder = ["chat", "image", "video", "tts", "music"].filter((k) => st[k] === "mock").map((k) => KIND_NAMES[k]);
      return {
        live: false,
        text:
          `Switched off: ${switchedOff.join(", ")}.` +
          (placeholder.length ? ` Uses placeholders (no key yet): ${placeholder.join(", ")}.` : "") +
          needsKeyText,
      };
    }
    return { live: false, text: "Demo mode: videos use placeholder clips and nothing is billed." };
  }
  const names = [...new Set(real.map((k) => PROVIDER_NAMES[st[k]] || st[k]))].join(", ");
  // Only the everyday kinds are worth calling out as placeholders; optional
  // extras (lip-sync off, no training key) would just add noise.
  const mocked = ["chat", "image", "video", "tts", "music"]
    .filter((k) => st[k] === "mock")
    .map((k) => KIND_NAMES[k]);
  return {
    live: true,
    text:
      `Connected to ${names}.` +
      (mocked.length ? ` Still uses placeholders for: ${mocked.join(", ")}.` : "") +
      (switchedOff.length ? ` Switched off: ${switchedOff.join(", ")}.` : "") +
      needsKeyText,
  };
}

const MAKE = [
  { href: "/projects/new", icon: "▷", title: "A short video", text: "Turn your script into a video with pictures and a voice." },
  { href: "/sound/stories/new", icon: "♪", title: "An audio story", text: "Give an idea, get a story read aloud." },
  { href: "/ambient/new", icon: "∿", title: "An ambient scene", text: "A calm scene with sound that plays for hours." },
];

// "Recent videos" tiles share one height; the width follows the video's shape.
const TILE_WIDTHS: Record<string, string> = { "16:9": "w-78", "1:1": "w-44", "9:16": "w-25" };

export default function DashboardPage() {
  return (
    <AuthGate>
      <Dashboard />
    </AuthGate>
  );
}

function Dashboard() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [thumbnails, setThumbnails] = useState<Record<number, number | null>>({});
  const [avatars, setAvatars] = useState<Avatar[]>([]);
  const [ingredients, setIngredients] = useState<Ingredient[]>([]);
  const [providerStatus, setProviderStatus] = useState<Record<string, any> | null>(null);
  const [health, setHealth] = useState<{
    ok: boolean;
    results: { group: string; mode: string; ok: boolean; message: string; latency_ms?: number }[];
  } | null>(null);
  const [healthBusy, setHealthBusy] = useState(false);
  const [recent, setRecent] = useState<
    { render_id: number; project_id: number; project_title: string; project_mode?: string; aspect_ratio?: string; created_at: string }[]
  >([]);

  const [seeding, setSeeding] = useState(false);
  // `loaded` gates the empty-state card so it never flashes during the first
  // fetch (when avatars/projects/ingredients are still empty arrays).
  const [loaded, setLoaded] = useState(false);
  const toast = useToast();

  const loadAll = async () => {
    api.recentRenders(12).then(setRecent).catch(() => setRecent([]));
    const ps = await api.listProjects();
    setProjects(ps);
    setThumbnails(Object.fromEntries(ps.map((p) => [p.id, p.latest_render_id ?? null])));
    setAvatars(await api.listAvatars());
    setIngredients(await api.listIngredients());
    setLoaded(true);
  };

  const seedDemo = async () => {
    setSeeding(true);
    try {
      const r = await api.seedDemo();
      await loadAll();
      toast.success(
        r.already_seeded
          ? "Your library already has content, so nothing was added"
          : "Demo characters and project loaded"
      );
    } catch (e: any) {
      toast.error(e.message || "Couldn't load the demo");
    } finally {
      setSeeding(false);
    }
  };

  useEffect(() => {
    loadAll();
    api.providerStatus().then(setProviderStatus);
  }, []);

  const isEmpty = loaded && avatars.length === 0 && projects.length === 0 && ingredients.length === 0;

  return (
    <div className="p-4 sm:p-8 max-w-6xl">
      <PageHeader title="Dashboard">Make something new, or carry on where you left off.</PageHeader>

      <section className="mb-8">
        <h2 className="text-lg font-medium mb-3">Make something</h2>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
          {MAKE.map((m) => (
            <Link key={m.href} href={m.href} className="card card-hover flex gap-3 p-4 sm:flex-col sm:gap-2">
              <span aria-hidden className="text-2xl leading-none text-iris-soft">{m.icon}</span>
              <span>
                <span className="block font-medium">{m.title}</span>
                <span className="mt-1 block text-sm text-ink-300">{m.text}</span>
              </span>
            </Link>
          ))}
        </div>
      </section>

      <OnboardingChecklist />

      {isEmpty && (
        <div className="card p-6 mb-8 border-accent/40 bg-linear-to-br from-accent/10 via-ink-900 to-ink-900">
          <div className="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-4">
            <div>
              <div className="text-xl font-semibold">Get started in one click</div>
              <p className="text-sm text-ink-300 mt-1 max-w-xl">
                Your library is empty. The demo adds two characters, a scene, a film style,
                a brand kit and a sample project, so you can make a video without uploading anything.
              </p>
            </div>
            <div className="flex flex-col sm:flex-row gap-2 shrink-0">
              <button className="btn-primary" disabled={seeding} onClick={seedDemo}>
                {seeding ? "Loading demo…" : "Load the demo"}
              </button>
              <Link href="/cast" className="btn-ghost">
                Or add your own characters
              </Link>
            </div>
          </div>
        </div>
      )}

      {recent.length > 0 && (
        <section className="mb-10">
          <h2 className="text-lg font-medium mb-3">Recent videos</h2>
          <div className="flex gap-3 overflow-x-auto pb-2 -mx-1 px-1">
            {recent.map((r) => (
              <Link
                key={r.render_id}
                href={`/projects/${r.project_id}/render?id=${r.render_id}`}
                className={`shrink-0 group ${TILE_WIDTHS[r.aspect_ratio ?? ""] ?? TILE_WIDTHS["9:16"]}`}
                title={r.project_title}
              >
                <div className="h-44 rounded-lg overflow-hidden bg-ink-800 border border-ink-800 transition group-hover:border-iris/40 group-hover:shadow-glow">
                  <img src={api.renderThumb(r.render_id)} alt="" className="w-full h-full object-cover" />
                </div>
                <div className="mt-1.5 text-sm text-ink-200 line-clamp-2 wrap-anywhere">{r.project_title}</div>
              </Link>
            ))}
          </div>
        </section>
      )}

      <section className="mb-10">
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-lg font-medium">Recent projects</h2>
          <div className="flex gap-5">
            <Link href="/sound" className="tap text-sm text-ink-300 hover:text-ink-100">
              Your stories →
            </Link>
            <Link href="/projects" className="tap text-sm text-ink-300 hover:text-ink-100">
              View all →
            </Link>
          </div>
        </div>
        {projects.length === 0 ? (
          loaded && (
            <div className="card p-6 text-ink-300 text-sm">
              No projects yet. Choose something to make above{isEmpty && ", or load the demo"}.
            </div>
          )
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
            {projects.slice(0, 6).map((p) => {
              const rid = thumbnails[p.id];
              return (
                <Link
                  href={projectHref(p.id, p.mode)}
                  key={p.id}
                  className="card overflow-hidden card-hover flex flex-col"
                >
                  <div className="h-36 bg-ink-800 overflow-hidden">
                    {rid ? (
                      <PictureInFrame url={api.renderThumb(rid)} />
                    ) : (
                      <div className="w-full h-full flex items-center justify-center text-ink-300 text-xs">
                        No video yet
                      </div>
                    )}
                  </div>
                  <div className="p-4">
                    <div className="text-sm font-medium">{p.title || "Untitled"}</div>
                    <div className="text-xs text-ink-300 mt-1">
                      {p.mode === "ambient_loop" ? (
                        <span className="text-iris-soft">∿ Ambient scene</span>
                      ) : (
                        modeLabel(p.mode)
                      )}{" "}
                      · {formatDuration(p.target_duration_seconds)}
                    </div>
                    <StatusBadge status={p.status} className="mt-3" />
                  </div>
                </Link>
              );
            })}
          </div>
        )}
      </section>

      <section className="mb-10">
        <h2 className="text-lg font-medium mb-3">Cast</h2>
        <div className="flex flex-wrap gap-2">
          <CastLink href="/cast" label="Characters" count={avatars.length} />
          <CastLink
            href="/cast?filter=scene"
            label="Scenes"
            count={ingredients.filter((i) => i.kind === "scene").length}
          />
          <CastLink
            href="/cast?filter=style"
            label="Styles"
            count={ingredients.filter((i) => i.kind === "style").length}
          />
          <CastLink
            href="/cast?filter=object"
            label="Objects & props"
            count={ingredients.filter((i) => i.kind === "object" || i.kind === "prop").length}
          />
        </div>
      </section>

      {providerStatus && (
        <div className="border-t border-ink-800 pt-4">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs">
            {(() => {
              const sum = providerSummary(providerStatus);
              return (
                <span className="flex items-center gap-2 text-ink-300">
                  <span
                    aria-hidden
                    className={`w-2 h-2 shrink-0 rounded-full ${sum.live ? "bg-emerald-400" : "bg-amber-400"}`}
                  />
                  {sum.text}
                </span>
              );
            })()}
            <Link href="/settings#models" className="tap text-ink-300 hover:text-ink-100">
              Models →
            </Link>
            <Link href="/settings#keys" className="tap text-ink-300 hover:text-ink-100">
              API keys →
            </Link>
            <button
              className="btn-ghost text-xs ml-auto"
              disabled={healthBusy}
              onClick={async () => {
                setHealthBusy(true);
                try {
                  setHealth(await api.healthCheck());
                } catch (e: any) {
                  setHealth({ ok: false, results: [{ group: "error", mode: "", ok: false, message: e.message }] });
                } finally {
                  setHealthBusy(false);
                }
              }}
            >
              {healthBusy ? "Testing…" : "Test provider keys"}
            </button>
          </div>
          {health && (
            <div className="mt-3 space-y-1.5">
              {health.results.map((r) => (
                <div
                  key={r.group}
                  className={`flex items-center gap-2 text-xs rounded-md px-3 py-1.5 border ${
                    r.ok
                      ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
                      : "border-red-500/40 bg-red-500/10 text-red-300"
                  }`}
                >
                  <span className="w-4 text-center">{r.ok ? "✓" : "✕"}</span>
                  <span className="font-medium capitalize">{PROVIDER_NAMES[r.group] || r.group}</span>
                  <span className="text-ink-300">({r.mode})</span>
                  <span className="text-ink-200">{r.message}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function CastLink({ href, label, count }: { href: string; label: string; count: number }) {
  return (
    <Link href={href} className="chip">
      {label} <span className="font-medium text-ink-100">{count}</span>
    </Link>
  );
}
