"""make.py STEP: story | ladder | samples ... (run with the app's venv, PYTHONPATH=backend)"""
import json, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent; OUT = HERE.parent; sys.path.insert(0, str(HERE))
import story_video_demos as demos, story_video_lab as lab, voicelight as vl
SCRIPT = demos.HEAD + """
# Chapter 1: The lamp
(pause 2.5)
The rain had not stopped for three days.
(pause 1.2)
It ran along the roof, and down the old stone wall.
(pause 5)
She drew her chair a little closer to the light, and listened.
(pause 1.5)
There was nothing left to do tonight.
(pause 5)
Somewhere above her, a door closed, very softly.
(pause 3.5)
"""
def story():
    f = OUT / "work" / "story.json"
    if not f.exists():
        doc, tl, audio, said = demos.story(SCRIPT, OUT / "work" / "story")
        f.write_text(json.dumps({"total": tl.length, "audio": str(audio), "voices": [(round(e.start, 3), round(e.end, 3)) for e in tl.events if e.kind == "voice"]}))
    return json.loads(f.read_text())
if __name__ == "__main__":
    s = story(); print(s)
    for k, m in vl.MANNERS.items(): print(k, vl.voice_path(s["voices"], s["total"], m))
