"""A finished story the way the app makes one, but with FFmpeg's own free voices: story_script.parse, sound_clips.build, process_voice (its
trimming and levels), audio_mix.render_timeline and render_files (mix, master, M4A)."""
import subprocess
from pathlib import Path
from types import SimpleNamespace
from app.services import audio_mix, sound_clips, story_script

VOICE = {"NARRATOR": "rms", "MARA": "slt"}
FF = ["ffmpeg", "-y", "-nostdin", "-v", "error"]

def finished(script: str, style: str, work: Path, *, title="Trial", tempo=0.84):
    work.mkdir(parents=True, exist_ok=True)
    doc = story_script.parse(script, style=style); doc.style = style
    clips = sound_clips.build(doc, settings={"style": style}); rows = {}
    for n, c in enumerate(clips):
        raw, out = work / f"raw{n}.wav", work / f"take{n}.wav"
        if c.kind == "voice":
            note = work / "line.txt"; note.write_text(c.item.spoken_text)
            subprocess.run([*FF, "-threads", "1", "-f", "lavfi", "-i", f"flite=textfile={note}:voice={VOICE.get(c.item.speaker, 'rms')}", "-af",
                            f"atempo={tempo},lowpass=f=4200,aresample=48000,aecho=0.8:0.5:40:0.1", "-ac", "1", str(raw)], check=True)
            q = sound_clips.process_voice(raw.read_bytes(), out, whisper=c.whisper, target=c.target, deess=c.deess)
        else:
            subprocess.run([*FF, "-f", "lavfi", "-i", "anoisesrc=color=brown:amplitude=0.3:sample_rate=48000:seed=4", "-af", "lowpass=f=600,tremolo=f=0.2:d=0.4",
                            "-t", "30", "-ac", "2", str(raw)], check=True)
            q = sound_clips.process_sound(raw, out)
        raw.unlink()
        rows[c.key] = SimpleNamespace(path=str(out), duration_seconds=q["duration"], id=n, params_json={"qa": q, "target_lufs": c.target})
    tl = audio_mix.render_timeline(doc, clips, rows, style)
    made = audio_mix.render_files(tl, work, style, title)
    return doc, clips, rows, tl, made, work / made["files"]["m4a"]["path"]
