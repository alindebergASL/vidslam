# Light that follows the voice: second trial

S = the share of a lamp's light (linear) that goes away in a silence, where its light falls fully. L = relative luminance, 0..1.
All samples: the same 39.7 s, 5 spoken lines (flite), silences of 1.5 to 5.3 s, 1920x1080, 30 fps, 1 s GOPs, x264 veryfast crf 22.
Run: `. src/env.sh; $PY src/run.py NAME PICTURE still|quick|sentence|slow|passage|untied S [sway=0.6 to=samples ...]`, meter: `/usr/bin/python3 src/meter.py --from 3 --to 36 --at x,y FILE`.

## Verdict
Safe and nearly free, but as a *voice* effect it is closer to a gimmick than to a feature. Strong enough to be read as "the lamp listens"
(S 0.5 in 1 s) it is a pulse. Calm enough for a sleep story (S 0.25 over 3 s) it is hard to notice, and I have no evidence that a viewer
would connect it with the voice. In a story with many pauses, `sentence` moves the light 160 times an hour, `slow` 45.
Not as a default. If kept: an optional, `slow`, S 0.20 to 0.25, off when the night begins (each new sentence brightens the room, the
opposite of what a sleeper needs). The owner can test it: lamp_sentence_S25 against lamp_untied_S25 (same moves, 6 s off the voice). If he
cannot say which is which, drop the voice and keep at most a slow light.

## The finder (src/lamps.py, Pillow only, 0.01 s, at most 0.16 s)
The lab's find_light always answers: a beach, a white wall's floor, an oval the size of a face, a vase and a moon all "had a lamp".
Here a lamp = a small bright warm patch in a dark picture whose surroundings are lit by it on most sides. Otherwise "none" + the reason, and
then no light mask (checked: hills_no_lamp.mp4 was byte for byte the still video).
- 15 drawn pictures with known answers: all right (8 none, 7 with 1 to 3 lamps). They were also used for tuning. Ten variants of each
  (darker, lighter, cropped, mirrored, blurred, small): 137 of 150. 11 misses leave the picture still; 2 are wrong (a sunset darkened to
  0.6 and 0.8 was taken for a lamp).
- Photos (Unsplash through picsum.photos): 400 to tune, then 593 never used: 5 of 593 wrong on the first run (lioness's face, lit wall, sun in
  trees, aurora, sunny arcade). After a second tuning with those: 5 of 993 (stills/finder_photos_all_five_yes.png), no longer an unseen set.
- It was not shown to find lamps in REAL pictures: none of the 5 held-out photos I had labelled from thumbnails "lamp" was found. Seen larger,
  one of them shows no lamp at all and only one (a bonfire) has one clear light. Streets, strings of lights, towns and white street lamps
  are refused on purpose or by the white rule.
- Not tried: the app's own AI pictures (none at hand). Cheap second lock: also ask that the picture's prompt names a lamp, candle, fire, window.

## The path
- The lab reads the loudness of the mix. With only wind under the voice: 36 of 40 seconds right. With a steady synthetic chord at about -26 or
  -20 dB under it: 18 of 40, chance. The app knows when each line starts and ends; from those events: 34 (sentence), 32 (slow).
- The lab moves one step per GOP and eases each: the light stops at every second. Here one ease over the whole move.
- `quick` dips for 1 s in a 1.5 s breath: that is the pulse to avoid. So silences under 2.5 s (sentence) or 4.5 s (slow) do not count.
- First `slow` (4 s up, 4 s down) never moved in this story: 5 s silences have no room for it. 3 s + 3 s fits.

