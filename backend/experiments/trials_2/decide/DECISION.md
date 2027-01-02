# What is worth building into story videos

Best first PR: **words on the cover, added to a finished video on its own page.** It is the one change every possible viewer sees, it costs about a second, and it does not touch how videos are made.

## Ranking (gain for a listener or the channel, for the effort)

| # | Idea | Verdict | Extra work for a 60-minute story |
|---|---|---|---|
| 1 | Words on the cover | build smaller (first PR) | 1 to 4 CPU s per preview, none in the video |
| 2 | Publishing reminders (ads in the middle, channel over 15 minutes) | build | none |
| 3 | Caption file (.srt) for the whole story | build | about 14 to 19 CPU s |
| 4 | One opening title, still pictures | build smaller | about 10 CPU s (estimate) |
| 5 | Say when a picture is already in another story's video | build smaller | none |
| 6 | Rain or mist on the picture | not yet | about 6 CPU min, 11 with the night (estimates); files 0.6 to 4 GB |
| 7 | Cure the small jump after each chapter dissolve (in today's videos) | not yet | unknown |
| 8 | Titles on every chapter, subtitles burned in | drop for sleep styles, not yet for others | about 8 CPU min for 10 titles and 5 min of subtitles (estimate) |
| 9 | Light that follows the voice | drop | 1.5 to 13 CPU min (estimate) |
| 10 | Dust, fireflies, drops on the glass, weather on upright photos | drop | as 6 |

Today's video of an hour is about 200 CPU s (the words trial's extrapolation from 3 chapters). Nobody has rendered any of this on the real server.

## 1. Words on the cover: build smaller

Why: today `story_compose.thumbnail()` saves the first picture bare. At the size of a list the dark scenes are hard to tell apart; with a name they are not (words/stills/covers_at_168x94_real_size.png). That covers raise views in this genre is plausible, not shown.

What I tried (cover_try.py, covers_a.jpg, covers_b.jpg; columns: trial, my smaller version, the same in a narrower book font):
- Taking the series number off the front works on all four titles I gave one: "Episode 12: The Sleepy Fox" becomes "The Sleepy Fox", where the trial kept "Episode 12". "1984" and "Winter: A Letter" stay whole.
- A narrower font matters more than any rule. Caladea fits "The Woodcutter's Daughter and the Slow River" and "In Which the Old Lighthouse Keeper Finally Sleeps" whole; DejaVu cuts both.
- Automatic placing is not safe. My version put "Fox" across the lit cabin, and one long title became "The...". So the person must see it and be able to move it. That replaces most of the clever rules.
- One wide soft shade looks less like a smudge than the trial's cloud on the snow picture, but darkens much of a bright landscape. Neither is clearly better.

Smallest PR:
- New `backend/app/services/story_cover.py`: name without number, fonts, layout, contrast, drawing. Pillow only; taken from words.py, without the lab's find_light.
- `backend/app/api/generation.py`: a preview (returns a JPEG, saves nothing) and a save for a finished story video's render. Save keeps the bare picture as `render_<id>.plain.jpg`, replaces `render_<id>.jpg` in one step, mirrors to S3 again, and notes the words in `composition_json`.
- `backend/app/services/render_files.py`: prune removes the bare copy too; deletion of a project already has to cover it (check).
- `frontend/src/app/projects/[id]/render/page.tsx`, `frontend/src/lib/api.ts`, `backend/tests/test_story_cover.py`.
- Font: an openly licensed book face with bold. Caladea is a Debian/Ubuntu package (fonts-crosextra-caladea) and would go in `backend/Dockerfile` and CI; DejaVu stays as the fallback. Confirm the licence and the server image first. Without it the PR still works, plainer.

What the person sees, above the publish form: a small cover, a box "Words on the cover" filled with the story's name, a place (automatic, top, middle, bottom), and "Use this cover". "No words" brings the bare picture back. If a letter can't be drawn it says so.

