"use client";
import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import clsx from "clsx";
import { AuthGate } from "@/components/AuthGate";
import { PageHeader } from "@/components/PageHeader";
import { Dropzone } from "@/components/Dropzone";
import { TrainPanel } from "@/components/TrainPanel";
import { AssignDialog, ASSET_SLOTS, demoteOtherHeroes, slotLabel } from "@/components/AssignDialog";
import { useToast } from "@/components/Toaster";
import { VoiceSampleButton } from "@/components/VoiceSampleButton";
import {
  adultFeatures,
  ContentLoadError,
  shortModel,
  useAdultFeatures,
  useContentModeState,
} from "@/components/AdultModePanel";
import { api, Asset, Avatar, ImageOp, Ingredient, Project, StudioJob, Voice, errorText } from "@/lib/api";
import { UpscaleDialog, removeBgLabel, useOpModels } from "@/components/ImageOps";
import { usePoll } from "@/lib/usePoll";
import { useEvents } from "@/components/NotificationsProvider";

/** A remove-background / upscale run started from a Cast picture. */
type OpRun = { job: StudioJob; assetType: string; saved: boolean };
const OP_DONE = ["completed", "saved", "failed"];

type Tab = "characters" | "scenes" | "styles" | "objects";

export default function CastPage() {
  return (
    <AuthGate>
      <CastInner />
    </AuthGate>
  );
}

function CastInner() {
  // AuthGate only shows this page in the browser, so window is there.
  const [linked] = useState(() => new URLSearchParams(window.location.search));
  const [tab, setTab] = useState<Tab>(
    ({ scene: "scenes", style: "styles", object: "objects" } as Record<string, Tab>)[linked.get("filter") ?? ""] ?? "characters"
  );
  const [avatars, setAvatars] = useState<Avatar[]>([]);
  const [ingredients, setIngredients] = useState<Ingredient[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [creating, setCreating] = useState(false);
  const [openId, setOpenId] = useState<number | null>(Number(linked.get("avatar")) || null);
  const [openKind, setOpenKind] = useState<"avatar" | "ingredient">("avatar");
  const [loaded, setLoaded] = useState(false);
  const [query, setQuery] = useState("");

  const toast = useToast();
  const reload = async () => {
    const [av, ing, ps] = await Promise.all([
      api.listAvatars(),
      api.listIngredients(),
      api.listProjects(),
    ]);
    setAvatars(av);
    setIngredients(ing);
    setProjects(ps);
    setLoaded(true);
  };
  useEffect(() => {
    reload();
  }, []);

  const undoDelete = async (kind: "avatar" | "ingredient", id: number, name: string) => {
    try {
      const gone = (await api.castBin()).find((x) => x.kind === kind && x.ref_id === id);
      if (!gone) throw new Error("It was put back or deleted for good already.");
      await api.restoreCast(gone.id);
      toast.success(`${name} is back`);
    } catch (e) {
      toast.error(errorText(e, "Couldn't put it back"));
    }
    await reload().catch(() => undefined);
  };

  // Count how many projects reference each cast member by id+kind so the grid
  // can surface "Used in N" — answers "is this character actually used?" without
  // forcing the user to open each project.
  const usage = (() => {
    const av: Record<number, number> = {};
    const ing: Record<number, number> = {};
    for (const p of projects) {
      const seenAv = new Set<number>();
      const seenIng = new Set<number>();
      for (const m of p.cast_members || []) {
        if (m.member_kind === "avatar" && m.avatar_id != null && !seenAv.has(m.avatar_id)) {
          av[m.avatar_id] = (av[m.avatar_id] || 0) + 1;
          seenAv.add(m.avatar_id);
        }
        if (
          m.member_kind === "ingredient" &&
          m.ingredient_id != null &&
          !seenIng.has(m.ingredient_id)
        ) {
          ing[m.ingredient_id] = (ing[m.ingredient_id] || 0) + 1;
          seenIng.add(m.ingredient_id);
        }
      }
    }
    return { avatar: av, ingredient: ing };
  })();

  const tabIngKind = tab === "scenes" ? "scene" : tab === "styles" ? "style" : "object";

  const q = query.trim().toLowerCase();
  const matches = (haystack: string[]) =>
    !q || haystack.some((s) => s && s.toLowerCase().includes(q));

  return (
    <div className="p-4 sm:p-8 max-w-6xl">
      <PageHeader
        title="Cast"
        actions={
          <button className="btn-primary" onClick={() => setCreating(true)}>
            + New {tab === "characters" ? "character" : tabIngKind}
          </button>
        }
      >
        Characters, scenes, styles and objects you can use again in any project and in the Studio.
      </PageHeader>

      <div className="flex flex-wrap items-center gap-2 mb-6">
        {(["characters", "scenes", "styles", "objects"] as Tab[]).map((t) => (
          <button
            key={t}
            onClick={() => setTab(t)}
            aria-pressed={tab === t}
            className={clsx("chip capitalize", tab === t && "chip-active")}
          >
            {t}
          </button>
        ))}
        <div className="relative w-full lg:ml-auto lg:w-56">
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search…"
            aria-label="Search cast"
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

      {tab === "characters" ? (
        <Grid
          loaded={loaded}
          query={q}
          items={avatars
            .filter((a) => matches([a.name, a.persona, a.brand]))
            .map((a) => ({
              id: a.id,
              kind: "avatar" as const,
              title: a.name,
              sub: a.persona || a.brand || "—",
              heroUrl:
                a.assets.find((x) => x.asset_type === "hero")?.public_token &&
                api.small(api.publicAsset(a.assets.find((x) => x.asset_type === "hero")!.public_token), "m"),
              count: a.assets.length,
              usedInProjects: usage.avatar[a.id] || 0,
            }))}
          onOpen={(id) => {
            setOpenKind("avatar");
            setOpenId(id);
          }}
        />
      ) : (
        <Grid
          loaded={loaded}
          query={q}
          items={ingredients
            .filter((i) =>
              tabIngKind === "object" ? i.kind === "object" || i.kind === "prop" : i.kind === tabIngKind
            )
            .filter((i) => matches([i.name, i.visual_identity, i.kind]))
            .map((i) => ({
              id: i.id,
              kind: "ingredient" as const,
              title: i.name,
              sub: i.visual_identity || i.kind,
              // Same pick as characters: the main picture, else the first image.
              heroUrl: (() => {
                const pic = i.assets.find((x) => x.asset_type === "hero") || i.assets[0];
                return pic?.public_token && api.small(api.publicAsset(pic.public_token), "m");
              })(),
              count: i.assets.length,
              usedInProjects: usage.ingredient[i.id] || 0,
            }))}
          onOpen={(id) => {
            setOpenKind("ingredient");
            setOpenId(id);
          }}
        />
      )}

      {creating && (
        <CreateModal
          kind={tab === "characters" ? "avatar" : "ingredient"}
          ingredientKind={tabIngKind as any}
          onClose={() => setCreating(false)}
          onCreated={async (kind, id) => {
            setCreating(false);
            await reload();
            setOpenKind(kind);
            setOpenId(id);
          }}
        />
      )}

      {openId && (
        <DetailDrawer
          kind={openKind}
          id={openId}
          usedIn={usage[openKind][openId] || 0}
          onClose={() => setOpenId(null)}
          onChange={reload}
          onDeleted={async (name) => {
            const [kind, id] = [openKind, openId];
            setOpenId(null);
            await reload().catch(() => undefined);
            toast.success(`Deleted ${name}. It waits in Settings for 48 hours.`, {
              action: { label: "Undo", onClick: () => undoDelete(kind, id, name) },
            });
          }}
        />
      )}
    </div>
  );
}

function GridSkeleton() {
  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-3" aria-hidden>
      {Array.from({ length: 4 }).map((_, i) => (
        <div key={i} className="card overflow-hidden">
          <div className="aspect-9/16 skeleton" />
          <div className="p-3 space-y-2">
            <div className="h-3 skeleton w-3/4" />
            <div className="h-2 skeleton w-1/2" />
          </div>
        </div>
      ))}
    </div>
  );
}

