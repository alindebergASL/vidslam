// Studio's stacks and headings. Run: node --experimental-strip-types tests/studio_layout.mjs
import assert from "node:assert/strict";

const { byName, namedFirst, stackKey, stacks } = await import("../src/lib/studioLayout.ts");

const job = (over = {}) => ({ status: "completed", output_kind: "image", prompt: "a lake", aspect_ratio: "9:16",
  provider_model: "m", folder_id: null, ...over });

// Versions of one request share a key; anything that differs doesn't.
const k = stackKey(job(), "nobody");
assert.equal(stackKey(job({ favorite: true }), "nobody"), k);
for (const other of [{ prompt: "a lake at dusk" }, { output_kind: "video_clip" }, { aspect_ratio: "16:9" },
  { provider_model: "n" }, { folder_id: 3 }, { negative_prompt: "boats" }, { reference_asset_ids: [4] }])
  assert.notEqual(stackKey(job(other), "nobody"), k);
assert.notEqual(stackKey(job(), "avatar:1"), k);
// The same reference pictures in another order are the same request.
assert.equal(stackKey(job({ reference_asset_ids: [9, 4] }), "x"), stackKey(job({ reference_asset_ids: [4, 9] }), "x"));
// Clips: the same motion words from another starting picture, or at another length, are different clips.
const clip = (over = {}) => job({ output_kind: "video_clip", duration_seconds: 5, first_frame_job_id: 7, ...over });
const c = stackKey(clip(), "nobody");
assert.equal(stackKey(clip(), "nobody"), c);
for (const other of [{ first_frame_job_id: 8 }, { first_frame_job_id: null, first_frame_asset_id: 7 }, { duration_seconds: 10 }])
  assert.notEqual(stackKey(clip(other), "nobody"), c);
// A picture's length field says nothing about it.
assert.equal(stackKey(job({ duration_seconds: 10 }), "nobody"), stackKey(job({ duration_seconds: 5 }), "nobody"));
// Never stacked: still being made, failed, an operation's result, no words.
for (const never of [{ status: "pending" }, { status: "failed" }, { operation: "upscale" }, { prompt: " " }])
  assert.equal(stackKey(job(never), "nobody"), null);
assert.equal(stackKey(undefined, "nobody"), null);

// Only neighbours stack, and keyless items stay alone.
const items = ["a1", "a2", "b1", "a3", "-1", "-2", "c1", "c2", "c3"];
const key = (s) => (s[0] === "-" ? null : s[0]);
assert.deepEqual(stacks(items, key), [["a1", "a2"], ["b1"], ["a3"], ["-1"], ["-2"], ["c1", "c2", "c3"]]);
assert.deepEqual(stacks([], key), []);

// A clip with sound and one without aren't versions of each other; nor is one in the bin of one that isn't.
const clipOf = (over) => job({ output_kind: "video_clip", duration_seconds: 5, ...over });
assert.notEqual(stackKey(clipOf({ audio: true }), "nobody"), stackKey(clipOf({ audio: false }), "nobody"));
assert.equal(stackKey(clipOf({ audio: true }), "nobody"), stackKey(clipOf({ audio: true }), "nobody"));
assert.notEqual(stackKey(job({ binned_at: "2026-12-01T00:00:00" }), "nobody"), stackKey(job(), "nobody"));

// A named one stands alone, in front of the others of its stack, which still stack.
assert.equal(stackKey(job({ name: "Final" }), "nobody"), null);
const isNamed = (s) => s.endsWith("*");
const inOrder = namedFirst(["a1", "a2*", "a3", "b1", "-1*", "c1*", "c2"], key, isNamed);
assert.deepEqual(inOrder, ["a2*", "a1", "a3", "b1", "-1*", "c1*", "c2"]);
assert.deepEqual(stacks(inOrder, (s) => (isNamed(s) ? null : key(s))), [["a2*"], ["a1", "a3"], ["b1"], ["-1*"], ["c1*"], ["c2"]]);

// Headings by name: the group for nothing comes last, order inside is kept.
const names = { m: "Maya", z: "zoe", a: "Ada", n: "Maya" };
const group = (s) => (s ? { key: s[0], name: names[s[0]] } : null);
const who = byName(["m2", "z1", "", "m1", "a1"], group, "Not assigned");
assert.deepEqual(who.map((g) => g.name), ["Ada", "Maya", "zoe", "Not assigned"]);
assert.deepEqual(who[1].items, ["m2", "m1"]);
assert.deepEqual(byName([], group, "rest"), []);
// Two characters with the same name keep a heading each.
assert.deepEqual(byName(["m1", "n1", "m2"], group, "-").map((g) => [g.key, g.items]), [["m", ["m1", "m2"]], ["n", ["n1"]]]);

// What was just made stands before the oldest results: its day can come twice, and each heading has its own key.
const { ownKeys } = await import("../src/lib/studioLayout.ts");
assert.deepEqual(ownKeys([{ key: "day-Today" }, { key: "day-Mon" }, { key: "day-Today" }, { key: "day-Today" }]).map((s) => s.key),
  ["day-Today", "day-Mon", "day-Today-1", "day-Today-2"]);

// Where someone was: kept as it is; anything that isn't right is the start's, on its own.
const { readSpot, START } = await import("../src/lib/studioPlace.ts");
const spot = { view: "clips", castKind: "scenes", favorites: true, owner: "avatar:3", place: 7 };
assert.deepEqual(readSpot(JSON.stringify(spot)), spot);
assert.equal(readSpot(JSON.stringify({ ...spot, owner: "none:0" })).owner, "none:0");
assert.equal(readSpot(JSON.stringify({ ...spot, place: "unsorted" })).place, "unsorted");
assert.deepEqual(readSpot(JSON.stringify({ ...spot, place: "bin" })), { ...spot, place: "all" });
for (const raw of [null, "", "{", "null", "3", "[]", '"clips"']) assert.deepEqual(readSpot(raw), START);
for (const bad of [{ view: "x" }, { castKind: 1 }, { favorites: "yes" }, { owner: "avatar:0" }, { owner: "avatar:3; x" },
  { place: -1 }, { place: 1.5 }, { place: "7" }, { place: null }]) {
  const [k] = Object.keys(bad);
  assert.deepEqual(readSpot(JSON.stringify({ ...spot, ...bad })), { ...spot, [k]: START[k] });
}

console.log("studio layout: ok");