Default: nothing changes until they press the button. It works on videos already made. Publishing needs no change: it sends the render's thumbnail already, if the channel may set one.

Cost: the trial's drawing took 0.6 to 1.1 CPU s, mine 1.0 to 4.3 (a slow loop, easy to fix). No ffmpeg, no second render.

Must be tested: long, one-word, numbered, emoji-only, Hebrew, Arabic and Chinese names; bright, busy and upright pictures; contrast at least 4.5:1; words never in the bottom right corner (the length); saving twice starts from the bare picture; back to no words gives the same bytes; expired, deleted, S3 and shared renders; saving while an upload waits.

Risks to what works today: low. The video file is never opened. Real ones: a stale cover in the browser (the thumbnail address has no version, add one); an upload that reads the file while it is replaced (hence one step); right-to-left text needs fribidi in the container; words.py calls a Pillow method (`get_flattened_data`) that older allowed versions lack (pyproject says >=10.4).

Left for later: two or three variants for YouTube's Test & compare, 3840x2160, covers for ambient videos.

## 2. Publishing reminders: build

Why: an ad in the middle can wake a sleeper, whatever the picture does. YouTube's help says automatic ad places are on by default from 8 minutes and names meditation as content where they may not fit. This is words only, and the publish form already shows `notes`.

Smallest PR: `backend/app/services/publish_meta.py` (`_story`) and its test. Two notes: for sleep, whisper, meditation and ASMR stories of 8 minutes or more, "Turn off ads in the middle in YouTube Studio"; over 15 minutes, "Your channel must be verified by phone". Default: shown. Cost: none. Risk: none to the video; notes that are always there stop being read, so at most these two.
Nothing else to add for disclosure: the draft already sets synthetic media on and asks about children.
Also check the ambient description in the same file: it promises "no ads in the middle", which the app does not control.

## 3. Caption file: build

Why: exact words with the right names, for people who can't hear well or want the text, without lighting up the picture. It reads the finished takes; no paid call. The gain is modest: it must be uploaded by hand (the app's YouTube sign-in does not allow it), and YouTube makes automatic captions itself in many cases (my general knowledge, not checked in this round).

My own check (srt_try.py): a seven-take talk between two speakers gave 12 correct captions, none over 42 letters a line, none overlapping; "Mara: Good." stays only 0.75 s. Events for 61 minutes (50.5 minutes of voice, 45 takes; the same three takes repeated) took 14.2 CPU s, 85 MB Python and 110 MB ffmpeg, and made 765 captions.

Smallest PR: new `services/story_captions.py` (times, lines, .srt); `story_video._source` hands on the timeline it now throws away; `story_video.render` writes `captions_<id>.srt` after the video, and any failure there only leaves it out; a download route in `api/generation.py`; prune; a link "Captions (.srt)" on the video's page with one line on where to put it. Default: always made, never in the picture. Only for languages with spaces: no file for Chinese or Japanese, rather than a bad one.
Must be tested: real narration (none was), takes that can't be read, overlapping speakers, sound effects between lines, a story changed meanwhile, cancelling during the work. Typical error 0.02 s, worst 1 to 1.8 s with whisper or breaths, robot voices only.
Risk today: small, if it runs after the video is safe and never fails it.

## 4. Opening title: build smaller

The story's name in the first seconds, once, then never any words. Later chapters get none: a new light thing at each chapter is wrong for someone half asleep, and the chapter list does that job.
Smallest PR, after 1 (it shares the drawing): `story_cover.py`, `story_compose.py` (two more states at the start), `story_video.py`, `schemas/sound.py`, `VideoPanel.tsx`. A tick box "Show the story's name at the start", off. About 10 CPU s by the trial's 95 for ten titles.
Must be tested: the still picture must not blink when the words go. That needs `mbtree=0:qcomp=1` (0.82 down to 0.02 levels), set only on these pieces and through `same_headers`; very short stories; an early night; FFmpeg 7.1. Risk: this does touch how every video is put together, so it comes after the two that don't.

