// Studio's date headings. Run: node --experimental-strip-types tests/days.mjs
import assert from "node:assert/strict";

process.env.TZ = "America/New_York";
const { byDay, dayText, serverDate } = await import("../src/lib/days.ts");

// A server time without a zone is UTC.
assert.equal(serverDate("2026-12-24T03:30:00").getTime(), Date.UTC(2026, 11, 24, 3, 30));
assert.equal(serverDate("2026-12-24T03:30:00Z").getTime(), Date.UTC(2026, 11, 24, 3, 30));
assert.equal(serverDate("2026-12-24T03:30:00+02:00").getTime(), Date.UTC(2026, 11, 24, 1, 30));
assert.equal(serverDate(""), null);
assert.equal(serverDate("soon"), null);

// The day is this device's: 03:30 UTC is still the evening before in New York.
const now = serverDate("2026-12-24T15:00:00");
assert.equal(dayText(serverDate("2026-12-24T05:00:00"), now), "Today");
assert.equal(dayText(serverDate("2026-12-24T03:30:00"), now), "Yesterday");
assert.match(dayText(serverDate("2026-12-21T15:00:00"), now), /21/);
assert.doesNotMatch(dayText(serverDate("2026-12-21T15:00:00"), now), /2026/);
assert.match(dayText(serverDate("2025-12-21T15:00:00"), now), /2025/);
// Across the clock change (23 hours) yesterday is still yesterday.
assert.equal(dayText(serverDate("2026-03-08T06:00:00"), serverDate("2026-03-09T04:30:00")), "Yesterday");

// Neighbours of one day go together, in the order given.
const rows = ["2026-12-24T14:00:00", "2026-12-24T06:00:00", "2026-12-23T20:00:00", null, "2026-12-24T07:00:00"];
const groups = byDay(rows, (r) => r, now);
assert.deepEqual(groups.map((g) => [g.day, g.items.length]), [["Today", 2], ["Yesterday", 1], ["", 1], ["Today", 1]]);
assert.deepEqual(groups.flatMap((g) => g.items), rows);
console.log("days: ok");
