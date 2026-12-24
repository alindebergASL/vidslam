// A story's pictures stay with their chapters. Run:
// node --experimental-strip-types tests/story_pictures.mjs
import assert from "node:assert/strict";

const { carryPicks } = await import("../src/lib/storyPictures.ts");
const names = (...t) => t.map((title, index) => ({ index, title }));
const carry = (before, now) => carryPicks({ 0: "a", 1: "b" }, names(...before), names(...now));

assert.deepEqual(carry(["The cabin", "Morning"], ["Prologue", "The cabin", "Morning"]), { 1: "a", 2: "b" });
assert.deepEqual(
  carry(["Chapter 1: The cabin", "Chapter 2: Morning"], ["Chapter 1: Prologue", "Chapter 2: The cabin", "Chapter 3: Morning"]),
  { 1: "a", 2: "b" }
);
assert.deepEqual(carry(["A", "B", "C"], ["C", "A"]), { 1: "a" });
assert.deepEqual(carry(["Rain", "Rain"], ["Rain", "Rain"]), { 0: "a", 1: "b" });
assert.deepEqual(carry(["A", "Bee"], ["A", "Bea"]), { 0: "a", 1: "b" });
console.log("story pictures: ok");