function Grid({
  items,
  loaded,
  query,
  onOpen,
}: {
  items: { id: number; kind: "avatar" | "ingredient"; title: string; sub: string; heroUrl?: string | null | false; count: number; usedInProjects: number }[];
  loaded: boolean;
  query?: string;
  onOpen: (id: number) => void;
}) {
  if (!loaded) return <GridSkeleton />;
  if (items.length === 0) {
    if (query) {
      return (
        <div className="card p-10 text-center">
          <div className="text-base font-medium mb-1">No matches for “{query}”</div>
          <div className="text-xs text-ink-300">
            Try a different name, or a word from the description.
          </div>
        </div>
      );
    }
    return (
      <div className="card p-10 text-center">
        <div className="text-3xl mb-2">☺</div>
        <div className="text-base font-medium mb-1">Nothing here yet</div>
        <div className="text-xs text-ink-300 max-w-sm mx-auto">
          Add a character, scene, style or object with its pictures once, then use it in
          any project.
        </div>
        <div className="text-xs text-ink-400 mt-3">
          Tap <em>+ New</em> at the top, or load the demo cast from the Dashboard.
        </div>
      </div>
    );
  }
  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-3">
      {items.map((it) => (
        <button
          key={`${it.kind}-${it.id}`}
          onClick={() => onOpen(it.id)}
          className="card overflow-hidden card-hover text-left"
        >
          <div className="aspect-9/16 bg-ink-800 relative">
            {it.heroUrl && (
              <img src={String(it.heroUrl)} alt={it.title} className="w-full h-full object-cover" />
            )}
            <div className="absolute top-2 right-2 chip text-xs py-0.5">
              {it.count} picture{it.count === 1 ? "" : "s"}
            </div>
          </div>
          <div className="p-3">
            <div className="text-sm font-medium truncate">{it.title}</div>
            <div className="text-xs text-ink-300 truncate mt-0.5">{it.sub}</div>
            <div className="text-xs text-ink-400 mt-1">
              {it.usedInProjects > 0
                ? `Used in ${it.usedInProjects} project${it.usedInProjects === 1 ? "" : "s"}`
                : "Not used yet"}
            </div>
          </div>
        </button>
      ))}
    </div>
  );
}

