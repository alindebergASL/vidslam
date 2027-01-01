"use client";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import clsx from "clsx";
import { AuthGate } from "@/components/AuthGate";
import { Dropzone } from "@/components/Dropzone";
import { slotLabel } from "@/components/AssignDialog";
import { AssignResultsDialog, OldGuesses } from "@/components/StudioAssign";
import { useToast } from "@/components/Toaster";
import { EnhanceButton } from "@/components/EnhanceButton";
import { AutoTextarea } from "@/components/AutoTextarea";
import { PresetsMenu } from "@/components/PresetsMenu";
import { StudioViewer, ViewerItem, downloadAsItems, downloadItem, downloadTitle, mayBeTransparent } from "@/components/StudioViewer";
import {
  OpModels,
  UpscaleDialog,
  modelPrice,
  priceFromText,
  priceWord,
  removeBgLabel,
  sourceChipText,
  useOpModels,
  usd,
  withKnownPrice,
} from "@/components/ImageOps";
import { TileMenu, TileMenuItem } from "@/components/TileMenu";
import { UseInProjectDialog } from "@/components/UseInProjectDialog";
import { FrameFromVideoDialog, UploadVideoDialog } from "@/components/FrameFromVideo";
import { DropPhotos, UploadPhotosDialog } from "@/components/UploadPhotos";
import {
  NOBODY,
  OwnerOptions,
  assetOwner,
  assetsOwner,
  jobFor,
  ownerName,
  parseOwner,
} from "@/components/StudioOwner";
import { FolderBar, MoveDialog, useStudioFolders } from "@/components/StudioFolders";
import { changeModels, ChangePictureDialog } from "@/components/ChangePicture";
import { NameDialog } from "@/components/StudioName";
import { ContinueClipDialog, clipPriceText, soundPriced } from "@/components/ContinueClipDialog";
import { JoinClipsDialog } from "@/components/JoinClipsDialog";
import {
  CharacterSheetDialog,
  ModelOption,
  ModelOptions,
  ModelPickerDialog,
  costText,
  editorFor,
  editorPriceText,
  jobPictures,
  liveReferenceIds,
  pictureIntent,
  ranOnText,
  sheetSlot,
  studioStatusLabel,
} from "@/components/StudioLibrary";
import {
  api,
  ApiError,
  errorText,
  Asset,
  Avatar,
  FrameAt,
  ImageOp,
  ImageOpSource,
  JOIN_MAX_CLIPS,
  Ingredient,
  PromptPreset,
  StudioAspect,
  StudioFolder,
  StudioJob,
  StudioJobsQuery,
  StudioAssigned,
  StudioMoved,
  VideoModelOption,
} from "@/lib/api";
import { byDay } from "@/lib/days";
import {
  byName,
  GROUPS,
  namedFirst,
  ownKeys,
  recall,
  remember,
  remembered,
  SORTS,
  stackKey,
  stacks,
  type GroupBy,
  type SortBy,
  type TileSize,
} from "@/lib/studioLayout";
import { readSpot, START, type CastKind, type StudioPlace, type StudioView } from "@/lib/studioPlace";
import { usePoll } from "@/lib/usePoll";
import { useActivity, useEvents } from "@/components/NotificationsProvider";

const ASPECTS: { id: StudioAspect; label: string }[] = [
  { id: "", label: "Auto" },
  { id: "9:16", label: "9:16" },
  { id: "16:9", label: "16:9" },
  { id: "1:1", label: "1:1" },
];

/** What Remix or a preset loads into the prompt bar. `nonce` makes a repeat apply. */
type PromptLoad = {
  nonce: number;
  outputKind: "image" | "video_clip";
  prompt: string;
  negative_prompt: string;
  model: string;
  aspect_ratio: StudioAspect;
  duration_seconds?: number;
  /** A clip's sound; left out = keep the bar's choice. */
  audio?: boolean;
  /** Who it is for; left out = from the pictures. */
  owner?: string;
};

function asAspect(v: string | undefined | null): StudioAspect {
  return v === "9:16" || v === "16:9" || v === "1:1" ? v : "";
}

/** Clip lengths the Studio bar offers. */
const CLIP_SECONDS = [5, 8, 10, 15, 20, 30] as const;

/** Snap any duration (the API allows 1-60s) to the nearest offered clip length, so the select shows what gets billed. */
function snapClipSeconds(d: number): number {
  return CLIP_SECONDS.reduce<number>((a, b) => (Math.abs(b - d) < Math.abs(a - d) ? b : a), CLIP_SECONDS[0]);
}

/** Placeholder rows for every job a create request made, so all show as pending tiles. */
function batchPlaceholders(first: StudioJob): StudioJob[] {
  const ids = first.batch_ids && first.batch_ids.length > 0 ? first.batch_ids : [first.id];
  const all = ids.includes(first.id) ? ids : [first.id, ...ids];
  // Siblings share the first job's status (the backend creates the whole batch as "pending").
  return all.map((id) => (id === first.id ? first : { ...first, id, batch_ids: [] }));
}

const FINISHED = ["completed", "saved"];
const TERMINAL = ["completed", "failed", "saved"];
/** How often in-flight jobs are checked (one batched request). */
const POLL_MS = 3000;
/** Most ids one batched check may carry (the backend's limit). */
const POLL_MAX_IDS = 200;

/** The picture a clip starts from ("Animate this"). `owner`: who it is for, when known. */
type FirstFrame = { kind: "job" | "asset"; id: number; thumbUrl: string; label: string; owner?: string };

/** Ids of the jobs in `rows` that are still running. */
function runningIds(rows: StudioJob[]): number[] {
  return rows.filter((j) => !TERMINAL.includes(j.status)).map((j) => j.id);
}

/** The cancel / delete note for a job that is still running. */
function chargeNote(job: StudioJob): string {
  if (job.status === "pending") return "It hasn't started, so nothing is charged.";
  const c = job.cost_usd;
  const about = c && c > 0 ? ` (about $${c >= 0.01 ? c.toFixed(2) : c.toFixed(3)})` : "";
  return `The provider may still finish and charge for it${about}.`;
}

/** "1 reference picture was deleted, so it's left out". */
function missingRefsText(n: number): string {
  return n === 1
    ? "1 reference picture was deleted, so it's left out"
    : `${n} reference pictures were deleted, so they're left out`;
}

/** Who a result is for, for its tile. */
function forWhom(job: StudioJob, avatars: Avatar[], ingredients: Ingredient[]): string {
  const name = ownerName(jobFor(job), avatars, ingredients);
  return name ? `For ${name}` : "Not assigned";
}

/** What the page lists: Studio results (all, or one kind; filtered on the server), or the pictures in Cast. */
const VIEWS: { id: StudioView; label: string }[] = [
  { id: "all", label: "All" },
  { id: "images", label: "Images" },
  { id: "clips", label: "Clips" },
  { id: "failed", label: "Failed" },
  { id: "cast", label: "Cast pictures" },
];

const CAST_KINDS: { id: CastKind; label: string }[] = [
  { id: "all", label: "Everyone" },
  { id: "characters", label: "Characters" },
  { id: "scenes", label: "Scenes" },
  { id: "uploads", label: "Uploads" },
];

const PAGE_SIZE = 50;
const LIST_MAX = 200;
/** How many of the results made in this visit stay on top when the order isn't newest first. */
const TOP_MAX = 20;


export default function StudioPage() {
  return (
    <AuthGate>
      <Studio />
    </AuthGate>
  );
}

type Tile = {
  key: string;
  kind: "asset" | "job";
  imageUrl?: string;
  videoUrl?: string;
  label: string;
  sub: string;
  status?: string;
  selectable?: boolean;
  assetId?: number;
  jobId?: number;
  job?: StudioJob;
  /** A result that is kept with someone. */
  assigned?: boolean;
  asset?: Asset;
};

