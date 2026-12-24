"use client";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import clsx from "clsx";
import { api, Activity } from "@/lib/api";
import { ActivityBell } from "@/components/ActivityPanel";
import { useActivity } from "@/components/NotificationsProvider";

type CountKey = keyof Activity["counts"];

const items: { href: string; label: string; icon: string; running?: CountKey }[] = [
  { href: "/", label: "Dashboard", icon: "▦" },
  { href: "/studio", label: "Studio", icon: "✦", running: "studio" },
  { href: "/projects", label: "Projects", icon: "▷", running: "projects" },
  { href: "/ambient", label: "Ambient", icon: "∿", running: "ambient" },
  { href: "/sound", label: "Sound Studio", icon: "♪", running: "sound" },
  { href: "/publishing", label: "Publishing", icon: "⇪", running: "publish" },
  { href: "/results", label: "Results", icon: "↗" },
  { href: "/cast", label: "Cast", icon: "☺", running: "training" },
  { href: "/brand", label: "Brand", icon: "◆" },
  { href: "/settings", label: "Settings", icon: "⚙" },
];

function isActive(path: string | null | undefined, href: string): boolean {
  if (!path) return false;
  return href === "/" ? path === "/" : path.startsWith(href);
}

/** A small spinner and count beside a nav item while work runs there. */
function Running({ n }: { n: number }) {
  if (n <= 0) return null;
  return (
    <span className="ml-auto inline-flex items-center gap-1 text-xs text-iris-soft" title={`${n} running`}>
      <span
        aria-hidden
        className="inline-block w-2.5 h-2.5 rounded-full border-2 border-iris-soft border-t-transparent animate-spin"
      />
      <span aria-hidden>{n}</span>
      <span className="sr-only">, {n} running</span>
    </span>
  );
}

async function doLogout(router: ReturnType<typeof useRouter>) {
  try {
    await api.logout();
  } catch {
    /* even a failed logout should send the user back to the gate */
  }
  // Hard reload so AuthGate's authStatus runs fresh against the cleared cookie.
  if (typeof window !== "undefined") window.location.href = "/";
  else router.push("/");
}

export function SideNav() {
  const path = usePathname();
  const router = useRouter();
  const [mobileOpen, setMobileOpen] = useState(false);
  const { activity } = useActivity();
  const runningFor = (k?: CountKey) => (k && activity ? activity.counts[k] || 0 : 0);

  // Close the mobile drawer when the route changes.
  useEffect(() => {
    setMobileOpen(false);
  }, [path]);

  // Public share pages render without the app chrome.
  if (path?.startsWith("/share/")) return null;

  return (
    <>
      {/* Mobile top bar (hidden on md+). Stays in-flow so content sits below. */}
      <header className="md:hidden sticky top-0 z-20 flex items-center justify-between bg-ink-900/80 backdrop-blur-md border-b border-ink-800 px-4 h-12">
        <button
          type="button"
          aria-label="Open navigation menu"
          aria-expanded={mobileOpen}
          onClick={() => setMobileOpen(true)}
          className="inline-flex size-11 -ml-3 items-center justify-center text-ink-100 text-xl"
        >
          ☰
        </button>
        <div className="text-sm font-bold text-grad">AvatarVideoStudio</div>
        <div className="min-w-6 flex justify-end">
          <ActivityBell className="-mr-1.5" />
        </div>
      </header>

      {/* Mobile drawer */}
      {mobileOpen && (
        <div
          className="md:hidden fixed inset-0 z-30 bg-black/60"
          onClick={() => setMobileOpen(false)}
          role="presentation"
        >
          <nav
            aria-label="Primary"
            className="absolute inset-y-0 left-0 w-64 bg-ink-900 border-r border-ink-800 p-4 flex flex-col overflow-y-auto"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between mb-4">
              <div className="text-lg font-semibold tracking-tight">AvatarVideoStudio</div>
              <button
                type="button"
                aria-label="Close navigation menu"
                onClick={() => setMobileOpen(false)}
                className="inline-flex size-11 -mr-3 items-center justify-center text-ink-300 hover:text-white text-lg"
              >
                ✕
              </button>
            </div>
            <div className="flex flex-col gap-1">
              {items.map((it) => (
                <Link
                  key={it.href}
                  href={it.href}
                  onClick={() => setMobileOpen(false)}
                  aria-current={isActive(path, it.href) ? "page" : undefined}
                  className={clsx(
                    "flex items-center gap-3 px-3 py-2 pointer-coarse:min-h-11 rounded-md text-sm transition",
                    isActive(path, it.href)
                      ? "bg-ink-700 text-white"
                      : "text-ink-200 hover:bg-ink-800"
                  )}
                >
                  <span className="w-5 text-center text-ink-400" aria-hidden>{it.icon}</span>
                  <span>{it.label}</span>
                  <Running n={runningFor(it.running)} />
                </Link>
              ))}
            </div>
            <div className="mt-auto pt-3 border-t border-ink-800 space-y-2">
              <button
                type="button"
                className="w-full text-left px-3 py-2 pointer-coarse:min-h-11 text-sm rounded-md text-ink-200 hover:bg-ink-800"
                onClick={() => doLogout(router)}
              >
                Sign out
              </button>
              <div className="text-xs text-ink-400 px-3">v0.1 MVP</div>
            </div>
          </nav>
        </div>
      )}

      {/* Desktop side nav (≥md) */}
      <aside
        aria-label="Primary"
        className="w-56 shrink-0 border-r border-ink-800 bg-ink-900/60 backdrop-blur-md p-4 hidden md:flex md:flex-col md:sticky md:top-0 md:h-dvh md:overflow-y-auto"
      >
        <div className="px-2 py-3 mb-4 flex items-start justify-between gap-1">
          <div className="min-w-0">
            <div className="text-base font-bold tracking-tight text-grad whitespace-nowrap">
              AvatarVideoStudio
            </div>
            <div className="text-xs text-ink-400 mt-0.5">Videos, stories, scenes</div>
          </div>
          <ActivityBell className="-mr-2 -mt-1.5 shrink-0" />
        </div>
        <nav className="flex flex-col gap-1">
          {items.map((it) => {
            const active = isActive(path, it.href);
            return (
              <Link
                key={it.href}
                href={it.href}
                aria-current={active ? "page" : undefined}
                className={clsx(
                  "relative flex items-center gap-3 px-3 py-2 pointer-coarse:min-h-11 rounded-lg text-sm transition",
                  active
                    ? "bg-ink-800 text-white shadow-glow"
                    : "text-ink-200 hover:bg-ink-800/70 hover:text-ink-100"
                )}
              >
                {/* Gradient rail marks the active section. */}
                {active && (
                  <span
                    aria-hidden
                    className="absolute left-0 top-1.5 bottom-1.5 w-0.5 rounded-full grad"
                  />
                )}
                <span
                  className={clsx("w-5 text-center", active ? "text-iris-soft" : "text-ink-400")}
                  aria-hidden
                >
                  {it.icon}
                </span>
                <span>{it.label}</span>
                <Running n={runningFor(it.running)} />
              </Link>
            );
          })}
        </nav>
        <div className="mt-auto pt-3 border-t border-ink-800 space-y-2">
          <button
            type="button"
            className="w-full text-left px-3 py-2 pointer-coarse:min-h-11 text-sm rounded-lg text-ink-300 hover:text-white hover:bg-ink-800/70 transition"
            onClick={() => doLogout(router)}
          >
            Sign out
          </button>
          <div className="text-xs text-ink-400 px-3">v0.1 MVP</div>
        </div>
      </aside>
    </>
  );
}