## Brightness, 3 to 36 s (lit = the 320x320 px round the lamp; 1s = largest change within a second)
| file | lit L min..max | lit 1s | whole 1s | worst 64 px block 1s | steepest, % of itself per s | turns/min of 2% |
|---|---|---|---|---|---|---|
| first trial "still" (3 to 27 s) | .094-.120 | .020 | .002 | .050 | 32 | 100 |
| first trial half | .065-.164 | .055 | .006 | .121 | 63 | 63 |
| first trial full | .041-.214 | .106 | .011 | .223 | 122 | 63 |
| lamp_quick_S50_bad | .253-.341 | .088 | .010 | .131 | 41 | 15 |
| lamp_sentence_S25 | .288-.331 | .028 | .003 | .043 | 10 | 9 |
| lamp_slow_S25 | .289-.331 | .020 | .002 | .031 | 7 | 9 |
| lanterns_slow_S25_moving | .101-.120 | .008 | .002 | .070 | 8 | 9 |
| fireplace_sentence_S25_moving | .164-.194 | .019 | .002 | .074 | 13 | 9 |
(The meter averages linear light; the first trial's numbers, .025/.067/.133, came from averaged codes. Same order.)
- General flash limit (pairs of opposing changes of 0.10 L, more than 3 in a second): nothing comes near. Worst second: 1 flash, on 0.4% of the
  picture (quick S50); every other file 0.5 or 0. This is my own meter, not a certified photosensitivity test.
- The first trial's "still" was not still: the lab's candle flicker (`_flicker`) alone moves the light by up to 34% within a second, 42 turns in 16 s
  (calculated from its code). For sleep it should go, or shrink to a tenth. It disturbs more than the voice effect itself.

## Steps between GOPs
Lit region, step at a GOP boundary beyond its neighbours: median 0.00 to 0.25%, worst 0.45% of its brightness, so no step in the light. What does
change each second is texture, when a keyframe redraws it: 0.06 to 0.22 codes per pixel against 0.01 to 0.04 inside a GOP. It is there without any light effect
(still: 0.04 against 0.002). crf 19: 0.17, but 1.8 times the size; ipratio 1.0 and small dead zones: 0.21 and twice the size. Not worth it.
Merging in 10 bits with dither softens the rings on a smooth wall a little: 1.5 times the CPU, 1.6 times the size.

## The smallest visible strength
Two frames side by side, hidden order, answers written before the key was read. The eye was mine (a model), not a person's.
- Lamp on a light wall: S 0.10 and up 8 of 8 right; S 0.05 one of two; identical pairs one of two.
  S 0.05 / 0.10 / 0.20 / 0.30 / 0.50 change the wall by 2 / 6 / 12 / 18 / 31% (L* 0.5 / 1.2 / 2.6 / 4.0 / 7.1).
- Candle in a dark room: S 0.25 2 of 2; 0.15 and 0.10 one of two each; 0.05 none of two; identical pairs one of two.
So: 0.10 on a light wall, 0.15 to 0.25 in a dark room, side by side. Over 3 s with nothing beside it more is needed: I guess about 0.20; untested.

## Cost (CPU seconds user+sys, 2 threads, FFmpeg 6.1)
Still picture with light: 3.5 per picture + 0.95 per GOP. Moving camera, 16 s loop: 29.5 + 1.16. Memory: ffmpeg 202 MB (211 with dither), Python 123 MB.
ESTIMATE for an hour, 6 pictures that all have a lamp, pauses invented by me (src/hour.py):
| | light moves per hour | still camera: distinct GOPs, CPU min | moving camera |
|---|---|---|---|
| sentence, many pauses | 160 | 76, 1.6 | 534, 13.3 |
| slow, many pauses | 45 | 88, 1.7 | 410, 10.9 |
| slow, few long pauses | 13 | 88, 1.7 | 238, 7.6 |
Splicing and sound are not in it. An hour of a still picture in 1 s GOPs is about 1 GB here (2.1 to 2.4 Mbit/s; the drawn grain is costly).

## What failed or was refused
Wikimedia Commons refused the downloads; left at that. First mask greyed the lampshade at S 0.3 and up: brightness now goes down more than colour,
and what shines itself changes a third as much. An earlier finder with a fixed brightness limit failed on darker copies.

## Not verified
No person has watched this; I saw frames, not motion, and did not listen. No real narration, no real story picture, no phone in a dark room, no FFmpeg 7.1,
no full hour rendered, no player test.
