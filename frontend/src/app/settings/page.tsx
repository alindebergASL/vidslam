"use client";
import { ReactNode, useEffect, useRef, useState } from "react";
import clsx from "clsx";
import { AuthGate } from "@/components/AuthGate";
import {
  AdultModePanel,
  adultFeatures,
  ContentLoadError,
  SafetyCheckCard,
  useContentModeState,
} from "@/components/AdultModePanel";
import { ApiKeysPanel } from "@/components/ApiKeysPanel";
import { ClipCheckPanel } from "@/components/ClipCheckPanel";
import { ModelsPanel } from "@/components/ModelsPanel";
import { PageHeader } from "@/components/PageHeader";
import { PromptingPanel } from "@/components/PromptingPanel";
import { RecentlyDeleted } from "@/components/RecentlyDeleted";
import { SecurityPanel } from "@/components/SecurityPanel";
import { SpendPanel } from "@/components/SpendPanel";
import { YouTubeCard } from "@/components/YouTubeCard";
import { api, SystemInfo } from "@/lib/api";

export default function SettingsPage() {
  return (
    <AuthGate>
      <Inner />
    </AuthGate>
  );
}

/** Each tab opens from its own hash (#keys) and from those of its sections
 * (#security), so links from other pages land on the right one. */
const TABS = [
  { id: "videos", label: "Making videos", sections: ["adult", "models", "clip-check", "prompting"] },
  { id: "spend", label: "Spend", sections: [] },
  { id: "youtube", label: "YouTube", sections: [] },
  { id: "keys", label: "API keys and sign-in", sections: ["security"] },
  { id: "deleted", label: "Recently deleted", sections: [] },
  { id: "about", label: "About this app", sections: ["deployment", "library"] },
];

const currentHash = () => window.location.hash.slice(1);

function tabFor(hash: string): string {
  const tab = TABS.find((t) => t.id === hash || t.sections.includes(hash));
  if (tab) return tab.id;
  // Back from Google's consent screen.
  return new URLSearchParams(window.location.search).has("youtube") ? "youtube" : "videos";
}

/** The tab the address points at, kept in step with links and the back button. */
function useHashTab() {
  // AuthGate only shows this page in the browser, so window is there.
  const [target, setTarget] = useState(() => ({ hash: currentHash() }));
  const navRef = useRef<HTMLElement>(null);
  const pageRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const open = () => {
      // A plain #link leaves a history entry the router doesn't know, and going
      // back to it from another page would do nothing: register it.
      if (!window.history.state) window.history.replaceState(null, "", window.location.href);
      setTarget({ hash: currentHash() });
    };
    // The router's own links to this page (the side menu, Activity) change
    // the address without a hashchange: let the browser follow those.
    const click = (e: MouseEvent) => {
      if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const a = e.target instanceof Element ? e.target.closest<HTMLAnchorElement>("a[href]") : null;
      if (!a || a.target || a.origin !== window.location.origin || a.pathname !== window.location.pathname) return;
      e.preventDefault();
      window.location.hash = a.hash || "videos";
    };
    window.addEventListener("hashchange", open);
    document.addEventListener("click", click, true);
    return () => {
      window.removeEventListener("hashchange", open);
      document.removeEventListener("click", click, true);
    };
  }, []);

  useEffect(() => {
    const { hash } = target;
    const nav = navRef.current;
    const link = nav?.querySelector<HTMLElement>("[aria-current]");
    if (nav && link) nav.scrollLeft = link.offsetLeft - 16;
    if (!hash || !pageRef.current) return;

    const isTab = TABS.some((t) => t.id === hash);
    const place = () => {
      const el = document.getElementById(hash);
      if (!el) return;
      // The start of a tab is already in view unless the page is scrolled past it.
      const margin = parseFloat(getComputedStyle(el).scrollMarginTop) || 0;
      if (isTab && el.getBoundingClientRect().top >= margin) return;
      el.scrollIntoView();
    };
    // The cards above a section are still loading and growing: hold it in
    // place until they settle or the person takes over.
    const watch = new ResizeObserver(place);
    const takeOver = ["wheel", "touchstart", "pointerdown", "keydown"];
    const stop = () => {
      watch.disconnect();
      window.clearTimeout(timer);
      takeOver.forEach((e) => window.removeEventListener(e, stop));
    };
    const timer = window.setTimeout(stop, 5000);
    takeOver.forEach((e) => window.addEventListener(e, stop, { passive: true }));
    place();
    watch.observe(pageRef.current);
    return stop;
  }, [target]);

  return { tab: tabFor(target.hash), navRef, pageRef };
}