function Studio() {
  const router = useRouter();
  // The result a link opens (?job=12, from Cast or a notification), 0 = none.
  const linked = Number(useSearchParams()?.get("job")) || 0;
  // Back where they were last time on this device; a link starts from everything, newest first.
  // (AuthGate shows this page in the browser only, so the first render can read it.)
  const [spot] = useState(() => (linked ? START : readSpot(recall("studio.place"))));
  const [view, setView] = useState<StudioView>(spot.view);
  const [castKind, setCastKind] = useState<CastKind>(spot.castKind);
  const showResults = view !== "cast";
  const [avatars, setAvatars] = useState<Avatar[]>([]);
  const [ingredients, setIngredients] = useState<Ingredient[]>([]);
  const [jobs, setJobs] = useState<StudioJob[]>([]);
  const [selectedRefs, setSelectedRefs] = useState<number[]>([]);
  const [pendingJobIds, setPendingJobIds] = useState<number[]>([]);
  const [assigning, setAssigning] = useState<{ jobs: StudioJob[]; preset?: { owner: string; slot: string } } | null>(null);
  const [load, setLoad] = useState<PromptLoad | null>(null);
  const [imageModels, setImageModels] = useState<ModelOption[]>([]);
  const [imageModelsLoaded, setImageModelsLoaded] = useState(false);
  const [imageModelsFailed, setImageModelsFailed] = useState(false);
  const [videoModels, setVideoModels] = useState<VideoModelOption[]>([]);
  // "Animate this": the picture the next clip starts from.
  const [firstFrame, setFirstFrame] = useState<FirstFrame | null>(null);
  // "Use in project…": the finished clip being placed in a shot.
  const [placing, setPlacing] = useState<StudioJob | null>(null);
  // Library: search, chips, owner filter and paging.
  const [search, setSearch] = useState(() => (linked ? "" : recall("studio.search", true) || ""));
  const [q, setQ] = useState(() => search.trim());
  const [favorites, setFavorites] = useState(spot.favorites);
  const [ownerFilter, setOwnerFilter] = useState(spot.owner);
  // The open folder: new work goes in it.
  const [place, setPlace] = useState<StudioPlace>(spot.place);
  const folderId = typeof place === "number" ? place : null;
  const [moving, setMoving] = useState<number[] | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  // How the results are laid out; kept on this device.
  const [tileSize, setTileSize] = useState<TileSize>("large");
  const [groupBy, setGroupBy] = useState<GroupBy>("day");
  const [sort, setSort] = useState<SortBy>(() =>
    linked ? "newest" : remembered<SortBy>("studio.sort", SORTS.map((s) => s.id), "newest")
  );
  useEffect(() => {
    setTileSize(remembered<TileSize>("studio.tiles", ["large", "small"], "large"));
    setGroupBy(remembered<GroupBy>("studio.group", GROUPS.map((g) => g.id), "day"));
  }, []);
  // Only what changed since it was opened: a link leaves the place as it was.
  const here = JSON.stringify({ view, castKind, favorites, owner: ownerFilter, place });
  const kept = useRef({ here, q });
  useEffect(() => {
    if (here !== kept.current.here) remember("studio.place", here);
    if (q !== kept.current.q) remember("studio.search", q, true);
    kept.current = { here, q };
  }, [here, q]);
  // The header's height, for what sticks below it (the select bar).
  const headRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const el = headRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const root = document.documentElement;
    const ro = new ResizeObserver(() => root.style.setProperty("--studio-head-h", `${el.offsetHeight}px`));
    ro.observe(el);
    return () => {
      ro.disconnect();
      root.style.removeProperty("--studio-head-h");
    };
  }, []);
  // The stacks of versions that are open (by their heading and what was asked for,
  // so one stays open when a new version lands in it).
  const [openStacks, setOpenStacks] = useState<string[]>([]);
  // Multi-select.
  const [selectMode, setSelectMode] = useState(false);
  const [checked, setChecked] = useState<number[]>([]);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [retrying, setRetrying] = useState<StudioJob | null>(null);
  // Join clips: the dialog's clips (in the order picked), and the new clip to
  // open in the viewer once it's ready.
  const [joining, setJoining] = useState<{ clips: StudioJob[]; skipped: number } | null>(null);
  const [openWhenReady, setOpenWhenReady] = useState<number | null>(null);
  // Picture operations: the models offered (with prices) and the Upscale dialog.
  const opModels = useOpModels();
  // Server estimates for running an upscale again on its own source
  // (job id → USD, null when it couldn't be priced).
  const [upscaleEstimates, setUpscaleEstimates] = useState<Record<number, number | null>>({});
  const asked = useRef(new Set<number>());
  useEffect(() => {
    for (const j of jobs) {
      if (j.operation !== "upscale" || !j.provider_model || asked.current.has(j.id)) continue;
      const source: ImageOpSource | null = j.source_job_id
        ? { jobId: j.source_job_id }
        : j.source_asset_id
        ? { assetId: j.source_asset_id }
        : null;
      if (!source) continue;
      asked.current.add(j.id);
      api
        .imageOpEstimate("upscale", { model: j.provider_model, factor: j.options?.factor || 2, source })
        .then((e) => setUpscaleEstimates((cur) => ({ ...cur, [j.id]: e.free ? 0 : e.cost_usd })))
        .catch(() => setUpscaleEstimates((cur) => ({ ...cur, [j.id]: null })));
    }
  }, [jobs]);
  // "Try another model" on an upscale: each offered model's price for this
  // job's source and factor (model id → USD, null when it couldn't be
  // priced). The catalog price is for a 1 MP source, so a model shows no
  // price until its estimate has arrived.
  const [pickerEstimates, setPickerEstimates] = useState<Record<string, number | null>>({});
  useEffect(() => {
    setPickerEstimates({});
    const j = retrying;
    if (!j || j.operation !== "upscale") return;
    const source: ImageOpSource | null = j.source_job_id
      ? { jobId: j.source_job_id }
      : j.source_asset_id
      ? { assetId: j.source_asset_id }
      : null;
    if (!source) return;
    let alive = true;
    for (const m of opModels.upscale) {
      api
        .imageOpEstimate("upscale", { model: m.id, factor: j.options?.factor || 2, source })
        .then((e) => alive && setPickerEstimates((cur) => ({ ...cur, [m.id]: e.too_large ? null : e.free ? 0 : e.cost_usd })))
        .catch(() => alive && setPickerEstimates((cur) => ({ ...cur, [m.id]: null })));
    }
    return () => {
      alive = false;
    };
  }, [retrying, opModels.upscale]);
  const [upscaling, setUpscaling] = useState<{ source: ImageOpSource; label: string } | null>(null);
  // The last character sheet made here, for "Select this sheet".
  const [lastSheet, setLastSheet] = useState<{ avatarId: number; ids: number[] } | null>(null);
  const toast = useToast();

  // Looking at Cast pictures leaves the results as they were.
  const kind = view === "cast" ? "all" : view;
  const query = useMemo<StudioJobsQuery>(() => {
    const out: StudioJobsQuery = {};
    if (q) out.q = q;
    if (favorites) out.favorite = true;
    if (kind === "images") out.output_kind = "image";
    if (kind === "clips") out.output_kind = "video_clip";
    if (kind === "failed") out.status = "failed";
    const [ok, oid] = ownerFilter.split(":");
    if (ownerFilter === NOBODY) {
      out.for_kind = "none";
    } else if ((ok === "avatar" || ok === "ingredient") && Number(oid)) {
      out.for_kind = ok;
      out.for_id = Number(oid);
    }
    if (place === "unsorted") out.unsorted = true;
    else if (place === "bin") out.binned = true;
    else if (place !== "all") out.folder_id = place;
    return out;
  }, [q, favorites, kind, ownerFilter, place]);
  const filtersActive = Object.keys(query).length > 0;
  const queryRef = useRef(query);
  queryRef.current = query;
  const sortRef = useRef(sort);
  sortRef.current = sort;
  // Only the newest list request may write the list (typing fires several).
  const listSeq = useRef(0);

  const { data: folders, refresh: refreshFolders } = useStudioFolders(
    useMemo(() => jobs.map((j) => `${j.id}:${j.folder_id ?? ""}:${jobFor(j)}:${j.status === "failed"}:${Boolean(j.binned_at)}`).join(), [jobs])
  );
  // The open folder was deleted (elsewhere).
  useEffect(() => {
    if (folders && folderId !== null && !folders.folders.some((f) => f.id === folderId)) setPlace("all");
  }, [folders, folderId]);
  // Who the filter is for was deleted from Cast (elsewhere, or since the last visit).
  const [castLoaded, setCastLoaded] = useState(false);
  useEffect(() => {
    if (castLoaded && ownerFilter && ownerFilter !== NOBODY && ownerName(ownerFilter, avatars, ingredients) === null) setOwnerFilter("");
  }, [castLoaded, ownerFilter, avatars, ingredients]);

  const jobsRef = useRef(jobs);
  jobsRef.current = jobs;
  // The newest copy of every job the batched check saw, including jobs not
  // in the list right now (another filter or page): merged in when a list
  // load brings them back, so a load never shows an older state.
  const latest = useRef(new Map<number, StudioJob>());
  const newest = (j: StudioJob): StudioJob => {
    const l = latest.current.get(j.id);
    return l && (l.updated_at || "") > (j.updated_at || "") ? { ...j, ...l } : j;
  };
  // Every job a list load shows still running is checked until it finishes.
  const trackRunning = (rows: StudioJob[]) => {
    const ids = runningIds(rows);
    if (ids.length > 0) setPendingJobIds((prev) => Array.from(new Set([...prev, ...ids])));
  };
  // fresh: the first page (new filters). Otherwise (a reload after an
  // action) as many as are loaded, so "Load more" pages don't disappear
  // under the viewer or the user's scroll position.
  // "Load more" pages on from the last result the list itself loaded (the
  // oldest, when the newest come first). A job fetched on its own (an
  // original opened from "from #12", or a ?job= link) is older than the
  // loaded pages and would skip the rest.
  const lastListed = useRef<number | null>(null);
  // In another order what is new since the list was opened (made here, or a
  // join the server started) would land far down, or on a page that isn't
  // loaded: it stays on top until the filters or the order change.
  const madeHere = useRef<number[]>([]);
  const onTop = (ids: number[]) => {
    madeHere.current = Array.from(new Set([...ids, ...madeHere.current])).slice(0, TOP_MAX);
  };
  const newestThen = useRef<number | null>(null); // the newest one when it was opened
  // The filters or the order changed and that list isn't here yet: whichever load comes first starts it.
  const listOwed = useRef(true);
  const inOrder = (after: number | undefined): StudioJobsQuery =>
    sortRef.current === "newest"
      ? { before_id: after }
      : { sort: sortRef.current, after_id: after, top: madeHere.current.join() };
  const listing = useRef<Promise<void>>(Promise.resolve());
  const loadJobs = (fresh = false) => (listing.current = listJobs(fresh));
  const listJobs = async (changed: boolean) => {
    const seq = ++listSeq.current;
    if (changed) {
      madeHere.current = [];
      listOwed.current = true;
    }
    const fresh = listOwed.current;
    if (sortRef.current !== "newest") {
      const recent = api.listStudioJobs({ ...queryRef.current, limit: fresh ? 1 : TOP_MAX });
      recent.catch(() => undefined); // awaited below, unless the list fails first
      if (!fresh) {
        const ids = (await recent).map((j) => j.id);
        if (seq !== listSeq.current) return;
        const then = newestThen.current;
        if (then !== null) onTop(ids.filter((id) => id > then));
      }
      // As many as are loaded, in as many requests as that takes.
      const want = fresh ? PAGE_SIZE : Math.max(PAGE_SIZE, jobsRef.current.length);
      const listed: StudioJob[] = [];
      let left = true;
      while (left && listed.length < want) {
        const limit = Math.min(LIST_MAX, want - listed.length);
        const page = await api.listStudioJobs({ ...queryRef.current, ...inOrder(listed[listed.length - 1]?.id), limit });
        if (seq !== listSeq.current) return;
        listed.push(...page.map(newest));
        left = page.length === limit;
      }
      if (fresh) {
        const [first] = await recent;
        if (seq !== listSeq.current) return;
        newestThen.current = first?.id ?? 0;
      }
      listOwed.current = false;
      lastListed.current = listed.length > 0 ? listed[listed.length - 1].id : null;
      setJobs(listed);
      setHasMore(left);
      trackRunning(listed);
      return;
    }
    // Down to the oldest one loaded before (at least one page), so a reload
    // never makes the list longer than what was added on top.
    const until = fresh ? null : lastListed.current;
    const limit = until === null ? PAGE_SIZE : Math.min(LIST_MAX, Math.max(PAGE_SIZE, jobsRef.current.length + 10));
    let rows: StudioJob[] = [];
    let more = true;
    while (more && (rows.length < PAGE_SIZE || (until !== null && rows[rows.length - 1].id > until))) {
      const page = await api.listStudioJobs({ ...queryRef.current, limit, before_id: rows[rows.length - 1]?.id });
      if (seq !== listSeq.current) return;
      rows.push(...page.map(newest)); // newest first
      more = page.length === limit;
    }
    const kept = rows.filter((j, n) => n < PAGE_SIZE || (until !== null && j.id >= until));
    more = more || kept.length < rows.length;
    rows = kept;
    listOwed.current = false;
    lastListed.current = rows.length > 0 ? rows[rows.length - 1].id : null;
    setJobs(rows);
    setHasMore(more);
    trackRunning(rows);
  };

  const loadMore = async () => {
    const last = lastListed.current;
    if (last === null) return;
    setLoadingMore(true);
    try {
      // What is shown is still the list before: "more" of that isn't what was asked for.
      if (listOwed.current) return await loadJobs();
      const seq = listSeq.current;
      const page = (await api.listStudioJobs({ ...queryRef.current, ...inOrder(last), limit: PAGE_SIZE })).map(newest);
      if (seq !== listSeq.current) return;
      if (page.length > 0) lastListed.current = page[page.length - 1].id;
      setJobs((cur) => [...cur, ...page.filter((p) => !cur.some((c) => c.id === p.id))]);
      setHasMore(page.length === PAGE_SIZE);
      trackRunning(page);
    } catch (e: any) {
      toast.error(errorText(e, "Couldn't load more results"));
    } finally {
      setLoadingMore(false);
    }
  };

  // Remix: put a finished result's settings back into the prompt bar.
  const remix = (job: StudioJob) => {
    const missing = new Set(job.missing_reference_ids || []);
    setSelectedRefs((job.reference_asset_ids || []).filter((id) => !missing.has(id)));
    if (missing.size > 0) toast.info(missingRefsText(missing.size), { duration: 5000 });
    // A clip that started from a picture starts from it again.
    if (job.output_kind === "video_clip" && job.first_frame_job_id) {
      setFirstFrame({
        kind: "job",
        id: job.first_frame_job_id,
        thumbUrl: api.studioPreview(job.first_frame_job_id),
        label: `Studio #${job.first_frame_job_id}`,
        owner: jobFor(job),
      });
    } else if (job.output_kind === "video_clip" && job.first_frame_asset_id) {
      const a = assetById.get(job.first_frame_asset_id);
      if (a) {
        setFirstFrame({
          kind: "asset",
          id: a.id,
          thumbUrl: api.publicAsset(a.public_token),
          label: `Cast #${a.id}`,
          owner: assetOwner(a),
        });
      } else {
        setFirstFrame(null);
        toast.info("The picture this clip started from was deleted, so it's left out", { duration: 5000 });
      }
    } else {
      setFirstFrame(null);
    }
    setLoad({
      nonce: Date.now(),
      outputKind: job.output_kind,
      prompt: job.prompt,
      negative_prompt: job.negative_prompt || "",
      model: job.provider_model || "",
      aspect_ratio: asAspect(job.aspect_ratio),
      duration_seconds: job.output_kind === "video_clip" ? job.duration_seconds : undefined,
      audio: job.output_kind === "video_clip" ? job.audio !== false : undefined,
      owner: jobFor(job),
    });
  };

  // "Animate this": a clip that starts from this picture, with its prompt
  // as a starting point.
  const animate = (item: { job?: StudioJob; asset?: Asset; assetId?: number; label: string }) => {
    if (item.job) {
      const j = item.job;
      setFirstFrame({
        kind: "job",
        id: j.id,
        thumbUrl: api.studioPreview(j.id),
        label: `Studio #${j.id}`,
        owner: jobFor(j),
      });
    } else if (item.asset || item.assetId) {
      const a = item.asset || assetById.get(item.assetId!);
      if (!a) return;
      setFirstFrame({
        kind: "asset",
        id: a.id,
        thumbUrl: api.publicAsset(a.public_token),
        label: item.label,
        owner: assetOwner(a),
      });
    } else {
      return;
    }
    setLoad({
      nonce: Date.now(),
      outputKind: "video_clip",
      prompt: item.job?.prompt || "",
      negative_prompt: item.job?.negative_prompt || "",
      model: "",
      aspect_ratio: asAspect(item.job?.aspect_ratio),
    });
  };

  const reload = async () => {
    const [av, ing] = await Promise.all([
      api.listAvatars(),
      api.listIngredients(),
      loadJobs(),
      refreshFolders().catch(() => undefined),
    ]);
    setAvatars(av);
    setIngredients(ing);
    setCastLoaded(true);
  };

  useEffect(() => {
    reload();
    api
      .imageModels()
      .then((ms) => setImageModels(ms.map(withKnownPrice)))
      .catch(() => {
        setImageModels([]);
        setImageModelsFailed(true);
      })
      .finally(() => setImageModelsLoaded(true));
    api.videoModels().then((ms) => setVideoModels(ms.map(withKnownPrice))).catch(() => setVideoModels([]));
  }, []);

  // A link to one result (also one followed while this page is open): open it.
  useEffect(() => {
    if (linked > 0) {
      // As when the page opens with one: from everything, and the place that is remembered stays.
      kept.current = { here: JSON.stringify(START), q: "" };
      setView(START.view);
      setCastKind(START.castKind);
      setFavorites(START.favorites);
      setOwnerFilter(START.owner);
      setPlace(START.place);
      setSearch("");
      setQ("");
      setSort("newest");
      api
        .getStudioJob(linked)
        .then(async (j) => {
          await listing.current.catch(() => undefined); // the list would replace it
          setJobs((cur) => (cur.some((x) => x.id === j.id) ? cur : [j, ...cur]));
          if (!TERMINAL.includes(j.status)) setPendingJobIds((cur) => Array.from(new Set([...cur, j.id])));
          // A finished one opens in the viewer; a running one is the newest tile at the top.
          if (FINISHED.includes(j.status)) setViewKey(`job-${j.id}`);
        })
        .catch(() => toast.info("That result was deleted"));
    }
  }, [linked]);

  // Debounce the search box.
  useEffect(() => {
    const t = setTimeout(() => setQ(search.trim()), 300);
    return () => clearTimeout(t);
  }, [search]);

  // New filters: fresh first page, and nothing stays selected.
  const firstQuery = useRef(true);
  useEffect(() => {
    if (firstQuery.current) {
      firstQuery.current = false;
      return;
    }
    setChecked([]);
    loadJobs(true).catch((e: any) => toast.error(errorText(e, "Couldn't load results")));
  }, [query, sort]);

  // Check every in-flight job in one request every few seconds while any
  // is running, paused while the tab is hidden (and once more on coming
  // back). A finished job, or one that is gone (deleted), stops being
  // checked; an error keeps them all for the next tick.
  const pendingRef = useRef(pendingJobIds);
  pendingRef.current = pendingJobIds;
  const pollBusy = useRef(false);
  const pollNow = async () => {
    const ids = pendingRef.current.slice(0, POLL_MAX_IDS);
    if (ids.length === 0 || pollBusy.current) return;
    if (typeof document !== "undefined" && document.hidden) return;
    pollBusy.current = true;
    try {
      const fresh = await api.studioJobsByIds(ids);
      const seen = new Map(fresh.map((j) => [j.id, j]));
      for (const j of fresh) latest.current.set(j.id, j);
      const done = new Set(ids.filter((id) => !seen.has(id) || TERMINAL.includes(seen.get(id)!.status)));
      // A continuation this session watched finish was joined with its
      // original on the server: a list load (with the current filters and
      // order) brings the new join in, and tracks it while it runs.
      const joined = fresh.filter(
        (j) => done.has(j.id) && j.options?.join_job_id && !jobsRef.current.some((x) => x.id === j.options!.join_job_id)
      );
      if (joined.length > 0) loadJobs().catch(() => undefined);
      if (fresh.length > 0) setJobs((cur) => cur.map((j) => (seen.has(j.id) ? { ...j, ...seen.get(j.id)! } : j)));
      // Deleted elsewhere: drop the tile too.
      const gone = ids.filter((id) => !seen.has(id));
      if (gone.length > 0) setJobs((cur) => cur.filter((j) => !gone.includes(j.id)));
      if (done.size > 0) setPendingJobIds((cur) => cur.filter((id) => !done.has(id)));
    } catch {
      /* keep them; the next tick tries again */
    } finally {
      pollBusy.current = false;
    }
  };
  const polling = pendingJobIds.length > 0;
  // Every few seconds while any job runs (every 12 s while the live stream is
  // connected), paused while the tab is hidden; a studio_job event checks
  // right away.
  const pokePoll = usePoll(pollNow, { enabled: polling, interval: POLL_MS });
  useEvents({ kind: "studio_job" }, (ev) => {
    if (ev === null || pendingRef.current.includes(ev.entity_id)) pokePoll();
  });

  // Show freshly created jobs as pending tiles at the top.
  const { refresh: refreshActivity } = useActivity();
  const addCreated = (rows: StudioJob[]) => {
    // Made from a Cast picture: show it, unless the viewer is open on that picture.
    if (!showResults && viewKeyRef.current === null) setView("all");
    // The SideNav's "running" count has no "started" event for Studio jobs.
    if (rows.length > 0) refreshActivity();
    const ids = rows.map((r) => r.id);
    // Unsorted is only for work that is for nobody and in no folder.
    const here =
      place === "bin" ? [] : place === "unsorted" ? rows.filter((r) => jobFor(r) === NOBODY && !r.folder_id) : rows;
    if (here.length < rows.length)
      toast.info(
        place === "bin"
          ? "It isn't shown here: this is the bin. It's under Everything."
          : "It isn't shown here: Unsorted is for work that is for nobody yet. It's under Everything."
      );
    onTop(ids);
    setJobs((prev) => [...here, ...prev.filter((p) => !ids.includes(p.id))]);
    setPendingJobIds((prev) => Array.from(new Set([...prev, ...ids])));
  };

  // Photos that were uploaded together. The page may have moved on meanwhile
  // (the window can be closed while they go up), so this is the latest one.
  const photosAdded = (added: StudioJob[], failed: { name: string; error: string }[], stillOpen: boolean) => {
    const n = (count: number) => (count === 1 ? "1 photo" : `${count} photos`);
    if (added.length > 0) {
      if (view === "clips") setView("all");
      if (folderId === null || added.every((j) => j.folder_id === folderId))
        addCreated([...added].sort((a, b) => b.id - a.id));
      toast.success(`Added ${n(added.length)}`);
    }
    // The window lists them while it is open.
    if (failed.length > 0 && !stillOpen)
      toast.error(`${n(failed.length)} couldn't be added. ${failed[0].name}: ${failed[0].error}`);
  };
  const photosAddedRef = useRef(photosAdded);
  photosAddedRef.current = photosAdded;

  const retry = async (job: StudioJob, model?: string) => {
    try {
      const j = await api.retryStudioJob(job.id, model ? { model } : {});
      addCreated(batchPlaceholders(j));
      toast.success(model ? "Trying another model" : "Retrying");
      return true;
    } catch (e: any) {
      toast.error(errorText(e, "Retry failed"));
      // Queue down (503): the new job is already marked failed; show it.
      if (e instanceof ApiError && e.status === 503) await loadJobs().catch(() => undefined);
      return false;
    }
  };

  // Remove background / upscale: a new pending tile at the top.
  const opSource = (item: { job?: StudioJob; assetId?: number }): ImageOpSource | null =>
    item.job ? { jobId: item.job.id } : item.assetId ? { assetId: item.assetId } : null;
  const opStarted = (op: ImageOp, j: StudioJob) => {
    addCreated(batchPlaceholders(j));
    toast.success(op === "remove_background" ? "Removing the background…" : "Upscaling…");
  };
  const removeBackground = async (item: { job?: StudioJob; assetId?: number }) => {
    const source = opSource(item);
    if (!source) return;
    try {
      opStarted("remove_background", await api.runImageOp("remove_background", source));
    } catch (e) {
      toast.error(errorText(e, "Couldn't remove the background"));
    }
  };
  // "Change this…": a new version of a finished picture, made from it and a sentence.
  const [changing, setChanging] = useState<{ source: ImageOpSource; url: string; label: string; model?: string } | null>(
    null
  );
  const startChange = (item: { job?: StudioJob; assetId?: number; label: string; imageUrl?: string }) => {
    const source = opSource(item);
    if (source && item.imageUrl)
      setChanging({ source, url: item.imageUrl, label: item.label, model: item.job?.provider_model || undefined });
  };
  const startUpscale = (item: { job?: StudioJob; assetId?: number; label: string }) => {
    const source = opSource(item);
    if (source) setUpscaling({ source, label: item.job ? `#${item.job.id}` : item.label });
  };

  // Save a frame of a finished clip as a new picture (free, usually ready at once).
  const saveFrame = async (job: StudioJob, at: FrameAt) => {
    try {
      const j = await api.frameToPicture(job.id, at);
      addCreated(batchPlaceholders(j));
      toast.success(FINISHED.includes(j.status) ? "Saved the frame as a picture" : "Saving the frame…");
    } catch (e) {
      toast.error(errorText(e, "Couldn't save the frame"));
    }
  };
  // A frame of a video from this device.
  const [framing, setFraming] = useState(false);
  // A video from this device kept as a clip.
  const [uploadingVideo, setUploadingVideo] = useState(false);
  // "Upload photos" is open; the files are those dropped on the page to open it.
  const [uploadingPhotos, setUploadingPhotos] = useState<File[] | null>(null);
  // "Continue this clip": the finished clip the dialog continues.
  const [continuing, setContinuing] = useState<StudioJob | null>(null);
  // Rough price of continuing a clip with its own model, for its menu ("" = unknown):
  // with sound when the clip has it on (a continuation asks for sound as its clip does).
  const continuePrice = (job: StudioJob): string => {
    const own = job.operation
      ? undefined
      : soundPriced(videoModels, job.audio !== false).find((m) => m.first_frame && m.id === job.provider_model);
    return clipPriceText(own, snapClipSeconds(job.duration_seconds || 5)).replace(/^About /, "about ");
  };
  const continueStarted = (j: StudioJob) => {
    setContinuing(null);
    addCreated(batchPlaceholders(j));
    // The clip's last frame was saved as a Studio picture too: a list load
    // (with the current filters) shows it where it belongs.
    loadJobs().catch(() => undefined);
    toast.success(
      j.options?.auto_join ? "Making the next clip; it's joined with the original when done" : "Making the next clip…"
    );
  };

  // Rough price of running a job again with this model ("" = unknown).
  const modelOptionsFor = (job: StudioJob): ModelOption[] =>
    job.operation === "extract_frame" ||
    job.operation === "join_clips" ||
    job.operation === "upload_video" ||
    job.operation === "upload_image"
      ? [] // a saved frame, joined clips or an upload have no model to pick
      : job.operation === "edit"
      ? changeModels(imageModels) // "Change this" runs again on a model that takes a picture
      : job.operation
      ? opModels[job.operation].map((m) => withKnownPrice({ id: m.id, name: m.name, price_text: m.free ? "free" : m.price_text }))
      : job.output_kind === "image"
      ? imageModels
      : // A clip runs again with its own sound choice, priced that way.
        soundPriced(
          job.first_frame_job_id || job.first_frame_asset_id ? videoModels.filter((m) => m.first_frame) : videoModels,
          job.audio !== false
        );
  const retryPrice = (job: StudioJob): string => {
    if (
      job.operation === "extract_frame" ||
      job.operation === "join_clips" ||
      job.operation === "upload_video" ||
      job.operation === "upload_image"
    )
      return "free";
    const m = modelOptionsFor(job).find((x) => x.id === job.provider_model);
    // With reference pictures a Sogni model runs again on its Sogni editor,
    // at that editor's price (as in Try another model); any other model's
    // price text may say what it costs with reference pictures.
    // A changed picture is made from its original: one picture goes along.
    const isChange = job.operation === "edit";
    const { intent, count } = jobPictures(job);
    const editor = editorFor(m, intent, count);
    const priceText = editor ? editorPriceText(editor, count) : m?.price_text;
    if (!priceText) return "";
    // Deleted reference pictures aren't sent: with none left it runs without any.
    const withRefs = isChange || (job.output_kind === "image" && liveReferenceIds(job).length > 0);
    const made = !job.operation || isChange; // priced as a picture or clip, not as an operation
    if (priceText === "free" || (made && modelPrice(priceText, withRefs) === 0)) return "free";
    // An upscale is priced by its source's size (the catalog price is for
    // 1 MP), so it shows the server's estimate for this picture, and no
    // price until that has arrived.
    if (job.operation === "upscale") {
      const est = upscaleEstimates[job.id];
      return est === undefined || est === null ? "" : est === 0 ? "free" : `about ${usd(est)}`;
    }
    const p = made ? modelPrice(priceText, withRefs) : priceFromText(priceText);
    if (p === null) return "";
    // Clips are priced per 5 s in the picker.
    const n = job.output_kind === "video_clip" && !job.operation ? p * ((job.duration_seconds || 5) / 5) : p;
    return `${priceWord(priceText, withRefs)} ${usd(n)}`;
  };

  // Stop waiting for a running job. The provider may still finish (and
  // bill) a clip it already has.
  const cancelJob = async (job: StudioJob) => {
    if (!window.confirm(`Cancel this ${job.output_kind === "image" ? "picture" : "clip"}? ${chargeNote(job)}`)) return;
    try {
      const fresh = await api.cancelStudioJob(job.id);
      latest.current.set(fresh.id, fresh);
      setJobs((cur) => cur.map((j) => (j.id === fresh.id ? { ...j, ...fresh } : j)));
      if (TERMINAL.includes(fresh.status)) setPendingJobIds((cur) => cur.filter((x) => x !== fresh.id));
      toast.success(fresh.error === "Cancelled" ? "Cancelled" : "It had already finished");
    } catch (e) {
      toast.error(errorText(e, "Couldn't cancel it"));
    }
  };

  const toggleFavorite = async (job: StudioJob) => {
    const favorite = !job.favorite;
    setJobs((cur) => cur.map((j) => (j.id === job.id ? { ...j, favorite } : j)));
    try {
      const fresh = await api.updateStudioJob(job.id, { favorite });
      setJobs((cur) => changed(cur, fresh));
      if (job.binned_at && !fresh.binned_at) toast.success("Starred, and out of the bin");
    } catch (e: any) {
      setJobs((cur) => cur.map((j) => (j.id === job.id ? { ...j, favorite: !favorite } : j)));
      toast.error(errorText(e, "Couldn't update the favorite"));
    }
  };

  const jobTiles = useMemo<Tile[]>(() => {
    const out: Tile[] = [];
    if (!showResults) return out;
    // Studio jobs (newest first; already ordered by API).
    for (const j of jobs) {
      // One made while another kind is listed.
      if (view === "images" && j.output_kind !== "image") continue;
      if (view === "clips" && j.output_kind !== "video_clip") continue;
      const isImage = j.output_kind === "image";
      const ready = FINISHED.includes(j.status);
      out.push({
        key: `job-${j.id}`,
        kind: "job",
        imageUrl: ready && isImage ? api.studioPreview(j.id) : undefined,
        videoUrl: ready && !isImage ? api.studioPreview(j.id) : undefined,
        label:
          j.name ||
          j.prompt.slice(0, 60) ||
          (j.operation === "upload_video"
            ? j.options?.upload || "Uploaded video"
            : j.operation === "upload_image"
            ? j.options?.upload || "Uploaded photo"
            : `${j.output_kind} job`),
        sub: `${isImage ? "Image" : "Clip"}${j.audio === false ? " · no sound" : ""} · ${forWhom(j, avatars, ingredients)}`,
        status: j.status,
        jobId: j.id,
        job: j,
        assigned: jobFor(j) !== NOBODY,
      });
    }
    return out;
  }, [jobs, view, showResults, avatars, ingredients]);

  const assetTiles = useMemo<Tile[]>(() => {
    const out: Tile[] = [];
    if (showResults) return out;
    const showAvatarAssets = castKind !== "scenes";
    const showIngredientAssets = castKind !== "characters";
    if (showAvatarAssets) {
      for (const av of avatars) {
        for (const a of av.assets) {
          if (castKind === "uploads" && a.source !== "upload") continue;
          out.push({
            key: `av-${a.id}`,
            kind: "asset",
            imageUrl: api.publicAsset(a.public_token),
            label: `${av.name} · ${slotLabel("avatar", a.asset_type)}`,
            sub: `Character · ${a.source}`,
            selectable: true,
            assetId: a.id,
            asset: a,
          });
        }
      }
    }
    if (showIngredientAssets) {
      for (const ing of ingredients) {
        if (castKind === "scenes" && ing.kind !== "scene") continue;
        for (const a of ing.assets) {
          if (castKind === "uploads" && a.source !== "upload") continue;
          out.push({
            key: `ing-${a.id}`,
            kind: "asset",
            imageUrl: api.publicAsset(a.public_token),
            label: `${ing.name} · ${slotLabel("ingredient", a.asset_type)}`,
            sub: `${ing.kind} · ${a.source}`,
            selectable: true,
            assetId: a.id,
            asset: a,
          });
        }
      }
    }
    return out;
  }, [avatars, ingredients, castKind, showResults]);

  const tiles = useMemo(() => [...jobTiles, ...assetTiles], [jobTiles, assetTiles]);

  // The full-screen viewer: the tile key it shows, null = closed. It steps
  // through every tile that has a picture or clip, in grid order.
  const [viewKey, setViewKey] = useState<string | null>(null);
  // For handlers that finish after the viewer closed.
  const viewKeyRef = useRef(viewKey);
  viewKeyRef.current = viewKey;
  // The results under their headings.
  const today = new Date().toDateString();
  const grouped = useMemo<{ key: string; title: string; items: Tile[] }[]>(() => {
    if (groupBy === "who")
      return byName(
        jobTiles,
        (t) => {
          const who = t.job ? jobFor(t.job) : NOBODY;
          const name = who === NOBODY ? "" : ownerName(who, avatars, ingredients);
          return name ? { key: who, name } : null;
        },
        "Not assigned"
      ).map((g) => ({ key: `who-${g.key}`, title: g.name, items: g.items }));
    if (groupBy === "folder")
      return byName(
        jobTiles,
        (t) => {
          const f = folders?.folders.find((x) => x.id === t.job?.folder_id);
          return f ? { key: String(f.id), name: f.name } : null;
        },
        "Not in a folder"
      ).map((g) => ({ key: `folder-${g.key}`, title: g.name, items: g.items }));
    // By name, neighbours were made on any day.
    if (sort === "name") return jobTiles.length > 0 ? [{ key: "name", title: "By name", items: jobTiles }] : [];
    // `today` (this device's date): after midnight "Today" is another day.
    return ownKeys(
      byDay(jobTiles, (t) => t.job?.created_at, new Date(today)).map((g) => ({ key: `day-${g.day}`, title: g.day, items: g.items }))
    );
  }, [jobTiles, groupBy, sort, avatars, ingredients, folders, today]);
  // One with a name of its own stands in front of the versions it was made with (by name, where its name goes).
  const sections = useMemo(
    () =>
      grouped.map((g) => ({
        ...g,
        items:
          sort === "name"
            ? g.items
            : namedFirst(
                g.items,
                (t) => stackKey(t.job && { ...t.job, name: "" }, t.job ? jobFor(t.job) : ""),
                (t) => Boolean(t.job?.name)
              ),
      })),
    [grouped, sort]
  );
  // The viewer steps through the results in the order they are shown.
  const viewItems = useMemo(
    () => [...sections.flatMap((g) => g.items), ...assetTiles].filter((t) => t.imageUrl || t.videoUrl),
    [sections, assetTiles]
  );

  const toggleRef = (assetId: number) => {
    setSelectedRefs((cur) =>
      cur.includes(assetId) ? cur.filter((x) => x !== assetId) : [...cur, assetId]
    );
  };

  const toggleChecked = (jobId: number) =>
    setChecked((cur) => (cur.includes(jobId) ? cur.filter((x) => x !== jobId) : [...cur, jobId]));

  const leaveSelect = () => {
    setSelectMode(false);
    setChecked([]);
  };

  // Esc leaves select mode (an open dialog takes Esc for itself).
  useEffect(() => {
    if (!selectMode) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || document.querySelector('[role="dialog"]')) return;
      leaveSelect();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selectMode]);

  const checkedJobs = useMemo(() => jobs.filter((j) => checked.includes(j.id)), [jobs, checked]);
  // Join clips: the finished clips among the selected, in the order picked.
  const joinable = useMemo(() => {
    const byId = new Map(jobs.map((j) => [j.id, j]));
    return checked
      .map((id) => byId.get(id))
      .filter((j): j is StudioJob => Boolean(j && j.output_kind === "video_clip" && FINISHED.includes(j.status) && j.result_path));
  }, [jobs, checked]);
  // The dialog uses at most JOIN_MAX_CLIPS of them (the first picked).
  const joinUsed = Math.min(joinable.length, JOIN_MAX_CLIPS);
  const startJoin = () => {
    if (joinable.length >= 2) setJoining({ clips: joinable, skipped: checked.length - joinable.length });
  };
  const joinStarted = (j: StudioJob) => {
    setJoining(null);
    leaveSelect();
    addCreated(batchPlaceholders(j));
    if (FINISHED.includes(j.status)) {
      setViewKey(`job-${j.id}`);
      toast.success("Joined the clips");
    } else {
      setOpenWhenReady(j.id);
      toast.success("Joining the clips…");
    }
  };
  // "Join with…": select mode with this clip picked first.
  const joinWith = (job: StudioJob) => {
    setSelectMode(true);
    setChecked([job.id]);
    toast.info("Pick the clips to play after it, then choose Join clips");
  };
  // The joined clip opens in the viewer once it's made.
  useEffect(() => {
    if (openWhenReady === null) return;
    const j = jobs.find((x) => x.id === openWhenReady);
    if (!j || !TERMINAL.includes(j.status)) return;
    setOpenWhenReady(null);
    if (FINISHED.includes(j.status)) setViewKey(`job-${j.id}`);
  }, [jobs, openWhenReady]);

  // The last character sheet, once all its views are done.
  const sheetJobs = useMemo(
    () => (lastSheet ? jobs.filter((j) => lastSheet.ids.includes(j.id)) : []),
    [jobs, lastSheet]
  );
  const sheetReady =
    sheetJobs.length > 0 && sheetJobs.every((j) => TERMINAL.includes(j.status)) &&
    sheetJobs.some((j) => FINISHED.includes(j.status));

  const selectSheet = () => {
    if (!lastSheet) return;
    setSelectMode(true);
    setChecked(sheetJobs.filter((j) => FINISHED.includes(j.status)).map((j) => j.id));
  };
  const sheetSelected =
    lastSheet !== null &&
    checked.length > 0 &&
    checked.every((id) => lastSheet.ids.includes(id));

  const bulkFavorite = async (favorite: boolean) => {
    const ids = [...checked];
    setBulkBusy(true);
    try {
      const res = await api.bulkFavoriteStudioJobs(ids, favorite);
      setJobs((cur) => cur.map((j) => (res.updated.includes(j.id) ? { ...j, favorite } : j)));
      const n = res.updated.length;
      toast.success(`${favorite ? "Favorited" : "Unfavorited"} ${n === 1 ? "1 result" : `${n} results`}`);
      setChecked([]);
      if (!favorite && favorites) await loadJobs();
    } catch (e: any) {
      toast.error(errorText(e, "Couldn't update favorites"));
      // Large selections go in several requests; show what did change.
      await loadJobs().catch(() => undefined);
    } finally {
      setBulkBusy(false);
    }
  };

  // The list with a result as it is now: one that left the bin leaves the bin's page.
  const changed = (cur: StudioJob[], now: StudioJob) =>
    place === "bin" && !now.binned_at
      ? cur.filter((j) => j.id !== now.id)
      : cur.map((j) => (j.id === now.id ? { ...j, ...now } : j));

  // The bin: hidden, and deleted for good after a while. `keep`: the version
  // they are put aside for. `chosen`: Delete was pressed on these themselves.
  // `before` runs before they leave the page (the viewer moves on while the
  // one it shows still exists). `quiet`: say nothing when none moved. Answers
  // which ones moved and what stopped it halfway (`failed`), null = it failed.
  const bin = async (
    ids: number[],
    binned: boolean,
    { before, quiet, ...how }: { keep?: number; chosen?: boolean; before?: () => void; quiet?: boolean } = {}
  ): Promise<{ moved: number[]; failed: unknown } | null> => {
    try {
      const { moved, failed } = await api.bulkBinStudioJobs(ids, binned, how);
      if (moved.length > 0) before?.();
      setJobs((cur) =>
        binned && place === "bin"
          ? cur
          : binned || place === "bin"
          ? cur.filter((j) => !moved.includes(j.id))
          : cur.map((j) => (moved.includes(j.id) ? { ...j, binned_at: null } : j))
      );
      setChecked((cur) => cur.filter((id) => !moved.includes(id)));
      const what = moved.length === 1 ? "1 result" : `${moved.length} results`;
      const action = moved.length > 0 ? { label: "Undo", onClick: () => unbinRef.current(moved, !binned) } : undefined;
      if (failed) toast.error(errorText(failed, "Some couldn't be moved"), { action });
      else if (moved.length === 0) quiet || toast.info("Nothing was moved");
      else toast.success(binned ? `Put ${what} in the bin` : `Put ${what} back`, { action });
      return { moved, failed };
    } catch (e) {
      toast.error(errorText(e, binned ? "Couldn't put them in the bin" : "Couldn't put them back"));
      return null;
    }
  };
  // One at a time, and not right after one: closing the stack moves the next
  // one under the finger, and a double click would press that.
  const keeping = useRef(false);
  const keepOne = async (kept: number, others: number[], close: () => void) => {
    if (keeping.current) return;
    keeping.current = true;
    try {
      if (await bin(others, true, { keep: kept })) close();
      else await loadJobs().catch(() => undefined); // e.g. the list was old
    } finally {
      setTimeout(() => (keeping.current = false), 600);
    }
  };
  const unbin = async (ids: number[], binned: boolean) => {
    // Undo of "Put back" also puts the starred and named ones in again.
    await bin(ids, binned, { chosen: binned || undefined });
    await Promise.all([loadJobs(), refreshFolders()]).catch(() => undefined);
  };
  const unbinRef = useRef(unbin);
  unbinRef.current = unbin;
  // The result being given a name.
  const [naming, setNaming] = useState<StudioJob | null>(null);

  // Results that no longer belong in the open folder leave the page.
  const placed = (ids: number[], to: number | null) => {
    const stays = place === "all" || to === folderId;
    setJobs((cur) =>
      stays
        ? // A folder takes it out of the bin.
          cur.map((j) => (ids.includes(j.id) ? { ...j, folder_id: to, binned_at: to === null ? j.binned_at : null } : j))
        : cur.filter((j) => !ids.includes(j.id))
    );
  };
  const undoMove = async (moved: StudioMoved[]) => {
    try {
      for (const from of new Set(moved.map((m) => m.from_folder_id))) {
        const back = moved.filter((m) => m.from_folder_id === from).map((m) => m.id);
        const { failed } = await api.bulkMoveStudioJobs(back, from);
        if (failed) throw failed;
      }
      toast.success("Moved back");
    } catch (e) {
      toast.error(errorText(e, "Couldn't move everything back"));
    }
    await Promise.all([loadJobs(), refreshFolders()]).catch(() => undefined);
  };
  const undoRef = useRef(undoMove);
  undoRef.current = undoMove;
  const moveTo = async (ids: number[], folder: StudioFolder | null): Promise<boolean> => {
    try {
      const { moved, failed } = await api.bulkMoveStudioJobs(ids, folder?.id ?? null);
      placed(moved.map((m) => m.id), folder?.id ?? null);
      setMoving(null);
      const undo = moved.length > 0 ? { label: "Undo", onClick: () => undoRef.current(moved) } : undefined;
      if (failed) {
        // The rest stays selected, to try again.
        const done = new Set(moved.map((m) => m.id));
        setChecked((cur) => cur.filter((id) => !done.has(id)));
        toast.error(`Moved ${moved.length} of ${ids.length}. ${errorText(failed, "The rest couldn't be moved")}`, {
          action: undo,
        });
        return true;
      }
      setChecked([]);
      const what = moved.length === 1 ? "1 result" : `${moved.length} results`;
      toast.success(folder ? `Moved ${what} to ${folder.name}` : `Took ${what} out of ${moved.length === 1 ? "its folder" : "their folders"}`, {
        action: undo,
      });
      return true;
    } catch (e) {
      toast.error(errorText(e, "Couldn't move them"));
      await refreshFolders().catch(() => undefined);
      return false;
    }
  };

  // Keep results with a character or scene, or with nobody (only a label).
  // Answers who each was kept with, null when it failed.
  const keepWith = async (ids: number[], owner: string, name: string | null): Promise<StudioAssigned[] | null> => {
    try {
      const { moved, failed } = await api.bulkAssignStudioJobs(ids, parseOwner(owner));
      setAssigning(null);
      const done = new Set(moved.map((m) => m.id));
      setChecked((cur) => (failed ? cur.filter((id) => !done.has(id)) : []));
      const undo = moved.length > 0 ? { label: "Undo", onClick: () => undoKeepRef.current(moved) } : undefined;
      const what = moved.length === 1 ? "1 result" : `${moved.length} results`;
      if (failed) {
        toast.error(`Assigned ${moved.length} of ${ids.length}. ${errorText(failed, "The rest couldn't be assigned")}`, { action: undo });
      } else {
        toast.success(name ? `Kept ${what} with ${name}` : `${what} ${moved.length === 1 ? "is" : "are"} for nobody now`, { action: undo });
      }
      await reload().catch(() => undefined);
      return moved;
    } catch (e) {
      toast.error(errorText(e, "Couldn't assign them"));
      return null;
    }
  };
  const undoKeep = async (moved: StudioAssigned[]) => {
    try {
      for (const from of new Set(moved.map((m) => `${m.from_kind}:${m.from_id}`))) {
        const back = moved.filter((m) => `${m.from_kind}:${m.from_id}` === from).map((m) => m.id);
        const { failed } = await api.bulkAssignStudioJobs(back, parseOwner(from));
        if (failed) throw failed;
      }
      toast.success("Changed back");
    } catch (e) {
      toast.error(errorText(e, "Couldn't change everything back"));
    }
    await reload().catch(() => undefined);
  };
  const undoKeepRef = useRef(undoKeep);
  undoKeepRef.current = undoKeep;

  // What is in the bin, or still being made. One that finished just before is
  // in the bin instead, and that is said, with Undo. Answers how many are gone
  // (one deleted elsewhere is, too).
  // `before` as for `bin`.
  const deleteForGood = async (ids: number[], before?: () => void): Promise<number> => {
    const { deleted, missing, binned } = await api.bulkDeleteStudioJobs(ids);
    before?.();
    const left = place === "bin" ? [] : binned;
    setJobs((cur) => cur.filter((j) => ![...deleted, ...missing, ...left].includes(j.id)));
    setPendingJobIds((cur) => cur.filter((x) => !ids.includes(x)));
    if (binned.length > 0)
      toast.info(
        `${binned.length} had ${place === "bin" ? "been put back" : "just finished"}, so ${binned.length === 1 ? "it's" : "they're"} in the bin${place === "bin" ? " again" : ""}`,
        { action: { label: "Undo", onClick: () => unbinRef.current(binned, false) } }
      );
    return deleted.length + missing.length;
  };

  // Delete puts a result in the bin. For good, and only after a question: what
  // is in the bin already, and what is still being made (it can't go in).
  const bulkDelete = async () => {
    const isBinned = (id: number) => Boolean(jobs.find((j) => j.id === id)?.binned_at);
    const inBin = checked.filter(isBinned);
    const rest = checked.filter((id) => !isBinned(id));
    const running = runningIds(checkedJobs).filter((id) => rest.includes(id));
    const n = running.length;
    const ask = [
      inBin.length > 0 && `Delete ${inBin.length === 1 ? "1 result" : `${inBin.length} results`} for good? This can't be undone.`,
      n > 0 &&
        `${n === 1 ? "1 of these is" : `${n} of these are`} still being made, so Delete stops waiting and can't be undone. ` +
          `The provider may still finish and charge for ${n === 1 ? "it" : "them"}.`,
      n > 0 && rest.length > n && "The others go in the bin.",
    ].filter(Boolean);
    if (ask.length > 0 && !window.confirm(ask.join(" "))) return;
    setBulkBusy(true);
    try {
      let ids = inBin;
      if (rest.length > 0) {
        // One that finished in the meantime goes in the bin like the others.
        const res = await bin(rest, true, { chosen: true, quiet: n > 0 });
        // Halfway: the rest stay selected, to try again.
        if (!res || res.failed) return;
        const left = running.filter((id) => !res.moved.includes(id));
        ids = [...inBin, ...left];
        // Some were deleted elsewhere: their tiles go too.
        if (res.moved.length + left.length < rest.length) await loadJobs().catch(() => undefined);
      }
      if (ids.length === 0) {
        setChecked([]);
        return;
      }
      const deleted = await deleteForGood(ids);
      if (deleted > 0) toast.success(`Deleted ${deleted === 1 ? "1 result" : `${deleted} results`}`);
      setChecked([]);
    } catch (e: any) {
      toast.error(errorText(e, "Delete failed"));
      await loadJobs().catch(() => undefined);
    } finally {
      setBulkBusy(false);
    }
  };

  // Studio results and cast images are separate files, so deleting one
  // never removes the other.
  // onDeleted runs as soon as the delete succeeds, before the reload (the
  // viewer moves to the next result while this one still exists).
  const deleting = useRef(false);
  const deleteTile = async (t: Tile, onDeleted?: () => void) => {
    const isRunning = Boolean(t.job && !TERMINAL.includes(t.job.status));
    if (t.job && !t.job.binned_at && !isRunning) {
      // Nothing is asked, and the viewer shows the next one right away: a
      // double click would delete that too.
      if (deleting.current) return;
      deleting.current = true;
      const res = await bin([t.job.id], true, { chosen: true, before: onDeleted });
      if (!res?.moved.length) await loadJobs().catch(() => undefined); // e.g. deleted elsewhere
      setTimeout(() => (deleting.current = false), 600);
      return;
    }
    const what =
      t.kind === "job"
        ? `this Studio result${t.job?.binned_at ? " for good" : ""}`
        : `"${t.label}" from the cast (projects that use it lose this picture)`;
    const running = t.job && isRunning ? ` ${chargeNote(t.job)}` : "";
    if (!window.confirm(`Delete ${what}? This can't be undone.${running}`)) return;
    try {
      if (t.kind === "job" && t.jobId) {
        if ((await deleteForGood([t.jobId], onDeleted)) > 0) toast.success("Deleted");
      } else if (t.assetId) {
        await api.deleteAsset(t.assetId);
        setSelectedRefs((cur) => cur.filter((x) => x !== t.assetId));
        onDeleted?.();
        toast.success("Deleted");
      }
    } catch (e: any) {
      toast.error(errorText(e, "Delete failed"));
    }
    await reload();
  };

  const assetById = useMemo(() => {
    const map = new Map<number, Asset>();
    for (const av of avatars) for (const a of av.assets) map.set(a.id, a);
    for (const ing of ingredients) for (const a of ing.assets) map.set(a.id, a);
    return map;
  }, [avatars, ingredients]);
  // An operation result's original: its URL (Compare) and its tile key.
  const sourceUrl = (job: StudioJob): string | null => {
    if (job.source_job_id) return api.studioPreview(job.source_job_id);
    const a = job.source_asset_id ? assetById.get(job.source_asset_id) : undefined;
    return a ? api.publicAsset(a.public_token) : null;
  };
  // Show the picture an operation ran on in the viewer (loaded first when
  // it isn't in the list right now).
  const openSource = async (job: StudioJob) => {
    if (job.source_asset_id) {
      const asset = assetById.get(job.source_asset_id);
      if (!asset) {
        toast.info("That Cast picture was deleted");
        return;
      }
      setView("cast");
      setCastKind("all");
      setViewKey(`${asset.owner_kind === "avatar" ? "av" : "ing"}-${asset.id}`);
      return;
    }
    // A saved frame's clip, an operation's picture, or the clip a continuation carries on from.
    const id = job.source_job_id || job.options?.continues_job_id;
    if (!id) return;
    const key = `job-${id}`;
    if (tiles.some((t) => t.key === key)) {
      setViewKey(key);
      return;
    }
    try {
      const src = await api.getStudioJob(id);
      setJobs((cur) => (cur.some((j) => j.id === src.id) ? cur : [...cur, src]));
      setViewKey(key);
    } catch (e) {
      toast.error(errorText(e, job.source_job_id ? "That picture was deleted" : "That clip was deleted"));
    }
  };
  const selectedAssets: Asset[] = useMemo(
    () => selectedRefs.map((id) => assetById.get(id)).filter((x): x is Asset => Boolean(x)),
    [selectedRefs, assetById]
  );

  const clearFilters = () => {
    setSearch("");
    setQ("");
    setView("all");
    setFavorites(false);
    setOwnerFilter("");
  };

  const startProject = async (job: StudioJob) => {
    const owner = parseOwner(jobFor(job));
    if (owner.kind === "none") return;
    // Save image results back to the cast first so the project
    // can pick them up as a reference; clip results stay in /studio.
    if (job.output_kind === "image" && job.status === "completed") {
      try {
        await api.saveStudioJob(job.id, { owner_kind: owner.kind, owner_id: owner.id });
        await reload();
      } catch {
        /* already saved */
      }
    }
    const params = new URLSearchParams({
      owner_kind: owner.kind,
      owner_id: String(owner.id),
    });
    router.push(`/projects/new?${params.toString()}`);
  };

  const renderTile = (t: Tile, stack?: StackInfo, keepOne?: { others: number; keep: () => void }) => (
    <TileCard
      key={t.key}
      tile={t}
      small={tileSize === "small"}
      stack={stack}
      keepOne={keepOne}
      binned={Boolean(t.job?.binned_at)}
      onPutBack={() => t.jobId && bin([t.jobId], false)}
      onName={() => t.job && setNaming(t.job)}
      selected={t.assetId ? selectedRefs.includes(t.assetId) : false}
      selectMode={selectMode && t.kind === "job"}
      checked={t.jobId ? checked.includes(t.jobId) : false}
      onToggleChecked={() => t.jobId && toggleChecked(t.jobId)}
      onSelect={() => t.assetId && toggleRef(t.assetId)}
      onAssign={() => t.job && setAssigning({ jobs: [t.job] })}
      onMove={() => t.jobId && setMoving([t.jobId])}
      onDelete={() => deleteTile(t)}
      onFavorite={() => t.job && toggleFavorite(t.job)}
      onRetry={() => t.job && retry(t.job)}
      onTryModel={() => t.job && setRetrying(t.job)}
      onRemix={(jobId) => {
        const job = jobs.find((j) => j.id === jobId);
        if (job) remix(job);
      }}
      onNewProject={(jobId) => {
        const job = jobs.find((j) => j.id === jobId);
        if (job) startProject(job);
      }}
      onUseInProject={() => t.job && setPlacing(t.job)}
      onAnimate={() => animate(t)}
      onCancel={() => t.job && cancelJob(t.job)}
      onDownload={(as) => downloadItem(t as ViewerItem, toast, as)}
      onOpen={() => setViewKey(t.key)}
      opModels={opModels}
      onRemoveBackground={() => removeBackground(t)}
      onUpscale={() => startUpscale(t)}
      onChange={() => startChange(t)}
      onOpenSource={() => t.job && openSource(t.job)}
      onSaveFrame={(at) => t.job && saveFrame(t.job, at)}
      onJoinWith={() => t.job && joinWith(t.job)}
      onContinue={() => t.job && setContinuing(t.job)}
      continuePrice={t.job ? continuePrice(t.job) : ""}
      retryPrice={t.job ? retryPrice(t.job) : ""}
    />
  );

  const gridCls =
    tileSize === "small"
      ? // As many as fit, whatever the screen: a folded phone, a tablet, a laptop.
        "grid grid-cols-[repeat(auto-fill,minmax(6rem,1fr))] gap-2"
      : "grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-3";

  // Versions of one request show as one tile until opened. While selecting,
  // every result shows, so nothing is picked unseen.
  const renderStacked = (section: string, items: Tile[]) => {
    const keyOf = (t: Tile) => stackKey(t.job, t.job ? jobFor(t.job) : "");
    return (selectMode ? items.map((t) => [t]) : stacks(items, keyOf)).flatMap((stack) => {
      if (stack.length === 1) return [renderTile(stack[0])];
      const id = `${section}|${keyOf(stack[0])}`;
      const open = openStacks.includes(id);
      const info: StackInfo = {
        count: stack.length,
        open,
        onToggle: () => setOpenStacks((cur) => (open ? cur.filter((k) => k !== id) : [...cur, id])),
      };
      // The newest is on top, and the badge stays on it when the stack opens.
      if (!open) return [renderTile(stack[0], info)];
      return stack.map((t, i) => {
        // Starred ones were picked out already: they stay.
        const others = t.job?.binned_at ? [] : stack.filter((x) => x.key !== t.key && !x.job?.favorite);
        const keep = () => keepOne(t.jobId!, others.map((x) => x.jobId!), info.onToggle);
        return renderTile(t, i === 0 ? info : undefined, others.length > 0 ? { others: others.length, keep } : undefined);
      });
    });
  };

  const moreButton = showResults && hasMore && (
    <div className="flex justify-center py-4">
      <button className="btn-ghost text-sm disabled:opacity-50" onClick={loadMore} disabled={loadingMore}>
        {loadingMore ? "Loading…" : "Load more"}
      </button>
    </div>
  );

  return (
    <div className="flex flex-col h-screen">
      {/* The bottom padding follows the prompt bar's real height (it grows with the prompt), so the last row of tiles stays visible above it. */}
      <div data-studio-results="" className="flex-1 overflow-y-auto px-3 sm:px-6 pb-[calc(var(--studio-bar-h,10rem)+1rem)]">
        {/* One row where there is room: the title, what to list, and adding from a video.
            It stays at the top while the results scroll, except on a short screen (a phone, or a
            tablet held sideways), where it scrolls away with them and the results get the room. */}
        <header
          ref={headRef}
          className="-mx-3 sm:-mx-6 mb-3 z-20 bg-ink-950 border-b border-ink-800 px-3 sm:px-6 py-2.5 flex flex-wrap items-center gap-x-3 gap-y-2 [@media(min-height:701px)]:sticky [@media(min-height:701px)]:top-0"
        >
          <h1 className="text-xl sm:text-2xl leading-7 sm:leading-7 font-semibold tracking-tight shrink-0">Studio</h1>
          <div
            className="order-last basis-full lg:order-none lg:basis-auto flex gap-2 overflow-x-auto max-lg:-mx-3 max-lg:px-3 sm:max-lg:-mx-6 sm:max-lg:px-6 [scrollbar-width:none]"
            role="group"
            aria-label="What to list"
          >
            {VIEWS.map((v) => (
              <button
                key={v.id}
                onClick={() => setView(v.id)}
                aria-pressed={view === v.id}
                className={clsx("chip shrink-0", view === v.id && "chip-active")}
              >
                {v.label}
              </button>
            ))}
          </div>
          <div className="ml-auto shrink-0">
            <TileMenu
              text="Upload ▾"
              label="Upload from this device"
              className="btn-ghost text-xs whitespace-nowrap px-3 sm:px-4"
              items={[
                {
                  label: "Photos…",
                  onSelect: () => setUploadingPhotos([]),
                  title: "Add photos from this device (their safety check costs a fraction of a cent each)",
                },
                {
                  label: "A video…",
                  onSelect: () => setUploadingVideo(true),
                  title:
                    "Add a video from this device as a clip you can continue or join (its safety check costs a fraction of a cent)",
                },
                {
                  label: "Frame from a video…",
                  onSelect: () => setFraming(true),
                  title: "Save a frame of a video from this device as a picture (its safety check costs a fraction of a cent)",
                },
              ]}
            />
          </div>
        </header>
        {showResults && (
          <div
            // On a narrow screen Select sits beside the search box, where it is always in reach.
            className="mb-3 flex flex-wrap items-center gap-2 max-sm:*:order-3"
            role="toolbar"
            aria-label="Studio results"
          >
            <input
              type="search"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search prompts and labels"
              aria-label="Search Studio results"
              className="input text-sm py-1.5 flex-1 min-w-32 max-sm:order-1! sm:min-w-40 sm:max-w-64"
            />
            <button
              onClick={() => setFavorites((on) => !on)}
              aria-pressed={favorites}
              className={clsx("chip text-xs", favorites && "chip-active")}
            >
              ★<span className="max-sm:sr-only"> Favorites</span>
            </button>
            <select
              value={ownerFilter}
              onChange={(e) => setOwnerFilter(e.target.value)}
              className="chip text-xs bg-ink-800 max-w-[110px] sm:max-w-[180px] truncate"
              aria-label="Filter by who it is for"
            >
              <option value="">For: anyone</option>
              <option value={NOBODY}>Nobody yet</option>
              {avatars.length > 0 && (
                <optgroup label="Characters">
                  {avatars.map((a) => (
                    <option key={`av-${a.id}`} value={`avatar:${a.id}`}>{a.name}</option>
                  ))}
                </optgroup>
              )}
              {ingredients.length > 0 && (
                <optgroup label="Scenes & ingredients">
                  {ingredients.map((i) => (
                    <option key={`ing-${i.id}`} value={`ingredient:${i.id}`}>
                      {i.name} ({i.kind})
                    </option>
                  ))}
                </optgroup>
              )}
            </select>
            <select
              value={groupBy}
              onChange={(e) => {
                const g = e.target.value as GroupBy;
                setGroupBy(g);
                remember("studio.group", g);
              }}
              className="chip text-xs bg-ink-800 max-sm:w-28"
              aria-label="Group the results"
              title="Which headings the results go under"
            >
              {GROUPS.map((g) => (
                <option key={g.id} value={g.id}>
                  {g.label}
                </option>
              ))}
            </select>
            <select
              value={sort}
              onChange={(e) => {
                const s = e.target.value as SortBy;
                setSort(s);
                remember("studio.sort", s);
              }}
              className="chip text-xs bg-ink-800"
              aria-label="Order of the results"
              title="Which results come first"
            >
              {SORTS.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.label}
                </option>
              ))}
            </select>
            <button
              onClick={() => {
                const next: TileSize = tileSize === "small" ? "large" : "small";
                setTileSize(next);
                remember("studio.tiles", next);
              }}
              aria-pressed={tileSize === "small"}
              className={clsx("chip text-xs", tileSize === "small" && "chip-active")}
              title={tileSize === "small" ? "Showing more, smaller. Tap for large tiles." : "Show more results at once, smaller"}
            >
              Small tiles
            </button>
            {(q || favorites || ownerFilter) && (
              // They can come from the last visit: one press shows everything here again.
              <button onClick={clearFilters} className="chip text-xs">
                Clear filters
              </button>
            )}
            <div className="flex flex-wrap gap-2 max-sm:order-2! sm:ml-auto">
              {lastSheet && sheetReady && (
                <button
                  onClick={selectSheet}
                  className="chip text-xs"
                  title="Select the views of the character sheet you just made"
                >
                  Select this sheet
                </button>
              )}
              <button
                onClick={() => (selectMode ? leaveSelect() : setSelectMode(true))}
                aria-pressed={selectMode}
                className={clsx("chip text-xs", selectMode && "chip-active")}
                title="Select several results to favorite, assign or delete them together (Esc to leave)"
              >
                {selectMode ? "Done" : "Select"}
              </button>
            </div>
          </div>
        )}

        {!showResults && (
          <div className="mb-3 flex flex-wrap items-center gap-2" role="group" aria-label="Which Cast pictures">
            {CAST_KINDS.map((k) => (
              <button
                key={k.id}
                onClick={() => setCastKind(k.id)}
                aria-pressed={castKind === k.id}
                className={clsx("chip text-xs", castKind === k.id && "chip-active")}
              >
                {k.label}
              </button>
            ))}
          </div>
        )}

        {showResults && (
          <OldGuesses onTakeOff={(ids) => keepWith(ids, NOBODY, null)} />
        )}

        {showResults && !folders && (
          // Still loading, or it couldn't: a remembered folder has a way out.
          <div className="mb-3 pb-1" role="group" aria-label="Folders">
            <button
              type="button"
              onClick={() => setPlace("all")}
              aria-pressed={place === "all"}
              className={clsx("chip text-xs", place === "all" && "chip-active")}
            >
              Everything
            </button>
          </div>
        )}
        {showResults && folders && (
          <FolderBar
            data={folders}
            place={place}
            onOpen={setPlace}
            onChanged={refreshFolders}
            onEmptied={async () => {
              setChecked([]);
              await Promise.all([loadJobs(), refreshFolders()]).catch(() => undefined);
            }}
          />
        )}

        {selectMode && showResults && (
          <div className="sticky top-0 [@media(min-height:701px)]:top-[var(--studio-head-h,0px)] z-20 mb-3 card flex flex-wrap items-center gap-2 p-2 text-xs">
            <span className="font-medium px-1" aria-live="polite">
              {checked.length} selected
            </span>
            <button
              className="chip text-xs"
              onClick={() => setChecked(jobTiles.map((t) => t.jobId!).filter(Boolean))}
              disabled={jobTiles.length === 0}
            >
              Select all (visible)
            </button>
            <button className="chip text-xs" onClick={() => setChecked([])} disabled={checked.length === 0}>
              Clear
            </button>
            <span className="flex-1" />
            {place === "bin" ? (
              <button
                className="chip text-xs disabled:opacity-50"
                disabled={bulkBusy || checked.length === 0}
                onClick={() => bin([...checked], false)}
              >
                Put back
              </button>
            ) : (
              <>
                <button
                  className="chip text-xs disabled:opacity-50"
                  disabled={bulkBusy || checked.length === 0}
                  onClick={() => bulkFavorite(true)}
                >
                  ★ Favorite
                </button>
                <button
                  className="chip text-xs disabled:opacity-50"
                  disabled={bulkBusy || checked.length === 0}
                  onClick={() => bulkFavorite(false)}
                >
                  Unfavorite
                </button>
                <button
                  className="chip text-xs disabled:opacity-50"
                  disabled={bulkBusy || checked.length === 0}
                  onClick={() => setMoving([...checked])}
                >
                  Move…
                </button>
                <button
                  className="chip text-xs disabled:opacity-50"
                  disabled={bulkBusy || checkedJobs.length === 0}
                  title="Keep them with a character or scene, or use the pictures there"
                  onClick={() =>
                    setAssigning({
                      jobs: checkedJobs,
                      preset:
                        sheetSelected && lastSheet
                          ? { owner: `avatar:${lastSheet.avatarId}`, slot: sheetSlot("avatar") }
                          : undefined,
                    })
                  }
                >
                  Assign to…
                </button>
                <button
                  className="chip text-xs disabled:opacity-50"
                  disabled={bulkBusy || joinable.length < 2}
                  title={
                    joinable.length < 2
                      ? "Select at least 2 finished clips to play them one after another"
                      : `Play the ${joinUsed} selected clips one after another as a new clip (free)` +
                        (joinable.length > JOIN_MAX_CLIPS ? `; only the first ${JOIN_MAX_CLIPS} of ${joinable.length} are used` : "") +
                        (joinable.length < checked.length ? "; pictures and unfinished clips are left out" : "")
                  }
                  onClick={startJoin}
                >
                  {joinable.length < 2
                    ? "Join clips…"
                    : joinable.length > JOIN_MAX_CLIPS
                      ? `Join ${joinUsed} clips… (first ${JOIN_MAX_CLIPS} of ${joinable.length})`
                      : `Join ${joinUsed} clips…`}
                </button>
              </>
            )}
            <button
              className="chip text-xs hover:text-accent disabled:opacity-50"
              disabled={bulkBusy || checked.length === 0}
              onClick={bulkDelete}
            >
              {place === "bin" ? "Delete for good" : "Delete"}
            </button>
            <button className="chip text-xs" onClick={leaveSelect} aria-label="Leave select mode">
              ✕
            </button>
          </div>
        )}

        {tiles.length === 0 ? (
          place !== "all" && Object.keys(query).length === 1 && showResults ? (
            <div className="text-ink-300 text-sm py-12 text-center">
              {place === "bin"
                ? "The bin is empty."
                : place === "unsorted"
                ? "Nothing to sort. New work and photos that are for nobody yet show up here."
                : "This folder is empty. What you make or upload while it is open goes in it, or use Move… on something you already have."}
            </div>
          ) : filtersActive && showResults ? (
            <div className="text-ink-300 text-sm py-12 text-center">
              No results match —{" "}
              <button className="underline" onClick={clearFilters}>
                clear filters
              </button>
            </div>
          ) : !showResults ? (
            <div className="text-ink-300 text-sm py-12 text-center">
              No Cast pictures here. The pictures of your characters, scenes and objects show up in this list.
            </div>
          ) : (
            <div className="text-ink-300 text-sm py-12 text-center">
              Nothing yet. Describe a picture or a clip in the prompt bar below to make one. You don&apos;t need a
              character or scene first.
            </div>
          )
        ) : (
          <>
            {sections.map(({ key: sectionKey, title: day, items }) => {
              const ids = items.map((t) => t.jobId!);
              const all = ids.every((id) => checked.includes(id));
              return (
                <section key={sectionKey} className={tileSize === "small" ? "mb-3" : "mb-5"}>
                  <div className="mb-2 flex items-center gap-3">
                    <h2 className="text-sm font-medium text-ink-200">{day}</h2>
                    {selectMode && (
                      <button
                        className="tap text-xs text-ink-300 underline"
                        aria-label={`${all ? "Unselect" : "Select"} everything under ${day}`}
                        onClick={() =>
                          setChecked((cur) => (all ? cur.filter((id) => !ids.includes(id)) : Array.from(new Set([...cur, ...ids]))))
                        }
                      >
                        {groupBy === "day" && sort !== "name" ? (all ? "Unselect day" : "Select day") : all ? "Unselect these" : "Select these"}
                      </button>
                    )}
                  </div>
                  <div className={gridCls}>{renderStacked(sectionKey, items)}</div>
                </section>
              );
            })}
            {moreButton}
            {assetTiles.length > 0 && <div className={gridCls}>{assetTiles.map((t) => renderTile(t))}</div>}
          </>
        )}
        {/* A page with nothing to show here can still have older results. */}
        {tiles.length === 0 && moreButton}
      </div>

      {viewKey && (
        <StudioViewer
          items={viewItems}
          openKey={viewKey}
          small={tileSize === "small" ? "s" : "m"}
          onNavigate={setViewKey}
          onClose={() => setViewKey(null)}
          actions={{
            onFavorite: (job) => {
              // Un-starring under the Favorites filter drops it from the list, and
              // so does a star in the bin: step to the next result instead of closing.
              if (job.favorite ? favorites : place === "bin") {
                const i = viewItems.findIndex((x) => x.jobId === job.id);
                const neighbour = viewItems[i + 1] || viewItems[i - 1];
                setViewKey(neighbour ? neighbour.key : null);
              }
              toggleFavorite(job);
            },
            onAssign: (job) => setAssigning({ jobs: [job] }),
            onRemix: remix,
            onTryModel: setRetrying,
            onNewProject: startProject,
            onUseInProject: setPlacing,
            onAnimate: animate,
            onDelete: (item) => {
              const t = tiles.find((x) => x.key === item.key);
              if (!t) return;
              const i = viewItems.findIndex((x) => x.key === item.key);
              const neighbour = viewItems[i + 1] || viewItems[i - 1];
              // Not when it was closed, or moved on from, before the answer.
              deleteTile(t, () => setViewKey((cur) => (cur !== item.key ? cur : neighbour ? neighbour.key : null)));
            },
            onToggleRef: toggleRef,
            isRef: (id) => selectedRefs.includes(id),
            onRemoveBackground: removeBackground,
            removeBackgroundLabel: removeBgLabel(opModels),
            onUpscale: startUpscale,
            onChange: startChange,
            onName: setNaming,
            onPutBack: (job) => bin([job.id], false),
            sourceUrl,
            onOpenSource: openSource,
            onSaveFrame: saveFrame,
            onContinue: setContinuing,
            continuePrice,
          }}
        />
      )}

      {assigning && (
        <AssignResultsDialog
          jobs={assigning.jobs}
          avatars={avatars}
          ingredients={ingredients}
          preset={assigning.preset}
          onClose={() => setAssigning(null)}
          onKept={async (ids, owner, name) => (await keepWith(ids, owner, name)) !== null}
          onSaved={async () => {
            setAssigning(null);
            setChecked([]);
            await reload();
          }}
        />
      )}

      {moving && (
        <MoveDialog
          ids={moving}
          from={commonFolder(jobs, moving)}
          folders={folders?.folders || []}
          onClose={() => setMoving(null)}
          onMove={(f) => moveTo(moving, f)}
        />
      )}

      {placing && <UseInProjectDialog job={placing} onClose={() => setPlacing(null)} />}

      {framing && (
        <FrameFromVideoDialog
          avatars={avatars}
          ingredients={ingredients}
          defaultOwner={ownerFilter || undefined}
          folderId={folderId}
          onClose={() => setFraming(false)}
          onSaved={(j) => {
            setFraming(false);
            addCreated(batchPlaceholders(j));
            toast.success("Saved the frame as a picture");
          }}
        />
      )}

      <DropPhotos onDrop={setUploadingPhotos} />
      {uploadingPhotos && (
        <UploadPhotosDialog
          avatars={avatars}
          ingredients={ingredients}
          defaultOwner={ownerFilter || undefined}
          folderId={folderId}
          folderName={folders?.folders.find((f) => f.id === folderId)?.name}
          initial={uploadingPhotos}
          onClose={() => setUploadingPhotos(null)}
          onAdded={(...a) => photosAddedRef.current(...a)}
        />
      )}

      {uploadingVideo && (
        <UploadVideoDialog
          avatars={avatars}
          ingredients={ingredients}
          defaultOwner={ownerFilter || undefined}
          folderId={folderId}
          onClose={() => setUploadingVideo(false)}
          onSaved={(j) => {
            setUploadingVideo(false);
            addCreated(batchPlaceholders(j));
            toast.success("Added the video as a clip");
          }}
        />
      )}

      {continuing && (
        <ContinueClipDialog
          job={continuing}
          videoModels={videoModels}
          durations={CLIP_SECONDS}
          onClose={() => setContinuing(null)}
          onStarted={continueStarted}
        />
      )}

      {joining && (
        <JoinClipsDialog
          clips={joining.clips}
          skipped={joining.skipped}
          onClose={() => setJoining(null)}
          onJoined={joinStarted}
        />
      )}

      {retrying && (
        <ModelPickerDialog
          job={retrying}
          models={
            retrying.operation === "upscale"
              ? modelOptionsFor(retrying).map((m) => {
                  const est = pickerEstimates[m.id];
                  const price_text =
                    est === undefined || est === null ? undefined : est === 0 ? "free" : `about ${usd(est)}`;
                  return { ...m, price_text };
                })
              : modelOptionsFor(retrying)
          }
          onClose={() => setRetrying(null)}
          onPick={async (model) => {
            if (await retry(retrying, model)) setRetrying(null);
          }}
        />
      )}

      {naming && (
        <NameDialog
          job={naming}
          onClose={() => setNaming(null)}
          onDone={(j) => {
            setNaming(null);
            setJobs((cur) => changed(cur, j));
            // It moves to its new place, and "Load more" goes on from the right one.
            if (sort === "name") loadJobs().catch(() => undefined);
            toast.success(!j.name ? "Name taken off" : naming.binned_at ? "Named, and out of the bin" : "Named");
          }}
        />
      )}

      {changing && (
        <ChangePictureDialog
          source={changing.source}
          pictureUrl={changing.url}
          label={changing.label}
          ownModel={changing.model}
          models={imageModels}
          modelsLoaded={imageModelsLoaded}
          modelsFailed={imageModelsFailed}
          onClose={() => setChanging(null)}
          onStarted={(j) => {
            setChanging(null);
            addCreated(batchPlaceholders(j));
            toast.success("Making the changed picture… It shows up as your newest result.");
          }}
        />
      )}

      {upscaling && (
        <UpscaleDialog
          source={upscaling.source}
          sourceLabel={upscaling.label}
          models={opModels.upscale}
          modelsLoaded={opModels.loaded}
          onClose={() => setUpscaling(null)}
          onStarted={(j) => {
            setUpscaling(null);
            opStarted("upscale", j);
          }}
        />
      )}

      <PromptBar
        avatars={avatars}
        ingredients={ingredients}
        imageModels={imageModels}
        videoModels={videoModels}
        selectedRefs={selectedRefs}
        selectedAssets={selectedAssets}
        load={load}
        // Its name may not be loaded yet; new work goes there all the same.
        folder={folderId === null ? null : { id: folderId, name: folders?.folders.find((f) => f.id === folderId)?.name ?? "the open folder" }}
        onCreated={(j) => addCreated(batchPlaceholders(j))}
        onSheetCreated={(res, avatarId) => {
          addCreated(res.jobs);
          setLastSheet({ avatarId, ids: res.batch_ids.length ? res.batch_ids : res.jobs.map((j) => j.id) });
        }}
        onAddRefs={(ids) =>
          setSelectedRefs((cur) => Array.from(new Set([...cur, ...ids])))
        }
        firstFrame={firstFrame}
        onClearFirstFrame={() => setFirstFrame(null)}
        onReload={reload}
      />
    </div>
  );
}

