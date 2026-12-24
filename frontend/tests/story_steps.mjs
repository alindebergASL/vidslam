// Where an audio story's page opens, and what counts as done. Run:
// node --experimental-strip-types tests/story_steps.mjs
import assert from "node:assert/strict";

const { madeLabel, startStep, stepDone, stepOf } = await import("../src/lib/storySteps.ts");
const at = (made, total, audio = "", video = "") => ({ script: true, clips: { made, total }, audio, video });

assert.equal(startStep("draft", { script: false }), "write");
assert.equal(startStep("scripting", at(4, 4, "ready", "ready")), "write");
assert.equal(startStep("generating", { script: true }), "voices");
assert.equal(startStep("rendering", { script: true }), "audio");
assert.equal(startStep("ready", { script: true }), null, "not known yet");
assert.equal(startStep("ready", { script: true, clips: { made: 4, total: 4 }, audio: "" }), null);
assert.equal(startStep("ready", at(0, 4)), "write", "a new script is there to read");
assert.equal(startStep("ready", at(2, 4)), "voices");
assert.equal(startStep("ready", at(4, 4)), "audio");
assert.equal(startStep("ready", at(4, 4, "old", "old")), "audio");
assert.equal(startStep("ready", at(4, 4, "ready")), "video");
assert.equal(startStep("ready", at(4, 4, "ready", "ready")), "video");
assert.ok(!stepDone("voices", at(0, 0)) && stepDone("voices", at(4, 4)) && !stepDone("audio", at(4, 4, "old")));
assert.equal(stepOf("video"), "video");
assert.equal(stepOf("publish"), null);
assert.equal(madeLabel("ready", "video"), "Video made");
assert.equal(madeLabel("generating", "video"), null, "a running job says what it is doing");
assert.equal(madeLabel("ready", ""), null);
console.log("story steps: ok");
