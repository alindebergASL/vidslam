// Studio's stacks and headings. Run: node --experimental-strip-types tests/studio_layout.mjs
import assert from "node:assert/strict";

const { byName, cover, stackKey, stacks } = await import("../src/lib/studioLayout.ts");

const job = (over = {}) => ({ status: "completed", output_kind: "image", prompt: "a lake", aspect_ratio: "9:16",
  provider_model: "m", folder_id: null, ...over });

// Versions of one request share a key; anything that differs doesn't.
const k = stackKey(job(), "nobody");
assert.equal(stackKey(job({ favorite: true }), "nobody"), k);
for (const other of [{ prompt: "a lake at dusk" }, { output_kind: "video_clip" }, { aspect_ratio: "16:9" },
  { provider_model: "n" }, { folder_id: 3 }]) assert.notEqual(stackKey(job(other), "nobody"), k);
assert.notEqual(stackKey(job(), "avatar:1"), k);
// Never stacked: still being made, failed, an operation's result, no words.
for (const never of [{ status: "pending" }, { status: "failed" }, { operation: "upscale" }, { prompt: " " }])
  assert.equal(stackKey(job(never), "nobody"), null);
assert.equal(stackKey(undefined, "nobody"), null);

// Only neighbours stack, and keyless items stay alone.
const items = ["a1", "a2", "b1", "a3", "-1", "-2", "c1", "c2", "c3"];
const key = (s) => (s[0] === "-" ? null : s[0]);
assert.deepEqual(stacks(items, key), [["a1", "a2"], ["b1"], ["a3"], ["-1"], ["-2"], ["c1", "c2", "c3"]]);
assert.deepEqual(stacks([], key), []);

assert.equal(cover(["x", "y*", "z*"], (s) => s.endsWith("*")), "y*");
assert.equal(cover(["x", "y"], () => false), "x");

// Headings by name: the group for nothing comes last, order inside is kept.
const who = byName(["m2", "z1", "", "m1", "a1"], (s) => (s ? { m: "Maya", z: "zoe", a: "Ada" }[s[0]] : ""), "Not assigned");
assert.deepEqual(who.map((g) => g.name), ["Ada", "Maya", "zoe", "Not assigned"]);
assert.deepEqual(who[1].items, ["m2", "m1"]);
assert.deepEqual(byName([], () => "x", "rest"), []);

console.log("studio layout: ok");