/** Whether the element has come near the visible part of the results (stays true after that). */
function useNear(ref: React.RefObject<HTMLElement | null>): boolean {
  const [near, setNear] = useState(false);
  // Every render: a running clip's video element only appears once it's finished.
  useEffect(() => {
    const el = ref.current;
    if (near || !el) return;
    const seen = new IntersectionObserver((entries) => entries.some((e) => e.isIntersecting) && setNear(true), {
      root: el.closest("[data-studio-results]"),
      rootMargin: "600px 0px",
    });
    seen.observe(el);
    return () => seen.disconnect();
  });
  return near;
}

/** The folder all of these are in (null = none); undefined when they differ or aren't loaded. */
function commonFolder(jobs: StudioJob[], ids: number[]): number | null | undefined {
  const found = new Set(ids.map((id) => {
    const j = jobs.find((x) => x.id === id);
    return j ? j.folder_id ?? null : undefined;
  }));
  return found.size === 1 ? [...found][0] : undefined;
}

/** A tile that stands for several versions of one request. */
type StackInfo = { count: number; open: boolean; onToggle: () => void };

function TileCard({
  tile,
  small,
  stack,
  keepOne,
  binned,
  onPutBack,
  onName,
  selected,
  selectMode,
  checked,
  onToggleChecked,
  onSelect,
  onAssign,
  onMove,
  onDelete,
  onNewProject,
  onUseInProject,
  onAnimate,
  onCancel,
  onDownload,
  onRemix,
  onFavorite,
  onRetry,
  onTryModel,
  onOpen,
  opModels,
  onRemoveBackground,
  onUpscale,
  onChange,
  onOpenSource,
  onSaveFrame,
  onJoinWith,
  onContinue,
  continuePrice,
  retryPrice,
}: {
  tile: Tile;
  /** Small tiles: a square of the picture, without its words. */
  small: boolean;
  stack?: StackInfo;
  /** One of an open stack: keep it and put the others in the bin. */
  keepOne?: { others: number; keep: () => void };
  /** It is in the bin. */
  binned: boolean;
  onPutBack: () => void;
  onName: () => void;
  selected: boolean;
  selectMode: boolean;
  checked: boolean;
  onToggleChecked: () => void;
  onSelect: () => void;
  onAssign: () => void;
  onMove: () => void;
  onDelete: () => void;
  onNewProject: (jobId: number) => void;
  onUseInProject: () => void;
  onAnimate: () => void;
  onCancel: () => void;
  /** The original file, or converted. */
  onDownload: (as?: "jpg" | "png") => void;
  onRemix: (jobId: number) => void;
  onFavorite: () => void;
  onRetry: () => void;
  onTryModel: () => void;
  onOpen: () => void;
  opModels: OpModels;
  onRemoveBackground: () => void;
  onUpscale: () => void;
  /** Finished pictures: open "Change this…". */
  onChange: () => void;
  onOpenSource: () => void;
  /** Finished clips: save a frame as a new picture. */
  onSaveFrame: (at: FrameAt) => void;
  /** Finished clips: start select mode with this clip picked, to join others after it. */
  onJoinWith: () => void;
  /** Finished clips: open "Continue this clip". */
  onContinue: () => void;
  /** "about $0.30" for continuing with the clip's own model; "" = unknown. */
  continuePrice: string;
  /** "about $0.04" for running it again with the same model; "" = unknown. */
  retryPrice: string;
}) {
  const finished = tile.status === "completed" || tile.status === "saved";
  const videoRef = useRef<HTMLVideoElement>(null);
  // A small copy fills the tile. One that can't be had: the file itself.
  const url = tile.imageUrl || tile.videoUrl;
  const copyUrl = url ? api.small(url, small ? "s" : "m") : undefined;
  const [failedUrl, setFailedUrl] = useState<string>();
  const noSmall = Boolean(copyUrl) && failedUrl === copyUrl;
  const smallUrl = noSmall ? undefined : copyUrl;
  // A clip's still may only not be there yet: asked for once more after a while.
  useEffect(() => {
    if (!noSmall || !copyUrl || !tile.videoUrl) return;
    const later = setTimeout(() => {
      const still = new Image();
      still.onload = () => setFailedUrl(undefined);
      still.src = copyUrl;
    }, 60_000);
    return () => clearTimeout(later);
  }, [noSmall, copyUrl, tile.videoUrl]);
  // A clip is its still image; the clip itself is there only under a mouse, or without a still.
  const [hovered, setHovered] = useState(false);
  const plays = Boolean(tile.videoUrl) && (hovered || noSmall);
  const near = useNear(videoRef);
  const viewable = Boolean(tile.imageUrl || tile.videoUrl);
  const failed = tile.status === "failed";
  const running = tile.kind === "job" && Boolean(tile.status) && !finished && !failed;
  const job = tile.job;
  const cost = job ? costText(job) : null;
  const statusText = job ? studioStatusLabel(job) : tile.status || "";
  const checker = mayBeTransparent(tile);
  const fromText = job ? sourceChipText(job) : null;
  const ranOn = job ? ranOnText(job) : null;
  // Landscape and square pictures are shown whole (not cropped to the
  // portrait tile); known sizes decide at once, others once loaded.
  const knownW = job?.result_width || tile.asset?.width || 0;
  const knownH = job?.result_height || tile.asset?.height || 0;
  const [wide, setWide] = useState<boolean | null>(knownW && knownH ? knownW / knownH > 0.62 : null);
  const contain = wide === true || checker;
  const opMenu: TileMenuItem[] = [
    {
      label: "Change this…",
      onSelect: onChange,
      title: "Say what should be different; a new version is made from this picture and the original stays",
    },
    {
      label: removeBgLabel(opModels),
      onSelect: onRemoveBackground,
      title: "Make a copy with the background cut out (transparent PNG); the original stays",
    },
    { label: "Upscale…", onSelect: onUpscale, title: "Make a larger copy (×2 or ×4); the price shows before it runs" },
  ];

  // The same actions as before, per state, in the "⋯" menu. Delete is last.
  const downloadMenu: TileMenuItem[] = [
    { label: "Download", onSelect: () => onDownload(), title: downloadTitle(tile as ViewerItem) },
    ...downloadAsItems(tile as ViewerItem, onDownload),
  ];
  const menu: TileMenuItem[] = [];
  if (tile.kind === "job" && job && binned) {
    menu.push({ label: "Put back", onSelect: onPutBack, title: "Back where it was in Studio" });
    if (viewable) menu.push(...downloadMenu);
    menu.push({ label: "Delete for good", onSelect: onDelete, danger: true, title: "Delete it now; this can't be undone" });
  } else if (tile.kind === "job" && job) {
    if (running) {
      menu.push({ label: "Cancel…", onSelect: onCancel, title: "Stop waiting for this result" });
    }
    // A frame of an uploaded video can't be grabbed again: the video wasn't kept.
    if (
      failed &&
      !(job.operation === "extract_frame" && !job.source_job_id) &&
      job.operation !== "upload_video" &&
      job.operation !== "upload_image"
    ) {
      menu.push({
        label: retryPrice ? `Retry · ${retryPrice}` : "Retry",
        onSelect: onRetry,
        title:
          job.operation === "extract_frame"
            ? "Save the same frame of the clip again"
            : job.operation === "join_clips"
            ? "Join the same clips again (free)"
            : job.operation === "edit"
            ? "Change the same picture again, the same way"
            : job.operation
            ? "Run this step again on the same picture"
            : "Run this generation again with the same settings",
      });
    }
    if (finished && tile.imageUrl) {
      menu.push(...opMenu);
      menu.push({ label: "Animate this", onSelect: onAnimate, title: "Make a clip that starts from this picture" });
    }
    if (finished && tile.videoUrl) {
      menu.push({
        label: `Continue this clip… · ${continuePrice || "paid"}`,
        onSelect: onContinue,
        title: "Make a new clip that starts from this clip's last frame; the price shows before it runs",
      });
      menu.push({
        label: "Use in project…",
        onSelect: onUseInProject,
        title: "Use this clip as a shot in a storyboard project (free)",
      });
      menu.push({
        label: "Save last frame as picture · free",
        onSelect: () => onSaveFrame("last"),
        title: "Make a new picture from the clip's last frame (e.g. to start the next clip from it)",
      });
      menu.push({
        label: "Save first frame · free",
        onSelect: () => onSaveFrame("first"),
        title: "Make a new picture from the clip's first frame",
      });
      menu.push({
        label: "Join with… · free",
        onSelect: onJoinWith,
        title: "Pick other clips to play after this one, as one new clip",
      });
    }
    if (finished) {
      menu.push({
        label: "Assign to…",
        onSelect: onAssign,
        title: tile.imageUrl
          ? "Keep it with a character or scene, or use it as one of their pictures"
          : "Keep it with a character or scene",
      });
    }
    if (finished && !job.operation) {
      menu.push({
        label: "Remix",
        onSelect: () => onRemix(job.id),
        title: "Load this result's prompt, avoid list, references, model and aspect into the prompt bar",
      });
    }
    if (
      (finished || failed) &&
      job.operation !== "extract_frame" &&
      job.operation !== "join_clips" &&
      job.operation !== "upload_video" &&
      job.operation !== "upload_image"
    ) {
      menu.push({
        label: "Try another model…",
        onSelect: onTryModel,
        title: "Make it again with a different model; the original stays",
      });
    }
    if (finished && tile.assigned) {
      menu.push({
        label: "New project →",
        onSelect: () => onNewProject(job.id),
        title: `Start a new project with whoever this is for${tile.imageUrl ? "; the picture is added to their Cast pictures" : ""}`,
      });
    }
    if (finished && tile.imageUrl) {
      menu.push({
        label: "Ambient scene →",
        href: `/ambient/new?studio_job=${job.id}`,
        title: "Make an hour-long ambient scene from this image",
      });
    }
    if (finished)
      menu.push({ label: job.name ? "Rename…" : "Name…", onSelect: onName, title: "Give it a name you can search for" });
    menu.push({ label: "Move to a folder…", onSelect: onMove, title: "Folders are only for finding things" });
    if (viewable) menu.push(...downloadMenu);
    menu.push({ label: "Delete", onSelect: onDelete, danger: true, title: running ? "Stop waiting for it and delete it" : "Put it in the bin; you can get it back from there" });
  } else if (tile.kind === "asset" && tile.assetId) {
    if (tile.selectable) {
      menu.push({ label: selected ? "Stop using as reference" : "Use as reference", onSelect: onSelect });
    }
    if (viewable) {
      menu.push(...opMenu);
      menu.push({ label: "Animate this", onSelect: onAnimate, title: "Make a clip that starts from this picture" });
      menu.push(...downloadMenu);
    }
    menu.push({ label: "Delete", onSelect: onDelete, danger: true, title: "Delete this image from the cast" });
  }
  return (
    <div
      className={clsx(
        "group relative rounded-lg overflow-hidden bg-ink-800 border transition",
        // A tile reached with the keyboard comes to rest below the pinned header, not under it.
        // (Scroll padding on the list would pull the page to the top whenever a header button gets focus.)
        "[@media(min-height:701px)]:[&_a]:scroll-mt-[var(--studio-head-h,0px)] [@media(min-height:701px)]:[&_button]:scroll-mt-[var(--studio-head-h,0px)]",
        small ? "aspect-square" : "aspect-9/16",
        selected || (selectMode && checked) ? "border-accent" : "border-ink-800 hover:border-ink-600",
        selectMode && "cursor-pointer"
      )}
      onClick={selectMode ? onToggleChecked : undefined}
      // Clips preview on hover with a mouse (a tap would start it behind the viewer).
      onPointerEnter={(e) => {
        if (e.pointerType !== "mouse") return;
        setHovered(true);
        videoRef.current?.play().catch(() => {});
      }}
      onPointerLeave={() => {
        setHovered(false);
        videoRef.current?.pause();
      }}
    >
      {url && (tile.imageUrl || smallUrl) && (
        <img
          src={smallUrl || url}
          onError={() => setFailedUrl(copyUrl)}
          alt={tile.label}
          loading="lazy"
          decoding="async"
          onLoad={(e) => {
            const im = e.currentTarget;
            if (tile.imageUrl && im.naturalWidth && im.naturalHeight) setWide(im.naturalWidth / im.naturalHeight > 0.62);
          }}
          // Small tiles keep the top of an upright picture, where faces are.
          className={clsx(
            "w-full h-full",
            tile.imageUrl && contain && !small ? "object-contain" : "object-cover",
            tile.imageUrl && small && "object-top",
            checker && "checker"
          )}
        />
      )}
      {plays && (
        <video
          ref={videoRef}
          // #t=0.1: iOS Safari shows the first frame instead of a blank tile.
          // Nothing is fetched until the tile comes near the screen.
          src={near ? `${tile.videoUrl}#t=0.1` : undefined}
          autoPlay={hovered}
          className={clsx("w-full h-full object-cover", !noSmall && "absolute inset-0")}
          muted
          loop
          playsInline
          preload="metadata"
        />
      )}
      {viewable && !selectMode && (
        // The whole tile opens the full-size viewer; the action buttons and
        // the favorite star sit above it. A link, so right-click, long-press
        // and Cmd/Ctrl-click still reach the file itself.
        <a
          href={tile.imageUrl || tile.videoUrl}
          data-view-key={tile.key}
          onClick={(e) => {
            if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
            e.preventDefault();
            videoRef.current?.pause();
            onOpen();
          }}
          className="absolute inset-0 cursor-zoom-in focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-accent"
          aria-label={`Open ${tile.label}`}
          title="Open full size"
        />
      )}
      {tile.videoUrl && !(small && keepOne) && (
        <span
          aria-hidden="true"
          className={clsx(
            "pointer-events-none absolute rounded-full bg-black/55 border border-white/30 text-white flex items-center justify-center transition md:group-hover:opacity-0",
            small ? "left-1.5 bottom-1.5 w-6 h-6 text-xs" : "left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 w-10 h-10 text-sm"
          )}
        >
          ▶
        </span>
      )}
      {!tile.imageUrl && !tile.videoUrl && (
        <div className="w-full h-full flex flex-col items-center justify-center gap-1 text-ink-400 text-xs p-3 text-center">
          <span title={tile.status}>{statusText || "Preview unavailable"}</span>
          {(failed || job?.status === "polling") && job?.error && <span className="text-xs line-clamp-4">{job.error}</span>}
        </div>
      )}

      {small && job?.favorite && (
        <span className="pointer-events-none absolute right-1.5 bottom-1 text-sm text-yellow-300 drop-shadow" aria-label="Favorite">
          ★
        </span>
      )}
      <div
        className={clsx(
          "pointer-events-none absolute inset-x-0 bottom-0 p-2 bg-linear-to-t from-black/85 to-transparent flex items-end gap-1",
          small && "hidden"
        )}
      >
        <div className="min-w-0 flex-1">
          <div className="text-xs text-white font-medium truncate">{tile.label}</div>
          <div className="text-xs text-ink-300 truncate">
            {tile.sub}
            {cost && (
              <span
                className="pointer-events-auto ml-1 text-ink-200"
                title={job?.cost_is_estimate ? "Estimated cost" : "Recorded cost"}
              >
                · {cost}
              </span>
            )}
          </div>
        </div>
        {job && !selectMode && (
          <button
            onClick={onFavorite}
            aria-pressed={Boolean(job.favorite)}
            aria-label={job.favorite ? "Unfavorite" : "Favorite"}
            title={job.favorite ? "Unfavorite" : "Favorite"}
            className={clsx(
              "pointer-events-auto shrink-0 w-6 h-6 pointer-coarse:size-11 pointer-coarse:-m-2 rounded-full text-sm leading-none flex items-center justify-center",
              job.favorite ? "text-yellow-300" : "text-ink-200 hover:text-white"
            )}
          >
            {job.favorite ? "★" : "☆"}
          </button>
        )}
        {job && selectMode && job.favorite && (
          <span className="shrink-0 text-sm text-yellow-300" aria-label="Favorite">
            ★
          </span>
        )}
      </div>

      {keepOne && !selectMode && (
        <button
          type="button"
          onClick={keepOne.keep}
          className={clsx(
            "absolute left-1/2 -translate-x-1/2 chip text-xs whitespace-nowrap bg-ink-900/90 hover:text-white",
            small ? "bottom-1 py-0.5 px-2 pointer-coarse:min-h-9" : "bottom-14"
          )}
          aria-label={`Keep this one and put the other ${keepOne.others} in the bin`}
          title={`Keep this one and put the other ${keepOne.others} in the bin (you can put them back). Starred ones stay.`}
        >
          {small ? "Keep" : "Keep this one"}
        </button>
      )}

      {tile.kind === "asset" && tile.selectable && (
        <button
          onClick={onSelect}
          aria-label={selected ? "Deselect reference" : "Use as reference"}
          aria-pressed={selected}
          className={clsx(
            "absolute top-2 left-2 w-7 h-7 pointer-coarse:w-9 pointer-coarse:h-9 rounded-full border text-xs flex items-center justify-center",
            selected
              ? "grad border-transparent text-ink-950"
              // Touch devices have no hover; show at 60% so it's discoverable,
              // then full opacity on hover for crisp desktop affordance.
              : "bg-black/60 border-ink-300 text-ink-100 opacity-60 group-hover:opacity-100 transition"
          )}
          title={selected ? "Selected as reference" : "Use as reference"}
        >
          {selected ? "✓" : "+"}
        </button>
      )}

      {selectMode && tile.jobId && (
        <input
          type="checkbox"
          checked={checked}
          onChange={onToggleChecked}
          onClick={(e) => e.stopPropagation()}
          aria-label={`Select ${tile.label}`}
          className="absolute top-2 right-2 w-5 h-5 accent-current"
        />
      )}

      {!selectMode && menu.length > 0 && (
        // One "⋯" button: on hover / focus with a mouse on wide screens, always
        // on touch screens and narrow windows.
        <div className={clsx("absolute", small ? "top-1 right-1" : "top-2 right-2")}>
          <TileMenu
            items={menu}
            label={`Actions for ${tile.label}`}
            className={clsx(
              "transition md:opacity-0 md:group-hover:opacity-100 md:focus-visible:opacity-100 pointer-coarse:opacity-100",
              small && "bg-black/35! border-transparent! pointer-coarse:w-9! pointer-coarse:h-9!"
            )}
          />
        </div>
      )}

      {tile.kind === "job" && (
        <div
          className={clsx(
            "absolute flex flex-col items-start gap-1 pointer-events-none",
            small ? "top-1 left-1 max-w-[calc(100%-3.25rem)]" : "top-2 left-2 max-w-[60%]"
          )}
        >
          {stack && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                stack.onToggle();
              }}
              aria-expanded={stack.open}
              aria-label={
                stack.open
                  ? `Show the ${stack.count} versions of ${tile.label} as one tile`
                  : `Show all ${stack.count} versions of ${tile.label}`
              }
              title={stack.open ? "Show these versions as one tile again" : `${stack.count} versions made from the same words. Tap to see them all.`}
              className={clsx(
                "pointer-events-auto chip text-xs py-0.5 bg-ink-900/85 hover:text-white pointer-coarse:min-h-9",
                stack.open && "chip-active"
              )}
            >
              {small ? `×${stack.count}${stack.open ? " ✕" : ""}` : `${stack.count} versions${stack.open ? " ✕" : ""}`}
            </button>
          )}
          {tile.status && tile.status !== "completed" && (
            <div
              className={clsx(
                "chip text-xs py-0.5 bg-ink-900/85",
                failed && "text-red-200 border-red-500/40"
              )}
              title={`Status: ${tile.status}`}
            >
              {statusText}
            </div>
          )}
          {job?.label && !small && (
            <div className="chip text-xs py-0.5 bg-ink-900/85 truncate max-w-full" title={job.label}>
              {job.label}
            </div>
          )}
          {job?.options?.join_note && !selectMode && !small && (
            <div
              className="chip text-xs py-0.5 bg-ink-900/85 text-amber-200 truncate max-w-full"
              title={job.options.join_note}
            >
              {job.options.join_note}
            </div>
          )}
          {ranOn && !selectMode && !small && (
            <div
              className="chip text-xs py-0.5 bg-ink-900/85 truncate max-w-full"
              title={`Picked ${job?.provider_model}. With the reference pictures, Sogni ${
                job?.status === "failed" ? "tried it" : "made it"
              } with ${job?.ran_on_name}.`}
            >
              {ranOn}
            </div>
          )}
          {fromText && !selectMode && !small && (
            <button
              type="button"
              onClick={onOpenSource}
              className="pointer-events-auto chip text-xs py-0.5 bg-ink-900/85 hover:text-white truncate max-w-full"
              title={job?.options?.continues_job_id ? "Show the clip this one continues" : "Show the picture this was made from"}
              aria-label={
                job?.options?.continues_job_id
                  ? `Show the clip this continues (${fromText})`
                  : `Show the original picture (${fromText})`
              }
            >
              {fromText}
            </button>
          )}
        </div>
      )}
    </div>
  );
}


