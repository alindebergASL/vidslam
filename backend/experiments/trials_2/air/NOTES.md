# Trial: movement that fits the story

One still picture with rain, snow, mist, dust, fireflies or nothing, chosen from the chapter's `@bed` lines, plus a slow camera drift.

## Files
- `movement.py`: `hear(text)`, `hear_chapter(doc, index)`, `decide(heard, seen, place=, window=)`. No model call.
- `air.py`: the movements, `see(picture)` (brightness, is there a single light, is it sunny), `veil`, `behind` (window mask), `make_master`.
- `story_video_lab.py`, `story_video_scenes.py`: copies of the lab. ONE change in the lab copy: a negative `sway` slides top and bottom alike (`_reach`).
- `run.py NAME` one sample; `from_script.py [video]` a script through the app's parser; `try_beds.py BEFORE|SECOND|THIRD`; `outdoors_test.py`; `seam.py`; `gops.py`; `refresh.py`; `hour.py`; `quick.py` stills without ffmpeg; `sheet.py`.
- Run with PYTHONPATH=/home/user/vidslam/backend, DATABASE_URL=sqlite://, the app's interpreter. `samples/` 12 videos of 40 s (loop 24 s, so every one holds the seam, at 24 s; the script one loops at 12 s).

## How it works
- The air is a mask that leads from the picture to a VEIL: the same picture far out of focus and lifted. So rain over a dark wood is dark grey-blue and nothing clips on a bright picture. On a pale sky rain and snow are made DARKER than the sky. The lab added light, which vanishes on bright pictures.
- Rain: 3 sheets of drops on a repeating lattice, slid a whole number of steps per loop. 5 ms a frame in Pillow. Mist: three drifting copies with sin² weights a third of a loop apart: brightness and contrast stay level (mean 18.1-19.4 over the loop), no jump back.
- Air is laid on before the camera moves, so it can sit behind a window marked with boxes.
- Speeds are in pixels a second, so another loop length doesn't change the weather (the lab's snow ran faster in a shorter loop).

## Choosing from the words: mistakes on the FIRST run of each set
| set | descriptions | wrong movement | of these, showed something it shouldn't |
|---|---|---|---|
| BEFORE (written before the function) | 58 | 1 | 0 |
| SECOND (after one fix) | 36 | 3 | 2 |
| THIRD (after the next fixes; function not changed since) | 22 | 3 | 3 |
Mistakes: "soft rain over a quiet harbour" read as rain that is over (the app's own mock writes this one); "a cricket match"; "a storm of applause"; "sleet" missed; still wrong: "misty-eyed waltz", "storm lantern", "raining ash".
The same hand wrote lists and function, so real scripts will do worse. The listener's place (indoors/outdoors) was missed more often (2, 12 and 8 times), mostly as "don't know"; `decide` doesn't use it.
A chapter also hears a bed that started in an earlier chapter (the lab's `picture_prompts` misses this). Under 60% of the chapter: nothing. Music beds are ignored.

## Rain in a room
- The words can't tell: "rain on a cabin roof" fits the cabin from outside and its room.
- The picture can't tell either (`outdoors_test.py`, 96 photos labelled by eye): an open-sky rule said "outdoors" 29 times, 3 wrongly (book, pine cones, cactus), and missed 45 of 71 outdoor pictures.
- Tried as a fallback: drops on the glass in front of everything (`pane`). Good over a landscape, WRONG over a room: the drops look like specks hanging in it. Not a safe fallback.
- So: nothing falls unless somebody said the picture is outdoors or marked the window. The picture only drifts. One question settles it: "outdoors, or a room?", then "draw a box round the window". Dust is the only movement shown without asking: it needs a single light in the picture.

## Pictures it was not tuned for
- Overcast valley photo: rain looks right. Sunny hillside: rain looked pasted on, so `decide` refuses above 25% bright saturated area (a threshold set on 10 photos only).
- Portrait photo (app's `fit_picture`): the lab's camera move LEANED the photo's edges. Fixed with a flat slide. The hard edge and grey side panels remain; over them snow looks a little like stars.
- No single light: `see()` says so and dust is refused; the lab always invented a light.
- Day window photo: rain shows only against the trunks; the haze spills slightly on some bars where the boxes don't fit.
- Drawn lake: moon and stars shine through the rain. The picture contradicts the bed and nothing notices.

## Numbers (user+sys, 2 threads, machine shared with others)
Per picture: master of a 24 s loop 42-53 CPU s; encode 0.96-1.47 CPU s per second of distinct video. Python 57-117 MB + ffmpeg 200-312 MB at once.
| sample | Mbit/s | an hour, GB |
|---|---|---|
| rain_valley_photo (crf 26) | 3.48 | 1.57 |
| rain_lake_night (crf 26) | 6.07 | 2.73 |
| rain_behind_window_night (crf 26) | 2.1 | 0.95 |
| rain_behind_window_day_photo (crf 26) | 2.91 | 1.31 |
| snow_portrait_photo (crf 22) | 3.99 | 1.8 |
| mist_trees_photo (crf 22) | 4.94 | 2.22 |
| mist_lake_night (crf 22) | 1.58 | 0.71 |
| fireflies_forest_night (crf 22) | 1.57 | 0.71 |
| dust_candle_room (crf 22) | 1.56 | 0.7 |
| wet_pane_valley_photo (crf 22) | 1.3 | 0.59 |
| fallback_drift_only_cafe_photo (crf 22) | 1.6 | 0.72 |
Rain at crf 22 was 7.4-7.9 Mbit/s (3.5 GB an hour); at 26 half of that.
Hour, ESTIMATED: 4 chapters with 4 pictures = 4 masters (200) + 4 loops (110) + dissolves and fades (about 35, guessed) + copying (6) = about 350 CPU s. The app's 5-minute night adds about 330 (nothing repeats while it darkens). Measured for real: an hour spliced from 6 pieces in 5.7 CPU s, 759 MB, 108000 pictures, 60 s decoded from 49:10 without an error.

## The seam, and what is NOT solved
- Change between neighbouring pictures at the loop's seam is the same as at any other piece's start, within 9% (`seams.txt`): the movement has no seam of its own.
- But EVERY piece starts with a keyframe that renews the fine texture: 1.3 to 10 times the usual change between two pictures (mist photo 2.2 grey levels against 0.7; night lake 0.5 against 0.05). The lab did this every second; here every 4 s. Encoder settings didn't cure it (`refresh.txt`). Longer pieces make it rarer, at no cost (`gops.txt`): best would be ONE piece per loop while the light is steady, short pieces only for dissolves and dimming. Side by side at full size the two pictures look nearly alike. Whether it shows when playing was not seen.
- Not verified: nobody watched these playing; I looked at single frames and measured differences. No try on FFmpeg 7.1, on the small server, or after YouTube's re-encoding, which is hard on rain.
- Sound in the samples is plain noise, not the app's ambience.