/** One tab's cards. A closed tab stays mounted, so unsaved edits are kept. */
function TabPanel({ id, tab, children }: { id: string; tab: string; children: ReactNode }) {
  return (
    <div id={id} hidden={tab !== id} className="scroll-mt-28 md:scroll-mt-16">
      {children}
    </div>
  );
}

type Health = {
  ok: boolean;
  results: { group: string; mode: string; ok: boolean; message: string; latency_ms?: number }[];
};

function Inner() {
  const { tab, navRef, pageRef } = useHashTab();
  const [info, setInfo] = useState<SystemInfo | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Adult content on this deployment (null while loading or after a failed
  // read: nothing adult shows, and a failed read offers a neutral retry).
  const content = useContentModeState();
  const adult = adultFeatures(content.mode);

  useEffect(() => {
    api.systemInfo().then(setInfo).catch((e) => setError(e.message));
  }, []);

  const runHealth = async () => {
    setBusy(true);
    try {
      setHealth(await api.healthCheck());
    } catch (e: any) {
      setHealth({ ok: false, results: [{ group: "error", mode: "", ok: false, message: e.message }] });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div ref={pageRef} className="p-4 sm:p-8 max-w-4xl">
      <PageHeader title="Settings">
        How your videos are made, what you spend, and the accounts this app uses.
      </PageHeader>

      <nav
        ref={navRef}
        aria-label="Settings sections"
        className="sticky top-12 md:top-0 z-10 -mx-4 sm:mx-0 px-4 sm:px-0 py-2 mb-4 bg-ink-950/90 backdrop-blur-sm flex gap-2 overflow-x-auto"
      >
        {TABS.map((t) => (
          <a
            key={t.id}
            href={`#${t.id}`}
            aria-current={tab === t.id ? "true" : undefined}
            className={clsx("chip text-xs whitespace-nowrap", tab === t.id && "chip-active")}
          >
            {t.label}
          </a>
        ))}
      </nav>

      <TabPanel id="videos" tab={tab}>
        {adult === true && (
          <div id="adult" className="scroll-mt-28 md:scroll-mt-16">
            {/* Reuses this page's read so the card doesn't wait for a second one. */}
            <AdultModePanel initial={content.mode} />
          </div>
        )}
        {adult === false && <SafetyCheckCard />}
        {adult === null && content.failed && (
          // Every panel that reads this setting tries again.
          <ContentLoadError
            onRetry={() => window.dispatchEvent(new Event("content-mode-changed"))}
            className="card p-4 mb-6"
          />
        )}

        <div id="models" className="scroll-mt-28 md:scroll-mt-16">
          <ModelsPanel />
        </div>

        <div id="clip-check" className="scroll-mt-28 md:scroll-mt-16">
          <ClipCheckPanel />
        </div>

        <div id="prompting" className="scroll-mt-28 md:scroll-mt-16">
          <PromptingPanel />
        </div>
      </TabPanel>

      <TabPanel id="spend" tab={tab}>
        <SpendPanel />
      </TabPanel>

      <TabPanel id="youtube" tab={tab}>
        <YouTubeCard />
      </TabPanel>

      <TabPanel id="keys" tab={tab}>
        <ApiKeysPanel />

        <section className="card p-4 mb-6" aria-labelledby="connections-heading">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <h2 id="connections-heading" className="text-lg font-medium">Connection test</h2>
            <button type="button" className="btn-ghost text-xs" disabled={busy} onClick={runHealth}>
              {busy ? "Testing…" : "Test all providers"}
            </button>
          </div>
          {!health ? (
            <p className="text-xs text-ink-400">
              Asks each provider for a quick answer without making anything (OpenRouter <code>/models</code>,
              ElevenLabs <code>/voices</code>). In mock mode it reports <code>mock</code>.
            </p>
          ) : (
            <div className="space-y-1.5">
              {health.results.map((r) => (
                <div
                  key={r.group}
                  className={`flex items-start gap-2 text-xs rounded-md px-3 py-1.5 border ${
                    r.ok
                      ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
                      : "border-red-500/40 bg-red-500/10 text-red-300"
                  }`}
                >
                  <span className="w-4 shrink-0 text-center">{r.ok ? "✓" : "✕"}</span>
                  <span className="shrink-0 font-medium capitalize">{r.group}</span>
                  {r.mode && <span className="shrink-0 text-ink-300">({r.mode})</span>}
                  <span className="min-w-0 wrap-anywhere text-ink-200">{r.message}</span>
                </div>
              ))}
            </div>
          )}
        </section>

        <div id="security" className="scroll-mt-28 md:scroll-mt-16">
          <SecurityPanel />
        </div>
      </TabPanel>

      <TabPanel id="deleted" tab={tab}>
        <RecentlyDeleted adult={adult === true} />
      </TabPanel>

      <TabPanel id="about" tab={tab}>
        {error && <div role="alert" className="text-sm text-accent mb-4">{error}</div>}
        {!info && !error && <div className="h-32 skeleton" aria-busy="true" />}
        {info && (
          <>
            <section id="deployment" className="card p-4 mb-6 scroll-mt-28 md:scroll-mt-16">
              <h2 className="text-lg font-medium mb-3">This app</h2>
              <dl className="grid grid-cols-2 gap-4 text-sm">
                <Row label="Version" value={info.version} />
                <Row label="Mode" value={info.mock_providers ? "Mock providers" : "Live providers"} />
              </dl>
              {/* Open from the start when something is missing. */}
              <details className="mt-3" open={!info.ffmpeg_available || !info.ffprobe_available}>
                <summary className="w-fit cursor-pointer text-sm text-ink-300 hover:text-ink-100 pointer-coarse:py-3">
                  Technical details
                </summary>
                <dl className="mt-3 grid grid-cols-2 lg:grid-cols-3 gap-y-3 gap-x-4 text-sm">
                  <Row label="Redis" value={info.redis_configured ? "Configured" : "Inline jobs"} />
                  <Row label="FFmpeg" value={info.ffmpeg_available ? "Available" : "Missing"} bad={!info.ffmpeg_available} />
                  <Row label="FFprobe" value={info.ffprobe_available ? "Available" : "Missing"} bad={!info.ffprobe_available} />
                  <Row label="Data folder" value={info.data_dir} />
                  <Row label="Web address" value={info.public_base_url} />
                </dl>
              </details>
            </section>

            <section id="library" className="card p-4 mb-6 scroll-mt-28 md:scroll-mt-16">
              <h2 className="text-lg font-medium mb-3">Library</h2>
              <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
                <Stat label="Characters" value={info.counts.avatars} />
                <Stat label="Scenes, styles and objects" value={info.counts.ingredients} />
                <Stat label="Brand kits" value={info.counts.brand_kits} />
                <Stat label="Projects" value={info.counts.projects} />
                <Stat label="Video versions" value={info.counts.renders} />
              </div>
            </section>
          </>
        )}
      </TabPanel>
    </div>
  );
}

function Row({ label, value, bad }: { label: string; value: string; bad?: boolean }) {
  return (
    <div>
      <dt className="text-xs uppercase tracking-wider text-ink-400">{label}</dt>
      <dd className={`mt-0.5 break-all ${bad ? "text-accent" : "text-ink-100"}`}>{value}</dd>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: number }) {
  return (
    <div className="card bg-ink-800 p-3 text-center">
      <div className="text-2xl font-semibold">{value}</div>
      <div className="text-xs text-ink-300 mt-1">{label}</div>
    </div>
  );
}