function PromptBar({
  avatars,
  ingredients,
  imageModels,
  videoModels,
  selectedRefs,
  selectedAssets,
  load,
  folder,
  onCreated,
  onSheetCreated,
  onAddRefs,
  firstFrame,
  onClearFirstFrame,
  onReload,
}: {
  avatars: Avatar[];
  ingredients: Ingredient[];
  imageModels: ModelOption[];
  videoModels: VideoModelOption[];
  selectedRefs: number[];
  selectedAssets: Asset[];
  load: PromptLoad | null;
  /** The open folder: new work goes in it. */
  folder: Pick<StudioFolder, "id" | "name"> | null;
  onCreated: (j: StudioJob) => void;
  onSheetCreated: (res: { batch_ids: number[]; jobs: StudioJob[] }, avatarId: number) => void;
  onAddRefs: (assetIds: number[]) => void;
  firstFrame: FirstFrame | null;
  onClearFirstFrame: () => void;
  onReload: () => Promise<void> | void;
}) {
  const [outputKind, setOutputKind] = useState<"image" | "video_clip">("image");
  const [prompt, setPrompt] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [model, setModel] = useState<string>("");
  const [clipSeconds, setClipSeconds] = useState<number>(5);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [uploadOwner, setUploadOwner] = useState<string>("");
  const [avoid, setAvoid] = useState("");
  const [moreOpen, setMoreOpen] = useState(false);
  const [aspect, setAspect] = useState<StudioAspect>("");
  const [variations, setVariations] = useState(1);
  // Clips: ask the model for its own sound (shown for models that make sound).
  const [sound, setSound] = useState(true);
  const [sheetOpen, setSheetOpen] = useState(false);
  // On a phone the bar stays small until there is a prompt or it is opened.
  const [optionsOpen, setOptionsOpen] = useState(false);
  const promptRef = useRef<HTMLTextAreaElement>(null);
  const barRef = useRef<HTMLDivElement>(null);
  // On any screen the bar folds to one line once the results are scrolled,
  // and opens again when it is touched: the results get the room.
  const [folded, setFolded] = useState(false);
  // A short screen (the same 700 px as the header's rule) starts with it folded,
  // before the first paint.
  useLayoutEffect(() => {
    if (window.matchMedia("(max-height: 700px)").matches) setFolded(true);
  }, []);
  useEffect(() => {
    const list = document.querySelector<HTMLElement>("[data-studio-results]");
    if (!list) return;
    // Never below 0: Safari's elastic pull at the top reports negative positions.
    let from = Math.max(0, list.scrollTop);
    const onScroll = () => {
      const now = Math.max(0, list.scrollTop);
      if (now < from) from = now; // scrolling back up never folds it
      if (now - from > 48 && !barRef.current?.contains(document.activeElement)) setFolded(true);
    };
    list.addEventListener("scroll", onScroll, { passive: true });
    return () => list.removeEventListener("scroll", onScroll);
  }, []);
  // A model to select once the list for the (possibly new) output kind is
  // in place; otherwise switching kinds resets to that kind's first model.
  const wantModel = useRef<string | null>(null);

  // Reference pictures live in Cast, so an upload needs a target: the first
  // selected picture's character or scene, else the user picks one.
  useEffect(() => {
    if (uploadOwner) return;
    const next = assetsOwner(selectedAssets);
    if (next !== NOBODY) setUploadOwner(next);
  }, [selectedAssets, uploadOwner]);

  // A clip that starts from a picture: only models that can.
  const startsFromPicture = outputKind === "video_clip" && firstFrame !== null;
  // Clips are priced with sound while it's on.
  const clipModels = useMemo(() => soundPriced(videoModels, sound), [videoModels, sound]);
  const frameModels = useMemo(() => clipModels.filter((m) => m.first_frame), [clipModels]);
  const currentModels: ModelOption[] =
    outputKind === "image" ? imageModels : startsFromPicture ? frameModels : clipModels;
  // The Sound switch: only for a clip model that makes its own sound.
  const canSound = outputKind === "video_clip" && Boolean(videoModels.find((m) => m.id === model)?.supports_audio);
  // With reference pictures a Sogni picture model runs on one of Sogni's editors.
  const refIntent = outputKind === "image" ? pictureIntent(selectedAssets) : null;
  const refCount = refIntent ? selectedAssets.length : 0;
  useEffect(() => {
    // Reset to default when switching output kind so we don't carry a video
    // model into an image generation request; a starting picture keeps the
    // chosen model when it can start from one.
    const want = wantModel.current;
    if (want !== null && currentModels.length > 0) wantModel.current = null;
    if (want && currentModels.some((m) => m.id === want)) setModel(want);
    else if (firstFrame && currentModels.some((m) => m.id === model)) return;
    else setModel(currentModels[0]?.id || "");
  }, [outputKind, imageModels, videoModels, firstFrame?.kind, firstFrame?.id]);

  // "About $0.08" next to Generate: the picked model's rough price, times
  // the variations (images) or scaled to the clip length (priced per 5 s).
  const pickedModel = currentModels.find((m) => m.id === model);
  // With reference pictures a Sogni model runs as its Sogni editor, at that
  // editor's price; any other model's price text may say what it costs with them.
  const pickedEditor = editorFor(pickedModel, refIntent, refCount);
  const pickedPrice = pickedEditor ? editorPriceText(pickedEditor, refCount) : pickedModel?.price_text;
  const withRefs = outputKind === "image" && selectedRefs.length > 0;
  const unitPrice = modelPrice(pickedPrice, withRefs);
  const total =
    unitPrice === null ? null : outputKind === "image" ? unitPrice * variations : unitPrice * (clipSeconds / 5);
  const aboutText = total === null ? "" : total === 0 ? "Free" : `${priceWord(pickedPrice, withRefs) === "up to" ? "Up to" : "About"} ${usd(total)}`;
  // An editor is sent at most max_refs of the pictures.
  const unsent =
    pickedEditor && refCount > pickedEditor.max_refs ? ` · uses ${pickedEditor.max_refs} of your ${refCount} pictures` : "";
  const priceTitle = pickedPrice
    ? `${pickedEditor ? `${pickedEditor.name} (Sogni)` : pickedModel?.name}: ${pickedPrice}${
        outputKind === "image" && variations > 1 ? ` × ${variations}` : ""
      }${canSound ? (sound ? ", with sound" : ", no sound") : ""}${unsent}`
    : undefined;

  // Fill the bar from Remix or a preset.
  const apply = (p: Omit<PromptLoad, "nonce">) => {
    setPrompt(p.prompt);
    setAvoid(p.negative_prompt);
    if (p.negative_prompt) setMoreOpen(true);
    setAspect(p.aspect_ratio);
    if (p.duration_seconds) setClipSeconds(snapClipSeconds(p.duration_seconds));
    if (p.audio !== undefined) setSound(p.audio);
    if (p.outputKind !== outputKind) {
      wantModel.current = p.model;
      setOutputKind(p.outputKind);
    } else if (p.model && currentModels.some((m) => m.id === p.model)) {
      setModel(p.model);
    }
    setFolded(false);
    barRef.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    promptRef.current?.focus();
  };

  useEffect(() => {
    if (load) apply(load);
  }, [load?.nonce]);

  // Tell the page how tall this bar is (it grows with the prompt and its extra rows),
  // so the tile list above can keep its last row clear of it.
  useEffect(() => {
    const el = barRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const root = document.documentElement;
    const ro = new ResizeObserver(() => root.style.setProperty("--studio-bar-h", `${el.offsetHeight}px`));
    ro.observe(el);
    return () => {
      ro.disconnect();
      root.style.removeProperty("--studio-bar-h");
    };
  }, []);

  const applyPreset = (p: PromptPreset) =>
    apply({
      outputKind: p.kind === "video" ? "video_clip" : "image",
      prompt: p.prompt,
      negative_prompt: p.negative_prompt,
      model: p.model,
      aspect_ratio: p.aspect_ratio,
    });

  const isImage = outputKind === "image";

  // Who a generation is for: whoever the reference pictures or the starting
  // picture belong to, else nobody. A pick in "For" wins until those change,
  // and Remix brings back who its result was for.
  // An owner that isn't in Cast (deleted) counts as nobody.
  const refsOwner = assetsOwner(selectedAssets);
  const guess = refsOwner !== NOBODY ? refsOwner : (startsFromPicture && firstFrame?.owner) || NOBODY;
  const [forPick, setForPick] = useState<string | null>(null);
  const loaded = useRef<number | null>(null);
  useEffect(() => {
    const fresh = load !== null && load.nonce !== loaded.current;
    loaded.current = load?.nonce ?? null;
    setForPick((fresh && load.owner) || null);
  }, [guess, load]);
  const wanted = forPick ?? guess;
  const forOwner = ownerName(wanted, avatars, ingredients) !== null ? wanted : NOBODY;
  const owner = parseOwner(forOwner);
  // A sheet is always of a character: the one this is for, else the newest (its window names them).
  const sheetAvatar =
    owner.kind === "avatar"
      ? avatars.find((a) => a.id === owner.id) || null
      : owner.kind === "none"
      ? avatars[0] || null
      : null;

  const submit = async () => {
    if (!prompt.trim()) return;
    if (startsFromPicture && frameModels.length === 0) {
      setError("None of your video models can start from a picture. Remove the picture or add a model that can.");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const frame =
        startsFromPicture && firstFrame
          ? firstFrame.kind === "job"
            ? { first_frame_job_id: firstFrame.id }
            : { first_frame_asset_id: firstFrame.id }
          : {};
      const body = {
        owner_kind: owner.kind,
        owner_id: owner.id,
        folder_id: folder?.id ?? null,
        prompt,
        reference_asset_ids: selectedRefs,
        aspect_ratio: aspect || null,
        ...(avoid.trim() ? { negative_prompt: avoid.trim() } : {}),
        ...(model ? { model } : {}),
        // A model that makes no sound gets the default, so Try another model can add it.
        ...(outputKind === "video_clip"
          ? { duration_seconds: clipSeconds, ...frame, audio: !canSound || sound }
          : { variations }),
      };
      const job =
        outputKind === "image"
          ? await api.generateImage(body)
          : await api.generateClip(body);
      onCreated(job);
      setPrompt("");
      if (startsFromPicture) onClearFirstFrame();
    } catch (e: any) {
      // A refusal (e.g. the safety check, a model that can't start from a
      // picture) comes back as the server's own sentence.
      setError(errorText(e, "Generation failed"));
      // Queue down (503): the jobs were stored as failed; show them.
      // Not found (404): a folder, character or scene was deleted elsewhere.
      if (e instanceof ApiError && (e.status === 503 || e.status === 404)) onReload();
    } finally {
      setSubmitting(false);
    }
  };

  // Uploads a single file to the chosen owner. Throws on failure so the
  // Dropzone can flag it red. Auto-selects the resulting asset as a reference
  // via `onAddRefs` so the user can immediately hit Generate.
  const uploadRef = async (file: File): Promise<Asset> => {
    if (!uploadOwner) throw new Error("Pick a cast member to attach uploads to");
    const [kind, idStr] = uploadOwner.split(":");
    const id = Number(idStr);
    const asset =
      kind === "avatar"
        ? await api.uploadAvatarAsset(id, file, "reference_sheet", true)
        : await api.uploadIngredientAsset(id, file, "reference", true);
    onAddRefs([asset.id]);
    return asset;
  };

  const inUse = Boolean(prompt.trim() || avoid.trim()) || startsFromPicture || uploadOpen || moreOpen;
  const small = !inUse && !optionsOpen;
  // Folded: only the words and Generate show. Never while it holds something.
  const tucked = folded && !inUse && selectedRefs.length === 0;

  return (
    <div
      ref={barRef}
      data-folded={tucked || undefined}
      // Opens on a finished tap or on focus, never while the finger is still down:
      // the row would move under it.
      onFocusCapture={() => setFolded(false)}
      onClickCapture={() => setFolded(false)}
      className="fixed bottom-0 left-0 md:left-56 right-0 z-10 bg-ink-900/95 border-t border-ink-800 backdrop-blur-sm"
    >
      <div className={clsx("max-w-5xl mx-auto px-3 sm:px-6", tucked ? "py-1.5" : "py-3")}>
        {selectedRefs.length > 0 && (
          <div className="mb-2 flex flex-wrap gap-1.5 text-xs text-ink-300">
            <span>References:</span>
            {selectedAssets.map((a) => (
              <span key={a.id} className="chip py-0.5 text-xs">
                {a.owner_kind === "avatar" ? "Char" : "Scene"} #{a.id} · {a.asset_type}
              </span>
            ))}
            {pickedEditor && (
              <span className="text-ink-400 self-center">With these pictures, Sogni runs {pickedEditor.name}.</span>
            )}
          </div>
        )}

        {startsFromPicture && firstFrame && (
          <div className="mb-2 flex flex-wrap items-center gap-2 text-xs text-ink-300">
            <span className="chip py-0.5 pl-0.5 pr-1 text-xs flex items-center gap-1.5">
              <img
                src={firstFrame.thumbUrl}
                alt=""
                className="w-6 h-6 rounded-full object-cover"
              />
              <span>Starts from: {firstFrame.label}</span>
              <button
                type="button"
                onClick={onClearFirstFrame}
                className="w-6 h-6 rounded-full text-ink-300 hover:text-white hover:bg-white/10"
                aria-label="Remove the starting picture"
                title="Remove the starting picture"
              >
                ✕
              </button>
            </span>
            {frameModels.length === 0 ? (
              <span className="text-amber-200">
                None of your video models can start from a picture. Pick one in{" "}
                <a href="/settings#models" className="underline">
                  Settings → Models
                </a>
                .
              </span>
            ) : (
              <span className="text-ink-400">Only models that can start from a picture are listed.</span>
            )}
          </div>
        )}

        {uploadOpen && (
          <div className="card p-3 mb-2 space-y-2">
            <div className="flex items-center gap-2 text-xs text-ink-300">
              <span className="font-medium text-ink-200">Upload references to</span>
              <select
                className="input text-xs py-1 flex-1 max-w-xs"
                value={uploadOwner}
                onChange={(e) => setUploadOwner(e.target.value)}
              >
                <option value="" disabled>
                  — pick a cast member —
                </option>
                {avatars.length > 0 && <optgroup label="Characters">
                  {avatars.map((a) => (
                    <option key={`av-${a.id}`} value={`avatar:${a.id}`}>{a.name}</option>
                  ))}
                </optgroup>}
                {ingredients.length > 0 && <optgroup label="Ingredients">
                  {ingredients.map((i) => (
                    <option key={`ing-${i.id}`} value={`ingredient:${i.id}`}>
                      {i.name} ({i.kind})
                    </option>
                  ))}
                </optgroup>}
              </select>
              <button
                type="button"
                onClick={() => setUploadOpen(false)}
                className="text-ink-400 hover:text-ink-100 text-xs"
                aria-label="Close upload tray"
              >
                ✕
              </button>
            </div>
            <Dropzone
              disabled={!uploadOwner}
              hint={
                uploadOwner
                  ? "HEIC/PNG/JPEG/WebP up to 50 MB. Uploaded assets auto-attach as references for your next generation."
                  : avatars.length + ingredients.length === 0
                  ? "Create a cast member first (Cast → New)."
                  : "Pick a target above."
              }
              onUpload={uploadRef}
              onSettled={() => onReload()}
            />
          </div>
        )}

        {/* Phones: the prompt gets its own full-width row; the controls wrap under it. */}
        <div className="card flex flex-wrap items-center gap-2 p-2">
          <button
            onClick={() => {
              // A picture to start from only applies to clips.
              if (outputKind === "video_clip" && firstFrame) onClearFirstFrame();
              setOutputKind(outputKind === "image" ? "video_clip" : "image");
            }}
            className="chip text-xs"
            title="Toggle output kind"
          >
            {outputKind === "image" ? "Image" : "Video"}
          </button>
          {!inUse && !tucked && (
            <button
              type="button"
              onClick={() => setOptionsOpen((v) => !v)}
              className="chip text-xs sm:hidden"
              aria-expanded={optionsOpen}
              aria-controls="studio-options"
            >
              Options
            </button>
          )}
          <div id="studio-options" className={clsx(tucked ? "hidden" : "contents", small && "max-sm:hidden")}>
          {outputKind === "video_clip" && (
            <select
              value={clipSeconds}
              onChange={(e) => setClipSeconds(Number(e.target.value))}
              className="chip text-xs bg-ink-800"
              title="Clip length (the model snaps it to the nearest length it supports)"
              aria-label="Clip length"
            >
              {CLIP_SECONDS.map((n) => (
                <option key={n} value={n}>
                  {n}s
                </option>
              ))}
            </select>
          )}
          {currentModels.length > 0 && (
            <select
              value={model}
              onChange={(e) => setModel(e.target.value)}
              className="chip text-xs bg-ink-800 max-w-[180px] truncate"
              title="Provider model"
              aria-label="Provider model"
            >
              <ModelOptions models={currentModels} intent={refIntent} count={refCount} />
            </select>
          )}
          {canSound && (
            <button
              type="button"
              onClick={() => setSound((v) => !v)}
              className="chip text-xs"
              aria-pressed={sound}
              title={
                sound
                  ? "The model makes the clip's own sound. Click for a silent clip."
                  : "A silent clip. Click to have the model make its own sound."
              }
            >
              {sound ? "Sound on" : "Sound off"}
            </button>
          )}
          <select
            value={aspect}
            onChange={(e) => setAspect(asAspect(e.target.value))}
            className="chip text-xs bg-ink-800"
            title="Aspect ratio. Auto: pictures for a scene 16:9, other pictures 9:16; clips use the model's own"
            aria-label="Aspect ratio"
          >
            {ASPECTS.map((a) => (
              <option key={a.id || "auto"} value={a.id}>
                {a.label}
              </option>
            ))}
          </select>
          {isImage && (
            <select
              value={variations}
              onChange={(e) => setVariations(Number(e.target.value))}
              className="chip text-xs bg-ink-800"
              title="How many images to make from this prompt. Each one costs the same as a single image."
              aria-label="Variations"
            >
              {[1, 2, 3, 4].map((n) => (
                <option key={n} value={n}>
                  {n === 1 ? "1 image" : `${n} images`}
                </option>
              ))}
            </select>
          )}
          <label
            className="chip text-xs"
            title="Who this is for. You can save a picture to a character or scene later."
          >
            For
            <select
              value={forOwner}
              onChange={(e) => setForPick(e.target.value)}
              className="bg-ink-800 text-ink-100 max-w-[130px] truncate"
              aria-label="Who this is for"
            >
              <OwnerOptions avatars={avatars} ingredients={ingredients} />
            </select>
          </label>
          {folder && (
            <span className="chip text-xs" title="New work goes in the open folder">
              Saves to <span className="max-w-[130px] truncate text-ink-100">{folder.name}</span>
            </span>
          )}
          {sheetAvatar && (
            <button
              type="button"
              onClick={() => setSheetOpen(true)}
              className="chip text-xs"
              title={`Make front, side, back and other views of ${sheetAvatar.name} that match their pictures`}
            >
              Character sheet…
            </button>
          )}
          <PresetsMenu
            current={() => ({
              kind: isImage ? "image" : "video",
              prompt,
              negative_prompt: avoid.trim(),
              model,
              aspect_ratio: aspect,
            })}
            onApply={applyPreset}
          />
          <button
            type="button"
            onClick={() => setMoreOpen((v) => !v)}
            className="chip text-xs"
            aria-expanded={moreOpen}
            aria-controls="studio-more-row"
            title="Things to avoid in this generation"
          >
            {avoid.trim() ? "Avoid •" : "Avoid"}
          </button>
          <button
            type="button"
            onClick={() => setUploadOpen((v) => !v)}
            className="chip text-xs"
            title="Upload reference images and auto-attach them to this generation"
            aria-pressed={uploadOpen}
            aria-label="Upload reference images"
          >
            📎
          </button>
          </div>
          <AutoTextarea
            ref={promptRef}
            aria-label="Prompt"
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            placeholder="What do you want to create?"
            className={clsx(
              "flex-1 min-w-0 bg-transparent outline-hidden text-sm leading-5 px-2 py-2",
              // Folded, the words share the one line with the buttons.
              !tucked && "basis-full order-first"
            )}
            onKeyDown={(e) => {
              // Enter makes it, Shift+Enter adds a line. While an input method is still
              // composing a word (Japanese, Chinese, Korean…), Enter picks the word instead.
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                submit();
              }
            }}
          />
          <EnhanceButton
            className={clsx(tucked ? "hidden" : "contents", small && "max-sm:hidden")}
            text={prompt}
            kind={isImage ? "image" : "video"}
            model={model || null}
            disabled={submitting}
            onUse={(t) => {
              setPrompt(t);
              promptRef.current?.focus();
            }}
          />
          {aboutText && (
            <span
              className="text-xs text-ink-300 ml-auto sm:ml-0 whitespace-nowrap"
              title={priceTitle}
              aria-label={`Rough cost: ${aboutText}`}
            >
              {aboutText}
            </span>
          )}
          <button
            onClick={submit}
            disabled={submitting || !prompt.trim() || (startsFromPicture && frameModels.length === 0)}
            className="btn-primary text-sm disabled:opacity-50 ml-auto sm:ml-0"
            title={
              isImage && variations > 1
                ? `Makes ${variations} images: about ${variations}× the cost of one`
                : undefined
            }
          >
            {submitting ? "…" : isImage && variations > 1 ? `Generate ×${variations} →` : "Generate →"}
          </button>
          {moreOpen && (
            <div id="studio-more-row" className="basis-full flex flex-wrap items-center gap-2 px-2 pt-1">
              <label htmlFor="studio-avoid" className="text-xs text-ink-300">
                Avoid
              </label>
              <input
                id="studio-avoid"
                value={avoid}
                onChange={(e) => setAvoid(e.target.value)}
                maxLength={1000}
                placeholder="e.g. text overlays, crowds, cartoon look"
                className="input text-xs py-1 flex-1 min-w-[12rem]"
              />
              <span className="text-xs text-ink-400 basis-full">
                Your defaults from{" "}
                <a href="/settings#prompting" className="underline">
                  Settings → Prompting
                </a>{" "}
                are added automatically.
              </span>
            </div>
          )}
        </div>
        {error && <div className="text-xs text-accent mt-2">{error}</div>}
        {sheetOpen && sheetAvatar && (
          <CharacterSheetDialog
            avatar={sheetAvatar}
            folderId={folder?.id}
            models={imageModels}
            defaultModel={isImage ? model : imageModels[0]?.id || ""}
            onClose={() => setSheetOpen(false)}
            onCreated={(res) => {
              setSheetOpen(false);
              onSheetCreated(res, sheetAvatar.id);
            }}
          />
        )}
      </div>
    </div>
  );
}
