from pathlib import Path
import story, words, tales, json
S = tales.CAST + """
# Chapter 1: The cabin by the lake
@bed ambience "still water at night"
The lake was so still that night, it held every star.
On the far shore, where the reeds grow tall, somebody had left a lamp in the window.
MARA: I know that light.
She let the boat drift, and the light lay on the water like a long, slow road.
(pause 1)
# Chapter 2: A single candle
Inside it smelled of wax and apples and old rope. She lit one candle, and set it by the window.
"""
doc, clips, rows, tl, made, m4a = story.finished(S, "sleep", Path("work/s1"))
print([(round(e.start,2), round(e.end,2), e.speaker, e.chapter) for e in tl.events]); print(made["chapters"], made["duration"])
lines, how = words.story_captions(tl, clips); print(how); print(words.srt(lines))
