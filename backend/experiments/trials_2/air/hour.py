"""An hour spliced for real from one sample's six full-light pieces (silent sound under it), then decoded around joins far in."""
import subprocess, time, resource, sys
from pathlib import Path
import story_video_lab as lab, run
v = Path("samples/mist_lake_night.mp4"); w = Path("work/hour"); w.mkdir(parents=True, exist_ok=True)
lab.ff(["-i", str(v), "-map", "0:v", "-c", "copy", "-bsf:v", "h264_mp4toannexb", "-f", "h264", str(w / "a.h264")])
g = [b for n, b in lab.split_gops((w / "a.h264").read_bytes()) if n == 120]; loop = g[1:7]; order = [(k + 1) % 6 for k in range(900)]
lab.ff(["-f", "lavfi", "-i", "anoisesrc=color=brown:amplitude=0.05:duration=3600:sample_rate=48000", "-c:a", "aac", "-b:a", "96k", str(w / "a.m4a")])
c, t = run.cpu(), time.monotonic()
d = lab.splice(list(range(900)), {k: loop[k % 6] for k in range(900)}, w / "a.m4a", 3600, w / "hour.mp4")
print("splice cpu", round(run.cpu() - c, 1), "wall", round(time.monotonic() - t, 1), "MB", d.stat().st_size // 10**6, "peak", resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024)
print(subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v", "-show_entries", "stream=nb_read_packets,duration,color_space,color_transfer,color_primaries,profile", "-of", "default=nw=1", str(d)], capture_output=True, text=True).stdout)
print("errors decoding 60 s from 2950 s:", repr(subprocess.run(["ffmpeg", "-nostdin", "-v", "warning", "-threads", "2", "-ss", "2950", "-t", "60", "-i", str(d), "-f", "null", "-"], capture_output=True, text=True).stderr[-300:]))
for p in w.iterdir(): p.unlink()
