"""Brightness of a video over time (numpy; run with /usr/bin/python3). meter.py [--from S] [--to S] [--at x,y] [--csv F] VIDEO...

Each frame is averaged over 8x8 pixel cells (240x135), made linear; L = relative luminance, 0..1 (1: white).
  whole / lit   mean over the picture / over the 320x320 px round --at (the same square as the first trial)
  1s            largest change between two moments at most one second apart, absolute L
  worst         the same for the single worst 64x64 px block
  flashes       general flashes (a pair of opposing changes of 0.10 L or more, the darker under 0.80) in the worst second,
                and the largest part of the picture that does it at once
  rel/s         steepest change of `lit` in per cent of itself per second (over 0.5 s)
  turns/min     changes of direction of `lit` of 2% of itself or more
  seam          step of `lit` at a GOP boundary, per cent of itself, against the mean of the three frame steps on either side: median and worst
  seam px       mean change of a pixel (8-bit codes, 240x135) at GOP boundaries / inside GOPs
"""
import subprocess, sys
import numpy as np

W, H = 240, 135


def frames(v, a, b):
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-threads", "2", "-i", v, "-vf",
           f"scale={W}:{H}:flags=area+accurate_rnd:in_color_matrix=bt709:in_range=tv,format=rgb48le", "-f", "rawvideo", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    n, out = 0, []
    size = W * H * 6
    while True:
        raw = p.stdout.read(size)
        if len(raw) < size:
            break
        if a * 30 <= n and (b is None or n < b * 30):
            s = np.frombuffer(raw, "<u2").reshape(H, W, 3).astype(np.float32) / 65535
            code = s @ np.array([.2126, .7152, .0722], np.float32)
            lin = np.where(s <= 0.04045, s / 12.92, ((s + 0.055) / 1.055) ** 2.4) @ np.array([.2126, .7152, .0722], np.float32)
            out.append((code, lin))
        n += 1
    p.wait()
    return np.stack([c for c, _ in out]), np.stack([l for _, l in out])


def swing(x, n=30):
    return max(float(np.abs(x[k:] - x[:-k]).max()) for k in range(1, n + 1, 3))


def turns(x, size):
    """Alternating extremes at least `size` apart: their frame numbers."""
    out, lo, hi, way = [], x[0], x[0], 0
    for i, v in enumerate(x):
        lo, hi = min(lo, v), max(hi, v)
        if way >= 0 and hi - v >= size(hi, v):
            out.append(i); way, lo, hi = -1, v, v
        elif way <= 0 and v - lo >= size(lo, v):
            out.append(i); way, lo, hi = 1, v, v
    return out


def measure(v, at, a=0.0, b=None, csv=None):
    code, lin = frames(v, a, b)
    f0 = round(a * 30)
    x, y = at
    cx, cy = int(x * W), int(y * H)
    sl = np.s_[:, max(0, cy - 20):cy + 20, max(0, cx - 20):cx + 20]
    whole, lit = lin.mean((1, 2)), lin[sl].mean((1, 2))
    blocks = lin[:, :H // 8 * 8].reshape(len(lin), H // 8, 8, W // 8, 8).mean((2, 4))
    worst = max(float(np.abs(blocks[k:] - blocks[:-k]).max()) for k in range(1, 31, 3))
    change = lambda p, q: 0.10 if min(p, q) < 0.80 else 9
    ev = np.zeros((len(lin), blocks.shape[1], blocks.shape[2]), bool)
    for j in range(blocks.shape[1]):
        for i in range(blocks.shape[2]):
            c = blocks[:, j, i]
            if c.max() - c.min() >= 0.1:
                ev[turns(c, change), j, i] = True
    sec = np.stack([ev[k:k + 30].sum(0) for k in range(max(1, len(ev) - 29))]) if ev.any() else np.zeros((1, 1, 1))
    flashes, area = sec.max() / 2, float((sec >= 2).mean((1, 2)).max())
    rel = np.abs(lit[15:] - lit[:-15]) / np.maximum(1e-6, (lit[15:] + lit[:-15]) / 2) * 2
    tn = len(turns(lit, lambda p, q: 0.02 * max(p, q))) / (len(lit) / 1800)
    d = np.diff(lit) / lit[:-1] * 100
    at_ = [i for i in range(3, len(d) - 3) if (i + 1 + f0) % 30 == 0]
    seam = np.array([abs(d[i] - (d[i - 3:i].sum() + d[i + 1:i + 4].sum()) / 6) for i in at_])
    px = np.abs(np.diff(code, axis=0)).mean((1, 2)) * 255
    m = np.zeros(len(px), bool); m[[i for i in range(len(px)) if (i + 1 + f0) % 30 == 0]] = True
    if csv:
        np.savetxt(csv, np.c_[(np.arange(len(lit)) + f0) / 30, whole, lit], "%.5f", header="t whole lit")
    r = lambda z, n=4: round(float(z), n)
    return {"whole": [r(whole.min()), r(whole.max())], "whole_1s": r(swing(whole)), "lit": [r(lit.min()), r(lit.max())], "lit_1s": r(swing(lit)), "worst_1s": r(worst),
            "flashes": r(flashes, 1), "flash_area": r(area, 3), "rel_per_s": r(rel.max() * 100, 1), "turns_min": r(tn, 1),
            "seam": [r(np.median(seam), 3), r(seam.max(), 3)], "seam_px": [r(px[m].mean(), 3), r(px[~m].mean(), 3)]}


if __name__ == "__main__":
    args, o = [], {"--from": "0", "--to": None, "--at": "0.5,0.5", "--csv": None}
    it = iter(sys.argv[1:])
    for z in it:
        if z in o: o[z] = next(it)
        else: args.append(z)
    for v in args:
        import json
        print(v.split("/")[-1], json.dumps(measure(v, tuple(map(float, o["--at"].split(","))), float(o["--from"]), float(o["--to"]) if o["--to"] else None, o["--csv"])), flush=True)
