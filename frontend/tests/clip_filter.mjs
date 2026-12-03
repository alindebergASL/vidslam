// Unit test for src/lib/clipFilter.ts: the Clips panel's chapter filter
// shows the story's music (chapter 0) and a preset bed (the first chapter),
// which play through the whole story, under every chapter.
//
// Usage:  node --experimental-strip-types frontend/tests/clip_filter.mjs
// Exits non-zero on any failure.

import assert from 'node:assert/strict';
import { playsThroughout, shownInPanel } from '../src/lib/clipFilter.ts';

const voice = { key: 'v', chapter: 2, lines: [7], state: 'done' };
const sfx = { key: 's', chapter: 1, lines: [4], state: 'flagged' };
const bed = { key: 'b', chapter: 1, lines: [3, 9], state: 'done' };
const music = { key: 'music', chapter: 0, lines: [], state: 'missing' };
const preset = { key: 'bedpreset-rain', chapter: 1, lines: [], state: 'flagged', preset: true };
const all = [voice, sfx, bed, music, preset];
const shown = (chapter, onlyFlagged = false) =>
  all.filter((b) => shownInPanel(b, chapter, onlyFlagged)).map((b) => b.key);

assert.deepEqual(all.map(playsThroughout), [false, false, false, true, true]);
assert.deepEqual(shown('all'), ['v', 's', 'b', 'music', 'bedpreset-rain']);
// Chapter 2: its own line, and what plays throughout.
assert.deepEqual(shown(2), ['v', 'music', 'bedpreset-rain']);
// Chapter 1: its cues, the music, and the preset bed once.
assert.deepEqual(shown(1), ['s', 'b', 'music', 'bedpreset-rain']);
// "Only flagged" still applies to them.
assert.deepEqual(shown(2, true), ['bedpreset-rain']);
assert.deepEqual(shown('all', true), ['s', 'bedpreset-rain']);

console.log('clip_filter: ok');
