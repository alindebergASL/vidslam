"use client";
import Link from "next/link";
import { useEffect, useState } from "react";
import { AuthGate } from "@/components/AuthGate";
import { PageHeader } from "@/components/PageHeader";
import { PictureInFrame } from "@/components/PictureInFrame";
import { StatusBadge } from "@/components/StatusBadge";
import { useToast } from "@/components/Toaster";
import { useEvents } from "@/components/NotificationsProvider";
import { api, Project } from "@/lib/api";
import { formatDuration, modeLabel, projectHref } from "@/lib/labels";

export default function ProjectsPage() {
  return (
    <AuthGate>
      <Inner />
    </AuthGate>
  );
}

type StatusFilter = "all" | "draft" | "in_progress" | "completed" | "failed";

const FILTERS: { id: StatusFilter; label: string }[] = [
  { id: "all", label: "All" },
  { id: "draft", label: "Draft" },
  { id: "in_progress", label: "In progress" },
  { id: "completed", label: "Finished" },
  { id: "failed", label: "Failed" },
];

// Project.status spans several lifecycle values; collapse them into the chips
// the user actually cares about: still being edited, currently rendering,
// shippable, or broken.
function bucket(status: string): StatusFilter {
  if (status === "completed") return "completed";
  if (status === "failed") return "failed";
  if (status === "draft" || status === "") return "draft";
  return "in_progress";
}

function Inner() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const toast = useToast();
  const reload = () =>
    api.listProjects().then((rows) => {
      setProjects(rows);
      setLoaded(true);
    });
  useEffect(() => {
    reload();
  }, []);
  // Status chips stay current: a finished, failed or started render or plan
  // reloads the list (no timer).
  useEvents(
    (ev) => (ev.kind === "render" || ev.kind === "plan") && ev.status !== "progress",
    () => {
      reload().catch(() => {});
    }
  );

  const q = query.trim().toLowerCase();
  const filtered = projects.filter((p) => {
    if (statusFilter !== "all" && bucket(p.status) !== statusFilter) return false;
    if (!q) return true;
    return (
      (p.title || "").toLowerCase().includes(q) ||
      (p.original_script || "").toLowerCase().includes(q) ||
      (p.cta_text || "").toLowerCase().includes(q)
    );
  });
  const counts: Record<StatusFilter, number> = {
    all: projects.length,
    draft: projects.filter((p) => bucket(p.status) === "draft").length,
    in_progress: projects.filter((p) => bucket(p.status) === "in_progress").length,
    completed: projects.filter((p) => bucket(p.status) === "completed").length,
    failed: projects.filter((p) => bucket(p.status) === "failed").length,
  };

  return (
    <div className="p-4 sm:p-8 max-w-6xl">
      <PageHeader
        title="Projects"
        actions={
          <Link href="/projects/new" className="btn-primary">
            + New project
          </Link>
        }
      >
        Every video you are making or have made. Open one to edit it or watch it.
      </PageHeader>

      {loaded && projects.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 mb-5">
          {FILTERS.map((f) => (
            <button
              key={f.id}
              onClick={() => setStatusFilter(f.id)}
              className={`chip text-xs ${statusFilter === f.id ? "chip-active" : ""}`}
              aria-pressed={statusFilter === f.id}
            >
              {f.label} <span className="opacity-75">{counts[f.id]}</span>
            </button>
          ))}
          <div className="relative w-full xl:ml-auto xl:w-72">
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search titles and scripts"
              aria-label="Search projects"
              className="input text-sm py-1.5 pl-8 pr-10"
            />
            <span aria-hidden className="absolute left-2.5 top-1/2 -translate-y-1/2 text-ink-400 text-xs">
              ⌕
            </span>
            {query && (
              <button
                type="button"
                aria-label="Clear search"
                onClick={() => setQuery("")}
                className="absolute inset-y-0 right-0 w-10 text-ink-300 hover:text-ink-100 text-xs"
              >
                ✕
              </button>
            )}
          </div>
        </div>
      )}

      {!loaded ? (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4" aria-hidden>
          {Array.from({ length: 3 }).map((_, i) => (
            <div key={i} className="card p-4 space-y-3">
              <div className="h-4 skeleton w-2/3" />
              <div className="h-3 skeleton w-1/3" />
              <div className="h-5 skeleton w-20" />
            </div>
          ))}
        </div>
      ) : projects.length === 0 ? (
        <div className="card p-8 text-ink-300 text-sm text-center">No projects yet.</div>
      ) : filtered.length === 0 ? (
        <div className="card p-8 text-center">
          <div className="text-sm font-medium">
            {q ? `No matches for “${query}”` : "Nothing here"}
          </div>
          <div className="text-xs text-ink-300 mt-1">
            {statusFilter !== "all"
              ? `Try another status, or tap “All”.`
              : "Adjust the search to find what you’re looking for."}
          </div>
        </div>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
          {filtered.map((p) => (
            <div key={p.id} className="card overflow-hidden card-hover flex flex-col">
              {/* Ambient scenes live in their own section; the storyboard
                  editor would make no sense for them. */}
              <Link href={projectHref(p.id, p.mode)} className="block">
                <div className="h-36 bg-ink-800 overflow-hidden flex items-center justify-center">
                  {p.latest_render_id ? (
                    <PictureInFrame url={api.renderThumb(p.latest_render_id)} />
                  ) : (
                    <span className="text-xs text-ink-400">No video yet</span>
                  )}
                </div>
                <div className="p-4 pb-2">
                <div className="text-sm font-medium">{p.title || "Untitled"}</div>
                <div className="text-xs text-ink-300 mt-1">
                  {p.mode === "ambient_loop" ? (
                    <span className="text-iris-soft">∿ Ambient scene</span>
                  ) : (
                    modeLabel(p.mode)
                  )}{" "}
                  · {formatDuration(p.target_duration_seconds)} · {p.aspect_ratio}
                </div>
                <StatusBadge status={p.status} className="mt-3" />
                </div>
              </Link>
              <div className="mt-auto flex justify-end px-2 pb-2">
                {p.mode !== "ambient_loop" && p.mode !== "story_video" && (
                <button
                  className="tap px-2 py-1 text-xs text-ink-300 hover:text-ink-100"
                  aria-label={`Duplicate project "${p.title || "Untitled"}"`}
                  onClick={async () => {
                    try {
                      const dup = await api.duplicateProject(p);
                      window.location.href = `/projects/${dup.id}`;
                    } catch (e: any) {
                      toast.error(e.message || "Duplicate failed");
                    }
                  }}
                >
                  Duplicate
                </button>
                )}
                <button
                  className="tap px-2 py-1 text-xs text-ink-300 hover:text-red-300"
                  aria-label={`Delete project "${p.title || "Untitled"}"`}
                  onClick={async () => {
                    if (
                      !window.confirm(
                        `Delete project "${p.title || "Untitled"}"? This cannot be undone.`
                      )
                    )
                      return;
                    try {
                      await api.deleteProject(p.id);
                      toast.success(`Deleted "${p.title || "Untitled"}"`);
                      reload();
                    } catch (e: any) {
                      toast.error(e.message || "Delete failed");
                    }
                  }}
                >
                  Delete
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