## 5. Same picture again: build smaller

YouTube's spam policy names the same music and repetitive AI pictures across many videos. Each render already records picture ids in `composition_json`, so the page can say "Also in 3 other videos" under a picture. `story_video.py` (`state`), `VideoPanel.tsx`, a test. A remark, never a block. It sees only the same file, not look-alikes, and not music beds. No number of repeats is known to be too many, so the text must not claim one. Cost: none.

## 6. Rain or mist: not yet

The best pictures of the round: rain behind the night window looks calm and real in stills. But: the whole frame jumps slightly every 4 s, about 900 times an hour, strongest against the quiet dark scenes, and a second encode keeps it. Files reach 4 GB an hour with a detailed photo (today about 0.4 to 0.5, from the note in story_video.py). Words choose the wrong weather too often (15 of 50 new descriptions), and nothing can tell a room from outdoors.
The first step is not code: the owner watches rain_behind_window_night.mp4 in a dark room, on a loop, for ten minutes. If it pleases and no pulse is seen, build one 24 s piece per loop, then rain and mist only, chosen by the person, off by default, pictures marked "outdoors" or with a window box. No automatic choice.

## 7. The jump after a dissolve: not yet

This is in today's videos. I measured it again with story_compose's own pieces (jump_try.py): where the dissolve ends and the held picture begins, the picture changes by 2.4 levels (lake to room) and 3.2 (two paintings) in one frame, against 0.3 and 0.6 a frame just before. Three cures tried, none good: a second of stillness first 1.8 and 2.2 (and then out of complete stillness); the dissolve kept as grain 1.5 and 1.9, twice the size; a slow hand-over moves it, 1.5 and 1.7 later. It is texture, once per chapter; whether anyone sees it is unknown. Look at it on a real screen before spending more.

## 8. Words on every chapter and burned-in subtitles: drop for sleep styles, not yet for others

Text that changes every few seconds is a reason to keep looking. In the trial two sentences lie over each other at each change (check_words/overlap.png), the first line of a later chapter comes 1.3 s late, and captions silently vanish under an early night. The .srt does this better. For cozy or drama stories it could come back with the old words gone before the new ones.

## 9. Light that follows the voice: drop

Calm, it is hardly seen; seen, it is a pulse. It brightens just before every sentence, the opposite of what a sleeper needs, and it dims moons and sunrises it takes for lamps. Keep the meter for brightness and GOP steps, and the finding that the lab's candle flicker must go.

## The lab's method (short GOPs, spliced)
Sound, and cheap. Today's story_compose already does the same with 8 s pieces. Nothing to build for its own sake; it waits for 6.

## Nobody verified
- A person watching any sample at normal speed, or listening. All looks were judged from single frames by models.
- Real narration, real scripts' pauses and @bed lines, and the app's own AI pictures.
- FFmpeg 7.1, the server's container (fribidi, fonts), its 2 threads and 2 GB, and any full hour from start to finish.
- A real upload: covers, caption file, or how YouTube's own encoding treats rain and dark pictures.
- That words on a cover, movement, chapters or captions raise views or help anyone sleep. Only the channel's own numbers can show it.
- YouTube's exact wording: most pages were read through a summarising tool or search excerpts.
- Right-to-left names by a native reader; the licence and packaging of the cover font.
- My own additions are small: 12 covers judged from a sheet, one two-speaker talk, two dissolves. The cover page, its routes and saving are a plan, not code that ran.

## Show the owner
1. words/stills/covers_at_168x94_real_size.png: top rows bare as today, below with names. Could you pick a story from the list?
2. air/samples/rain_behind_window_night.mp4: full screen in a dark room. Is it calm, and do you see the picture twitch every four seconds?
3. words/samples/words_1_title_then_subtitles_then_none.mp4: is the name at the start pleasant, and do the changing subtitles keep you awake?
(Paths are under SCRATCH/exp1/)