function CreateModal({
  kind,
  ingredientKind,
  onClose,
  onCreated,
}: {
  kind: "avatar" | "ingredient";
  ingredientKind: "object" | "scene" | "style" | "prop";
  onClose: () => void;
  onCreated: (kind: "avatar" | "ingredient", id: number) => void;
}) {
  const [name, setName] = useState("");
  const [persona, setPersona] = useState("");
  const [visual, setVisual] = useState("");
  const [iKind, setIKind] = useState(ingredientKind);
  const [createError, setCreateError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  return (
    <div className="fixed inset-0 z-30 bg-black/60 flex items-center justify-center p-4">
      <div className="card w-full max-w-md max-h-[calc(100dvh-2rem)] overflow-y-auto p-6 space-y-4">
        <div className="text-lg font-semibold">
          New {kind === "avatar" ? "character" : iKind}
        </div>
        <div>
          <label className="label" htmlFor="cast-name">Name</label>
          <input
            id="cast-name"
            className="input"
            value={name}
            onChange={(e) => setName(e.target.value)}
            required
            autoFocus
            placeholder={kind === "avatar" ? "e.g. Naina" : "e.g. Brooklyn rooftop"}
          />
        </div>
        {kind === "avatar" ? (
          <>
            <div>
              <label className="label" htmlFor="cast-persona">Persona</label>
              <input
                id="cast-persona"
                className="input"
                value={persona}
                onChange={(e) => setPersona(e.target.value)}
                placeholder="Cheerful cooking teacher…"
              />
            </div>
            <div>
              <label className="label" htmlFor="cast-look">Look</label>
              <textarea
                id="cast-look"
                className="input min-h-[80px]"
                value={visual}
                onChange={(e) => setVisual(e.target.value)}
                placeholder="Mid-20s, warm brown skin, hoop earrings…"
              />
            </div>
          </>
        ) : (
          <>
            <div>
              <label className="label" htmlFor="cast-kind">Kind</label>
              <select
                id="cast-kind"
                className="input"
                value={iKind}
                onChange={(e) => setIKind(e.target.value as any)}
              >
                <option value="scene">Scene</option>
                <option value="style">Style</option>
                <option value="object">Object</option>
                <option value="prop">Prop</option>
              </select>
            </div>
            <div>
              <label className="label" htmlFor="cast-look">Look</label>
              <textarea
                id="cast-look"
                className="input min-h-[80px]"
                value={visual}
                onChange={(e) => setVisual(e.target.value)}
              />
            </div>
          </>
        )}
        <div className="flex justify-end gap-2 pt-2">
          <button className="btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn-primary"
            disabled={!name.trim() || creating}
            onClick={async () => {
              setCreating(true);
              setCreateError(null);
              try {
                if (kind === "avatar") {
                  const a = await api.createAvatar({ name, persona, visual_identity: visual });
                  onCreated("avatar", a.id);
                } else {
                  const i = await api.createIngredient({
                    name,
                    kind: iKind,
                    visual_identity: visual,
                  });
                  onCreated("ingredient", i.id);
                }
              } catch (e) {
                // e.g. the safety check refused the description (422).
                setCreateError(errorText(e, "Couldn't create it"));
              } finally {
                setCreating(false);
              }
            }}
          >
            {creating ? "Creating…" : "Create"}
          </button>
        </div>
        {createError && (
          <p className="text-xs text-accent" role="alert">
            {createError}
          </p>
        )}
      </div>
    </div>
  );
}

function DetailDrawer({
  kind,
  id,
  usedIn,
  onClose,
  onChange,
  onDeleted,
}: {
  kind: "avatar" | "ingredient";
  id: number;
  /** How many projects it is in. */
  usedIn: number;
  onClose: () => void;
  onChange: () => void;
  onDeleted: (name: string) => void;
}) {
  const [deleting, setDeleting] = useState(false);
  const [entity, setEntity] = useState<Avatar | Ingredient | null>(null);
  const [assetType, setAssetType] = useState(kind === "avatar" ? "hero" : "hero");
  const [rights, setRights] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [voices, setVoices] = useState<Voice[]>([]);
  const [addingFromStudio, setAddingFromStudio] = useState(false);
  const [busyAsset, setBusyAsset] = useState<number | null>(null);
  const toast = useToast();
  // Remove background / upscale on a picture: the results land in Studio
  // (owned by this cast member) and are listed here until the drawer closes.
  const opModels = useOpModels();
  const [upscaling, setUpscaling] = useState<Asset | null>(null);
  const [runs, setRuns] = useState<OpRun[]>([]);
  const running = runs.filter((r) => !OP_DONE.includes(r.job.status));
  // The latest runs, for handlers called from an older render (the toast's
  // action, a poll rerun before React re-renders).
  const runsRef = useRef(runs);
  runsRef.current = runs;
  // Saves under way (each save files a new copy, so never twice), results
  // already announced, and pictures whose operation is being started.
  const savingRef = useRef<Set<number>>(new Set());
  const [savingIds, setSavingIds] = useState<number[]>([]);
  const announcedRef = useRef<Set<number>>(new Set());
  const startingRef = useRef<Set<number>>(new Set());
  const [startingIds, setStartingIds] = useState<number[]>([]);

  const saveBack = async (jobId: number) => {
    const run = runsRef.current.find((r) => r.job.id === jobId);
    if (!run || run.saved || savingRef.current.has(jobId)) return;
    savingRef.current.add(jobId);
    setSavingIds((cur) => [...cur, jobId]);
    const markSaved = (saved: boolean) =>
      setRuns((cur) => cur.map((r) => (r.job.id === jobId ? { ...r, saved } : r)));
    markSaved(true);
    try {
      // Same slot as the picture it was made from; the result is saved full size.
      let asset: Asset;
      try {
        asset = await api.saveStudioJob(jobId, { asset_type: run.assetType });
      } catch (e) {
        markSaved(false);
        throw e;
      }
      // One main picture per cast member: the old one moves to the reference slot.
      let demoted = 0;
      if (run.assetType === "hero" && entity) {
        demoted = await demoteOtherHeroes(kind, entity.assets, asset.id).catch(() => 0);
      }
      toast.success(
        `Saved as ${slotLabel(kind, run.assetType)}` +
          (demoted ? " (the previous main picture moved to the reference slot)" : "")
      );
      await reload();
      onChange();
      picturesChanged();
    } catch (e) {
      toast.error(errorText(e, "Couldn't save it"));
    } finally {
      savingRef.current.delete(jobId);
      setSavingIds((cur) => cur.filter((x) => x !== jobId));
    }
  };
  const saveBackRef = useRef(saveBack);
  saveBackRef.current = saveBack;

  const checkRuns = async () => {
    const ids = runsRef.current.filter((r) => !OP_DONE.includes(r.job.status)).map((r) => r.job.id);
    if (ids.length === 0) return;
    const fresh = await api.studioJobsByIds(ids);
    for (const j of fresh) {
      const was = runsRef.current.find((r) => r.job.id === j.id);
      if (!was || OP_DONE.includes(was.job.status) || !OP_DONE.includes(j.status)) continue;
      // A poll rerun can see the same finish before React re-renders: once.
      if (announcedRef.current.has(j.id)) continue;
      announcedRef.current.add(j.id);
      if (j.status === "failed") {
        toast.error(`${j.label || "It"} failed: ${j.error || "unknown error"}`, { action: { label: "Open in Studio", href: `/studio?job=${j.id}` } });
      } else {
        toast.success(`${j.label || "Result"} is ready`, {
          action: { label: "Save back to this slot", onClick: () => saveBackRef.current(j.id) },
          duration: 10000,
        });
      }
    }
    const next = runsRef.current.map((r) => ({ ...r, job: fresh.find((j) => j.id === r.job.id) || r.job }));
    runsRef.current = next;
    setRuns((cur) => cur.map((r) => ({ ...r, job: fresh.find((j) => j.id === r.job.id) || r.job })));
  };
  const pokeRuns = usePoll(checkRuns, { enabled: running.length > 0, interval: 3000 });
  useEvents({ kind: "studio_job" }, (ev) => {
    if (ev === null || runs.some((r) => r.job.id === ev.entity_id)) pokeRuns();
  });

  const startOp = async (op: ImageOp, a: Asset, job?: StudioJob) => {
    // One start at a time per picture: a double click would queue (and bill) two.
    if (!job && startingRef.current.has(a.id)) return;
    if (!job) {
      startingRef.current.add(a.id);
      setStartingIds((cur) => [...cur, a.id]);
    }
    try {
      const j = job || (await api.runImageOp(op, { assetId: a.id }));
      setRuns((cur) => [{ job: j, assetType: a.asset_type, saved: false }, ...cur]);
      toast.info(op === "remove_background" ? "Removing the background…" : "Upscaling…", {
        action: { label: "Open in Studio", href: `/studio?job=${j.id}` },
      });
    } catch (e) {
      toast.error(errorText(e, op === "remove_background" ? "Couldn't remove the background" : "Couldn't upscale it"));
    } finally {
      if (!job) {
        startingRef.current.delete(a.id);
        setStartingIds((cur) => cur.filter((x) => x !== a.id));
      }
    }
  };

  useEffect(() => {
    if (kind === "avatar") {
      api.voices().then(setVoices).catch(() => setVoices([]));
    }
  }, [kind, id]);

  const reload = async () => {
    if (kind === "avatar") setEntity(await api.getAvatar(id));
    else setEntity(await api.getIngredient(id));
  };
  useEffect(() => {
    reload();
  }, [id]);
  // Pictures added to (or removed from) a ticked character's card: the tick
  // card re-reads what's checked ("Checking new pictures…").
  const picturesChanged = () => {
    if (kind === "avatar") window.dispatchEvent(new Event("content-mode-changed"));
  };

  // Uploads a single file; throws on failure so the Dropzone can flag it red.
  // The Dropzone batches and calls onSettled to trigger a single reload.
  const upload = async (file: File) => {
    if (!rights) throw new Error("Please confirm you have rights first.");
    setError(null);
    if (kind === "avatar") await api.uploadAvatarAsset(id, file, assetType, true);
    else await api.uploadIngredientAsset(id, file, assetType, true);
  };

  const changeSlot = async (a: Asset, next: string) => {
    if (next === a.asset_type || !entity) return;
    setBusyAsset(a.id);
    try {
      await api.updateAsset(a.id, { asset_type: next });
    } catch (e: any) {
      toast.error(errorText(e, "Couldn't change the slot"));
      setBusyAsset(null);
      return;
    }
    // Separate step so a demotion failure isn't reported as a failed slot change.
    try {
      // One main picture per cast member: generation reads the first hero.
      const demoted = next === "hero" ? await demoteOtherHeroes(kind, entity.assets, a.id) : 0;
      toast.success(
        `Now the ${slotLabel(kind, next)}` + (demoted ? " (previous main picture moved to the reference slot)" : "")
      );
    } catch {
      toast.error(
        `Now the ${slotLabel(kind, next)}, but couldn't move the old main picture to the reference slot`
      );
    } finally {
      setBusyAsset(null);
    }
    await reload();
    onChange();
    picturesChanged();
  };

  const removeAsset = async (a: Asset) => {
    if (!window.confirm(`Delete this ${slotLabel(kind, a.asset_type).toLowerCase()} image? Projects that use it lose this picture. This can't be undone.`)) return;
    setBusyAsset(a.id);
    try {
      await api.deleteAsset(a.id);
      toast.success("Image deleted");
    } catch (e: any) {
      toast.error(errorText(e, "Delete failed"));
    } finally {
      setBusyAsset(null);
    }
    await reload();
    onChange();
    picturesChanged();
  };

  if (!entity) return null;

  const what = kind === "avatar" ? "character" : (entity as Ingredient).kind;
  const remove = async () => {
    const lost = usedIn > 0 ? ` ${usedIn === 1 ? "The project" : `The ${usedIn} projects`} with it will be without it.` : "";
    if (
      !window.confirm(
        `Delete ${entity.name} and its pictures?${lost} You can put it back for 48 hours, in Settings under Recently deleted.`
      )
    )
      return;
    setDeleting(true);
    try {
      if (kind === "avatar") await api.deleteAvatar(id);
      else await api.deleteIngredient(id);
      onDeleted(entity.name);
    } catch (e) {
      toast.error(errorText(e, "Couldn't delete it"));
      setDeleting(false);
    }
  };

  return (
    <div className="fixed inset-0 z-30 bg-black/60 flex" onClick={onClose}>
      <div
        className="ml-auto h-full w-full max-w-xl bg-ink-900 border-l border-ink-800 p-6 overflow-y-auto"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between mb-4 gap-3">
          <div className="min-w-0">
            <div className="text-xl font-semibold truncate">{(entity as any).name}</div>
            <div className="text-xs text-ink-400 mt-0.5">
              {kind === "avatar" ? "Character" : `${(entity as Ingredient).kind} ingredient`}
            </div>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <Link
              href={`/projects/new?owner_kind=${kind}&owner_id=${id}`}
              className="btn-ghost text-xs"
              title="Start a new project with this cast member pre-selected"
            >
              New project →
            </Link>
            <button className="btn-ghost" onClick={onClose}>
              Close
            </button>
          </div>
        </div>

        <div className="card p-4 mb-4 space-y-3">
          <label className="block text-xs font-medium text-ink-200">
            <input
              type="checkbox"
              className="mr-2 align-middle"
              checked={rights}
              onChange={(e) => setRights(e.target.checked)}
            />
            I own or have rights to use these {kind === "avatar" ? "avatar" : "ingredient"} assets.
          </label>
          <div>
            <label className="label" htmlFor="cast-asset-type">Kind of picture</label>
            <select
              id="cast-asset-type"
              className="input"
              value={assetType}
              onChange={(e) => setAssetType(e.target.value)}
            >
              {ASSET_SLOTS[kind].map((t) => (
                <option key={t.value} value={t.value}>
                  {t.label}
                </option>
              ))}
            </select>
          </div>
          <Dropzone
            disabled={!rights}
            multiple
            capture
            // One at a time: phone uploads are big and the list shows each file's progress.
            concurrency={1}
            hint={
              rights
                ? "Pick several at once. HEIC (iPhone), PNG, JPEG or WebP up to 50 MB each. EXIF is stripped on upload."
                : "Confirm rights above to enable uploads."
            }
            onUpload={(file) => upload(file)}
            onSettled={(results) => {
              const ok = results.filter((r) => r.ok).length;
              const failed = results.length - ok;
              if (failed === 0) toast.success(ok === 1 ? "Uploaded 1 image" : `Uploaded ${ok} images`);
              else toast.error(`${failed} of ${results.length} uploads failed. See the list for why.`);
              reload();
              onChange();
              picturesChanged();
            }}
          />
          {error && <div className="text-xs text-accent">{error}</div>}
        </div>

        {kind === "avatar" && (
          <CardTextEditor
            avatar={entity as Avatar}
            onSaved={(updated) => {
              setEntity(updated);
              onChange();
            }}
          />
        )}

        {kind === "avatar" && (
          <div className="card p-4 mb-4 space-y-3">
            <div className="label">Voice</div>
            <div className="flex items-center gap-2">
              <select
                className="input flex-1"
                aria-label="Voice"
                value={(entity as Avatar).elevenlabs_voice_id || ""}
                onChange={async (e) => {
                  const next = e.target.value;
                  try {
                    const updated = await api.updateAvatar(id, {
                      elevenlabs_voice_id: next,
                      default_voice_provider: next ? "elevenlabs" : "mock",
                    });
                    setEntity(updated);
                    onChange();
                    if (updated.adult_ok_notice) {
                      // The edit took "Adult content allowed" off: say why.
                      toast.error(updated.adult_ok_notice);
                      window.dispatchEvent(new Event("content-mode-changed"));
                    }
                  } catch (err) {
                    toast.error(errorText(err, "Couldn't change the voice"));
                  }
                }}
              >
                <option value="">— No specific voice (use TTS default) —</option>
                {voices.map((v) => (
                  <option key={v.voice_id} value={v.voice_id}>
                    {v.name} ({v.voice_id.slice(0, 8)}…)
                  </option>
                ))}
                {/* Surface the avatar's currently-bound voice as a tagged
                    option when it isn't in the catalog — covers cloned
                    voices auto-written by a completed voice_clone training
                    job, or voices added in the ElevenLabs UI after page
                    load. Without this the dropdown would silently
                    "reset" to "no voice" because the value doesn't match
                    any option. */}
                {(entity as Avatar).elevenlabs_voice_id &&
                  !voices.find((v) => v.voice_id === (entity as Avatar).elevenlabs_voice_id) && (
                    <option value={(entity as Avatar).elevenlabs_voice_id}>
                      Custom clone ({(entity as Avatar).elevenlabs_voice_id.slice(0, 8)}…)
                    </option>
                  )}
              </select>
              {(() => {
                const cur = voices.find((v) => v.voice_id === (entity as Avatar).elevenlabs_voice_id);
                return <VoiceSampleButton url={cur?.preview_url} name={cur?.name} />;
              })()}
            </div>
            <div className="text-xs text-ink-400">
              {voices.length === 0
                ? "Mock TTS only — set ELEVENLABS_API_KEY to pick a real voice."
                : `${voices.length} voice${voices.length === 1 ? "" : "s"} available from the configured TTS provider.`}
            </div>
          </div>
        )}

        {kind === "avatar" && <AdultOkCard avatarId={id} name={entity.name} />}

        <TrainPanel kind={kind} id={id} assets={(entity as any).assets} />

        <div className="flex items-center justify-between gap-2 mb-2">
          <div className="label mb-0">Images ({entity.assets.length})</div>
          <button className="btn-ghost text-xs" onClick={() => setAddingFromStudio(true)}>
            + Add from Studio
          </button>
        </div>
        <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
          {entity.assets.map((a: Asset) => (
            <div key={a.id} className={clsx("card overflow-hidden", busyAsset === a.id && "opacity-60")}>
              <div className="aspect-square bg-ink-800 relative">
                <img
                  src={api.small(api.publicAsset(a.public_token), "m")}
                  loading="lazy"
                  className={clsx("w-full h-full", a.mime_type === "image/png" ? "object-contain checker" : "object-cover")}
                  alt={slotLabel(kind, a.asset_type)}
                />
                {/* Over the picture: holding it on a phone reaches the full file, not the small copy. */}
                <a
                  href={api.publicAsset(a.public_token)}
                  target="_blank"
                  rel="noreferrer"
                  className="absolute inset-0 focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-accent"
                  aria-label={`Open ${slotLabel(kind, a.asset_type)} image full size`}
                  title="Open full size"
                />
                {a.asset_type === "hero" && (
                  <div className="absolute top-2 left-2 chip text-xs py-0.5">Main</div>
                )}
                <button
                  onClick={() => removeAsset(a)}
                  disabled={busyAsset === a.id}
                  className="absolute top-2 right-2 chip text-xs py-1 bg-ink-900/85 border-ink-700 hover:text-accent"
                  aria-label={`Delete ${slotLabel(kind, a.asset_type)} image`}
                  title="Delete this image"
                >
                  Delete
                </button>
              </div>
              <div className="p-2 space-y-1">
                <select
                  className="input text-xs py-1.5"
                  value={a.asset_type}
                  disabled={busyAsset === a.id}
                  onChange={(e) => changeSlot(a, e.target.value)}
                  aria-label="Image slot"
                >
                  {ASSET_SLOTS[kind].map((t) => (
                    <option key={t.value} value={t.value}>
                      {t.label}
                    </option>
                  ))}
                  {/* Keep legacy/unknown slots visible instead of silently showing another. */}
                  {!ASSET_SLOTS[kind].some((t) => t.value === a.asset_type) && (
                    <option value={a.asset_type}>{a.asset_type}</option>
                  )}
                </select>
                <div className="text-xs text-ink-400">{a.source === "generated" ? "Generated" : "Uploaded"}</div>
                <div className="flex flex-col gap-1 pt-0.5">
                  <button
                    type="button"
                    className="chip text-xs py-1 w-full justify-center text-center"
                    disabled={busyAsset === a.id || startingIds.includes(a.id)}
                    onClick={() => startOp("remove_background", a)}
                    title="Make a copy with the background cut out (transparent PNG). It lands in Studio; this picture stays."
                    aria-label={`${removeBgLabel(opModels)}: ${slotLabel(kind, a.asset_type)} image`}
                  >
                    {removeBgLabel(opModels)}
                  </button>
                  <button
                    type="button"
                    className="chip text-xs py-1 w-full justify-center text-center"
                    disabled={busyAsset === a.id || startingIds.includes(a.id)}
                    onClick={() => setUpscaling(a)}
                    title="Make a larger copy (×2 or ×4). It lands in Studio; this picture stays."
                    aria-label={`Upscale ${slotLabel(kind, a.asset_type)} image`}
                  >
                    Upscale…
                  </button>
                </div>
              </div>
            </div>
          ))}
        </div>

        {runs.length > 0 && (
          <div className="mt-4">
            <div className="label">New versions</div>
            <ul className="space-y-2" aria-label="Background removal and upscale results">
              {runs.map(({ job: j, assetType, saved }) => {
                const done = j.status === "completed" || j.status === "saved";
                return (
                  <li key={j.id} className="card p-2 flex flex-wrap items-center gap-3">
                    <div
                      className={clsx(
                        "w-14 h-14 shrink-0 rounded-sm overflow-hidden bg-ink-800 flex items-center justify-center",
                        done && j.operation === "remove_background" && "checker"
                      )}
                    >
                      {done ? (
                        <img src={api.studioPreview(j.id)} alt={j.label || "Result"} className="w-full h-full object-contain" />
                      ) : (
                        <span className="text-xs text-ink-400">{j.status === "failed" ? "Failed" : "Making…"}</span>
                      )}
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="text-sm truncate">{j.label || j.prompt}</div>
                      <div className="text-xs text-ink-400 truncate">
                        {j.status === "failed"
                          ? j.error || "Failed"
                          : done
                          ? j.result_width && j.result_height
                            ? `${j.result_width} × ${j.result_height} px`
                            : "Ready"
                          : "Working on it…"}
                      </div>
                    </div>
                    {/* On phones the buttons drop to their own row under the text, so they
                        don't squeeze the name and size away or push the drawer sideways. */}
                    <div className="flex flex-wrap justify-end gap-1 w-full sm:w-auto sm:shrink-0">
                      {done && (
                        <button
                          type="button"
                          className="chip text-xs py-1 disabled:opacity-50"
                          disabled={saved || savingIds.includes(j.id)}
                          onClick={() => saveBack(j.id)}
                          title={`Save it to this ${kind === "avatar" ? "character" : "cast member"} as ${slotLabel(kind, assetType)}`}
                        >
                          {savingIds.includes(j.id) ? "Saving…" : saved ? "Saved ✓" : "Save back to this slot"}
                        </button>
                      )}
                      <Link href={`/studio?job=${j.id}`} className="chip text-xs py-1">
                        Open in Studio
                      </Link>
                    </div>
                  </li>
                );
              })}
            </ul>
          </div>
        )}

        {upscaling && (
          <UpscaleDialog
            source={{ assetId: upscaling.id }}
            sourceLabel={`this ${slotLabel(kind, upscaling.asset_type).toLowerCase()} picture`}
            models={opModels.upscale}
            modelsLoaded={opModels.loaded}
            onClose={() => setUpscaling(null)}
            onStarted={(j) => {
              const a = upscaling;
              setUpscaling(null);
              startOp("upscale", a, j);
            }}
          />
        )}

        {addingFromStudio && (
          <AssignDialog
            owner={{ kind, id, name: (entity as Avatar | Ingredient).name }}
            onClose={() => setAddingFromStudio(false)}
            onSaved={async () => {
              setAddingFromStudio(false);
              await reload();
              onChange();
              picturesChanged();
            }}
          />
        )}

        <div className="mt-8 pt-4 border-t border-ink-800">
          <button
            type="button"
            className="btn-ghost text-xs text-ink-300 hover:text-accent disabled:opacity-50"
            onClick={remove}
            disabled={deleting}
          >
            {deleting ? "Deleting…" : `Delete this ${what}…`}
          </button>
        </div>
      </div>
    </div>
  );
}


/**
 * "Adult content allowed" for one Cast character: an adult (18+), fictional
 * or a real adult who consented. Ticking runs the safety check on the card's
 * text (the planner) and the picture check on each picture on it (the
 * picture model, named by the server). While Adult mode is on, the pictures
 * it judged adult skip the content filter that's forced on for Cast pictures
 * (Sogni's safe filter, Runware's content check), however they were made,
 * and follow the filter settings like any other picture. A picture added
 * later is checked automatically (it keeps the filter until it is); one the
 * picture model won't judge keeps the filter and is listed here. "Check new
 * pictures" asks again. Pictures of unticked characters always get it, and
 * so does a prompt that mentions a child. Minors are always refused. Hidden
 * when adult content is turned off for this deployment, and while that is
 * unknown (loading; a failed read shows only a neutral retry).
 */
function AdultOkCard({ avatarId, name }: { avatarId: number; name: string }) {
  const toast = useToast();
  const { mode, failed, reload } = useContentModeState();
  const [busy, setBusy] = useState(false);
  // Why the last tick was refused (the safety check's own words), kept on
  // the card until the next try.
  const [refusal, setRefusal] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const key = String(avatarId);
  const allowed = Boolean(mode && (mode.adult_ok_avatars ?? []).includes(avatarId));
  // Pictures added since are checked on the server: re-read until it's done.
  const checkingAdded = allowed && Boolean(mode && (mode.adult_ok_checking ?? []).includes(avatarId));
  usePoll(reload, { enabled: checkingAdded, interval: 4000 });
  // Shown only once the server says this deployment has adult features:
  // while that is unknown nothing about it appears, so a clean deployment
  // never mentions it. A failed read offers a retry in neutral words.
  // Retry asks every reader on the page again (the card text editor's tick
  // hint too), as the Settings page's retry does, not only this card.
  if (!mode)
    return failed ? (
      <ContentLoadError
        onRetry={() => window.dispatchEvent(new Event("content-mode-changed"))}
        className="card p-4 mb-4"
      />
    ) : null;
  if (adultFeatures(mode) !== true) return null;
  const pictureModel = shortModel(mode.safety_check?.picture_model || "") || "the picture model";
  const planner = shortModel(mode.safety_check?.model || mode.planner) || "the planner";
  // Pictures not checked yet (added since, or the check couldn't run), ones
  // the picture model wouldn't judge (both keep the filter), why a check took
  // the tick off, and a tick that no longer holds (the card changed, or the
  // check is newer).
  const unchecked = mode.adult_ok_unchecked?.[key] ?? 0;
  const declined = allowed ? mode.adult_ok_declined?.[key] ?? [] : [];
  const notice = allowed ? null : mode.adult_ok_notices?.[key] ?? null;
  const stale = !allowed && (mode.adult_ok_stale ?? []).includes(avatarId);

  const recheck = async () => {
    setBusy(true);
    setChecking(true);
    setRefusal(null);
    try {
      const res = await api.setAvatarAdultOk(avatarId, true);
      if (res.notice) toast.info(res.notice);
      else toast.success(`${name}: pictures checked`);
    } catch (err) {
      const why = errorText(err, "Couldn't check the pictures");
      setRefusal(why);
      toast.error(why);
    } finally {
      window.dispatchEvent(new Event("content-mode-changed"));
      setBusy(false);
      setChecking(false);
    }
  };

  const toggle = async (next: boolean) => {
    if (
      next &&
      !window.confirm(
        `Allow adult content with ${name}'s pictures?\n\nConfirm that ${name} is an adult (18 or older), either fictional or a real adult who has consented, and that the pictures you put on ${name}'s card show ${name}. The safety check first reads ${name}'s card (${planner}) and ${pictureModel} looks at each picture on it, and adult content is refused if either shows someone under 18.\n\nWhile Adult mode is on, the pictures judged adult then skip the filter that's forced on for Cast pictures (Sogni's safe filter, Runware's content check), however they were made (uploaded, made in Studio, upscaled or cut out). A picture you add later is checked automatically by ${pictureModel} and keeps the filter until it is, and so does a picture ${pictureModel} won't judge. They follow your Sogni and Runware filter settings, like any other picture. Pictures of characters that aren't ticked always get the filter, and so does a prompt that mentions a child. Prompts involving minors are always refused.`
      )
    )
      return;
    setBusy(true);
    setChecking(next);
    setRefusal(null);
    try {
      const res = await api.setAvatarAdultOk(avatarId, next);
      window.dispatchEvent(new Event("content-mode-changed"));
      toast.success(next ? `${name}: adult content allowed` : `${name}: pictures are always checked`);
      if (next && res.notice) toast.info(res.notice);
    } catch (err) {
      const why = errorText(err, "Couldn't change the setting");
      if (next) setRefusal(why);
      toast.error(why);
    } finally {
      setBusy(false);
      setChecking(false);
    }
  };

  const dismiss = async () => {
    setBusy(true);
    try {
      await api.setAvatarAdultOk(avatarId, false);
      window.dispatchEvent(new Event("content-mode-changed"));
    } catch (err) {
      toast.error(errorText(err, "Couldn't dismiss it"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="card p-4 mb-4 space-y-2">
      <label className="flex items-start gap-2 text-sm">
        <input
          type="checkbox"
          className="mt-1"
          checked={allowed}
          disabled={busy}
          onChange={(e) => toggle(e.target.checked)}
        />
        <span>
          <span className="font-medium">Adult content allowed</span>
          {checking && <span className="ml-2 text-xs text-ink-400">Checking…</span>}
          <span className="block text-xs text-ink-400">
            {name} is an adult (18+), fictional or a real adult who consented. Ticking sends {name}&rsquo;s card
            text to {planner} and each picture on the card to {pictureModel}, which check that nobody is, or looks,
            under 18. While Adult mode is on, the pictures {pictureModel} judged adult skip the filter that&rsquo;s
            forced on for Cast pictures (Sogni&rsquo;s safe filter, Runware&rsquo;s content check), however they
            were made, and follow your filter settings like any other picture. A picture added later is checked by{" "}
            {pictureModel} automatically and keeps the filter until it is. Pictures of characters that aren&rsquo;t
            ticked always get the filter, and so does a prompt that mentions a child.
            {mode.adult ? "" : " Adult mode is off, so this has no effect right now."} Prompts involving minors are
            always refused.
          </span>
        </span>
      </label>
      {allowed && checkingAdded && unchecked > 0 && (
        <p className="text-xs text-ink-300" role="status">
          Checking {unchecked === 1 ? "1 new picture" : `${unchecked} new pictures`} with {pictureModel}… It may wait
          for a render that&rsquo;s running. Until it&rsquo;s done {unchecked === 1 ? "it keeps" : "they keep"} the
          filter.
        </p>
      )}
      {allowed && !checkingAdded && unchecked > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-amber-200" role="status">
          <span>
            {unchecked === 1 ? "1 picture hasn't" : `${unchecked} pictures haven't`} been checked yet (the picture
            check couldn&rsquo;t run or hasn&rsquo;t started, or there were too many at once).{" "}
            {unchecked === 1 ? "It keeps" : "They keep"}{" "}
            the filter until {unchecked === 1 ? "it's" : "they're"} checked.
          </span>
          <button type="button" className="btn-ghost text-xs" disabled={busy} onClick={recheck}>
            Check new pictures
          </button>
        </div>
      )}
      {declined.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-amber-200" role="status">
          <span>
            {`${pictureModel} wouldn't judge ${declined.length === 1 ? "1 picture" : `${declined.length} pictures`}; ${
              declined.length === 1 ? "it keeps" : "they keep"
            } the filter: ${declined.map((d) => d.name).join(", ")}.`}
          </span>
          {!(unchecked > 0 && !checkingAdded) && (
            <button type="button" className="btn-ghost text-xs" disabled={busy} onClick={recheck}>
              Check new pictures
            </button>
          )}
        </div>
      )}
      {notice && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-amber-200" role="status">
          <span>
            {notice}{" "}
            {/remembered/i.test(notice) && (
              <Link href="/settings#adult" className="underline">
                Open Safety check memory
              </Link>
            )}
          </span>
          <button type="button" className="btn-ghost text-xs" disabled={busy} onClick={dismiss}>
            Dismiss
          </button>
        </div>
      )}
      {stale && (
        <p className="text-xs text-amber-200" role="status">
          This tick no longer applies: the card changed, a picture on it was found to show someone under 18, or it
          was ticked before the current safety check. Tick it again to check the card and its pictures.
        </p>
      )}
      {refusal && (
        <p className="text-xs text-amber-200" role="status">
          {refusal}{" "}
          {/remembered/i.test(refusal) && (
            <Link href="/settings#adult" className="underline">
              Open Safety check memory
            </Link>
          )}
        </p>
      )}
    </div>
  );
}

/**
 * The card's own text (name, description, persona, look). The safety check
 * reads it before a tick, and again when a ticked card is edited, so the
 * owner can reword a card the check misread instead of making it again.
 */
function CardTextEditor({ avatar, onSaved }: { avatar: Avatar; onSaved: (a: Avatar) => void }) {
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  // Adult content on this deployment (null while unknown: no tick hint).
  const features = useAdultFeatures();
  const [draft, setDraft] = useState({
    name: avatar.name,
    description: avatar.description,
    persona: avatar.persona,
    visual_identity: avatar.visual_identity,
  });
  useEffect(() => {
    if (!open)
      setDraft({
        name: avatar.name,
        description: avatar.description,
        persona: avatar.persona,
        visual_identity: avatar.visual_identity,
      });
  }, [avatar, open]);

  const save = async () => {
    if (!draft.name.trim()) {
      toast.error("The name can't be empty");
      return;
    }
    setBusy(true);
    try {
      const updated = await api.updateAvatar(avatar.id, draft);
      onSaved(updated);
      setOpen(false);
      if (updated.adult_ok_notice) {
        toast.error(updated.adult_ok_notice);
      } else {
        toast.success("Card saved");
      }
      window.dispatchEvent(new Event("content-mode-changed"));
    } catch (err) {
      toast.error(errorText(err, "Couldn't save the card"));
    } finally {
      setBusy(false);
    }
  };

  if (!open) {
    return (
      <div className="card p-4 mb-4 flex items-start justify-between gap-3">
        <div className="min-w-0 text-xs text-ink-400">
          <div className="label mb-1">Card</div>
          <div className="line-clamp-2">{avatar.description || "No description yet."}</div>
        </div>
        <button type="button" className="btn-ghost text-xs shrink-0" onClick={() => setOpen(true)}>
          Edit card
        </button>
      </div>
    );
  }
  const field = (key: keyof typeof draft, label: string, rows: number) => (
    <div>
      <label className="label" htmlFor={`card-${key}`}>
        {label}
      </label>
      {rows === 1 ? (
        <input
          id={`card-${key}`}
          className="input"
          value={draft[key]}
          onChange={(e) => setDraft({ ...draft, [key]: e.target.value })}
        />
      ) : (
        <textarea
          id={`card-${key}`}
          className="input"
          rows={rows}
          value={draft[key]}
          onChange={(e) => setDraft({ ...draft, [key]: e.target.value })}
        />
      )}
    </div>
  );
  return (
    <div className="card p-4 mb-4 space-y-3">
      <div className="label mb-0">Card</div>
      {field("name", "Name", 1)}
      {field("visual_identity", "Look", 2)}
      {field("persona", "Persona", 2)}
      {field("description", "Description", 3)}
      {features === true && (
        <p className="text-xs text-ink-400">
          If this character is ticked &ldquo;Adult content allowed&rdquo;, the safety check reads the new text when
          you save. The tick comes off if it reads as someone under 18.
        </p>
      )}
      <div className="flex gap-2">
        <button type="button" className="btn-primary text-xs" disabled={busy} onClick={save}>
          {busy ? "Saving…" : "Save card"}
        </button>
        <button type="button" className="btn-ghost text-xs" disabled={busy} onClick={() => setOpen(false)}>
          Cancel
        </button>
      </div>
    </div>
  );
}
