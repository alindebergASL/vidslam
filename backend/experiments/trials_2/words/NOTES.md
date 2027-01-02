# Words: titles, subtitles, .srt and covers (trial, not production code)

Run anything here with `./run.sh SCRIPT` (reads the app from /home/user/vidslam/backend, writes only in this folder). Order: make_pictures.py
needs the five downloaded paintings again (dl/ was deleted); pictures/ is kept, so start at any test_*.py or `make_samples.py quiet bright titles`.

## Which timings exist today
- Exact, in the database: `SoundRender.chapters_json` (index, title, start, end of each chapter) and `duration_seconds`. Nothing finer is stored.
- Exact, can be worked out again for free: `audio_mix.render_timeline(doc, clips, rows, style)` gives start and length of every voice take to the
  millisecond (`Timeline.events`), and its text (`clip.item.spoken_text`). `story_video._source` already rebuilds this very timeline and refuses the
  video when its `mix_key` is not the render's, so at that moment the numbers are certain to fit the file. It only throws the timeline away.
- Not enough alone: a take holds up to 1800 characters (lines of one speaker are merged). The 4-minute test story was only 3 takes (79, 66, 56 s).
- Missing for stories: when each word is said. Two ways, both already in the app but used only for short videos (`services/caption_timing.py`):
  1. `spoken_words` -> `by_pauses`: reads the take's pauses. Free, works on every story already made. Used here.
  2. ElevenLabs' own character times (`with_times`). `sound_clips.make_clip` does not ask for them and keeps nothing. To use: pass `with_times`, keep
     them beside the take, and subtract what `process_voice` trims off the start (not recorded today). Helps only takes made from then on.
  So: cheap. No new analysis, no paid call, no database change for the first version.

## Accuracy of way 1 (espeak-ng tells the true moment of each word; pace changes and breaths added; the app's own process_voice in between)
Caption start, error in seconds (median / 95% / worst), then the same if only the take's length were known:
- even reader 0.01 / 0.07 / 0.32 (0.73 / 1.65 / 1.97)      - uneven reader 0.01 / 0.25 / 0.46 (1.08 / 2.90 / 3.22)
- slow sleep voice 0.02 / 0.27 / 1.33 (1.10 / 2.20 / 2.72)  - whisper 0.02 / 0.71 / 1.51 (0.99 / 2.27 / 2.90)
- slow voice with room noise and audible breaths 0.24 / 0.60 / 1.26 (0.84 / 1.97 / 2.62): captions come a little early, on the breath.
Single words: median 0.07-0.14, 95% up to 0.8. Good for whole phrases, not for lighting up word after word. Cost 17-18 CPU s per hour of voice.
In the finished MP4s captions start within 0.1 s of the voice, except 3 of 13 that were 0.4-0.6 s from the nearest pause found. Robot voices only.

## How the words get into the video
A picture with words on it is one more picture, and putting words up is one more `State` (film.py). `story_compose.compose` ran unchanged and its own
checks passed. words.py draws with Pillow: no ass filter, so the contrast can be worked out before drawing, and right-to-left text just works.
- The blink. Every change of caption is a new piece with a new keyframe, and today's encoder settings redraw the whole still picture a little
  differently: one-picture jump of 0.82 levels on average (dark lake), 2.00 (snow painting), nothing in between. `mbtree=0:qcomp=1` added to
  -x264-params (test_blink_steady.py) makes it 0.02 and 0.14, same CPU, file 2-20% larger. Needed before captions can ship.
- Seen on the way, not fixed: today's chapter dissolves end with a jump where the held picture begins: 1.6 and 3.5 levels in one picture, against about
  0.3 and 0.9 a picture during the dissolve. The setting above hardly helps there (1.5 and 3.4).
- On the lab's moving pictures (lab_words.py): letters as one grey plane, the shade multiplied into the light mask that is sent anyway. 1.84 CPU s per
  second with words, 1.42 without; but GOPs with words are never shared.

## Cost (this machine, 2 ffmpeg threads, other work running)
- 64 s with a title and 15 captions: 68.4 CPU s of ffmpeg, 8.1 drawing, 0.6 timings; 26.6 without words. So about 1.1 CPU s per second with words on.
- Tried to make it cheaper, no gain: one piece per caption 70.0, one-second units 71.1. A held picture alone costs 0.5 CPU s a second, each ffmpeg start
  0.2-0.5, so one long pass could at best halve it.
- Peak memory 477 MB ffmpeg, 173 MB Python. Scratch: about 2.8 MB a caption (210 MB for five minutes) unless deleted as they are used.
- ESTIMATE for an hour, 10 chapters: titles alone +95 CPU s; titles and 5 minutes of subtitles +470 CPU s, on top of about 200 for today's video
  (extrapolated from 58 CPU s for 3 chapters). About 11 CPU minutes, 6 to 8 minutes on a 2-thread server. Subtitles for the whole hour: more than an
  hour of CPU, so do not burn them in; that is what the .srt is for.

## Contrast
Ink is a warm white or a near-black, whichever needs less help, and a soft cloud the shape of the words is made exactly as strong as 5:1 needs.
Counted over the pixels under and right around the letters, 99% must pass. No shade needed on 4 of 9 pictures for both title and subtitle.
Lowest as drawn: title 5.02, subtitle 5.15 (test_look.py). In the decoded MP4s (95% of the surround): subtitles 6.4 to 13.3, titles 5.5 to 14.7.

## Covers (covers/, stills/covers*.png)
12 tries: 11 titled, lowest contrast 5.5 as drawn. Letters at 168x94: capitals 8 to 12 pixels, Hebrew 7.2. All 11 readable to me at real size.
First version failed: biggest possible letters hid the candle and the cabin, and the black cloud looked dirty. Now the small light and the moon are kept
free, wide-and-low is tried against narrow-and-tall, and only as much shade as needed. About 0.65 CPU s. A title over about 45 letters is cut ("In Which the Old Lighthouse Keeper...").

## Titles
Long, far too long, one word, quotes, emoji, Swedish/Polish/French/Turkish, Vietnamese, Cyrillic, Greek, Hebrew, Arabic, mixed Hebrew and Latin all draw with the two fonts the
server has (DejaVu Serif, then DejaVu Sans). Emoji are left out (they stay in the YouTube title). Japanese: no font, so no card at all rather than boxes
(the first version drew boxes: missing letters must be compared with U+FFFF, not an invisible character). "Chapter 3:" becomes the small line above, in any language that uses figures.

## Not good enough yet
- An unbroken 48-letter word comes out at 40 px. A title may cross thin branches or a sail; "calm" is judged on a 192x108 copy.
- On the snow painting the title is light and the subtitles dark: correct, but two inks in one picture.
- A caption in a picture that darkens a lot ("night") must use light ink; in the still version this is not enforced, the lab version always does it.
- DejaVu Serif is plain. A nicer book face would have to be shipped with the app.
- The app's YouTube sign-in (upload, readonly) cannot upload caption files; that needs a wider permission, or the owner adds the .srt by hand.

## Sources
Drawn: lake, room, forest (the lab's scenes), snowday (here). CC0, Cleveland Museum of Art open access: Courbet, Panoramic View of the Alps; Manet, Boats at Berck-sur-Mer;
Cole, View of Schroon Mountain; Kent, Maine Coast; A Winter Sky (1866). Wikimedia answered 429 once and was left alone. Voices: FFmpeg's flite; espeak-ng for the timing test.
