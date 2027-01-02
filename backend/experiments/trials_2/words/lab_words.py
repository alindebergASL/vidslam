"""The words of words.py on the lab's moving pictures (story_video_lab: short closed GOPs, each distinct one encoded once). Instead of the ass
filter: the letters come as one grey plane, and the soft shade behind them is multiplied into the small light mask that is sent for every
picture anyway, so it costs nothing. Only GOPs with words on them are new; they are never shared."""
import math
from dataclasses import dataclass
from pathlib import Path
from PIL import Image, ImageChops, ImageFilter
import story_video_lab as lab, words
from story_video_lab import FPS, H, MAP, THREADS, W
from app.services.renderer import TAG_709

@dataclass
class Plate:
    start: float
    end: float
    letters: Image.Image   # 1920x1080 grey
    shade: Image.Image     # MAP sized: 255 where the picture shows as it is
    fade: float
    after: float

def moving(img: Image.Image) -> Image.Image:
    """The brightest the picture gets at each place while it sways (and things drift through): what the words must stand out from."""
    small = img.resize((W // 4, H // 4), Image.BOX)
    return small.filter(ImageFilter.MaxFilter(15)).resize((W, H), Image.BILINEAR)

def plates(titles, lines, look_at, pictures) -> list[Plate]:
    """`look_at(t)`: which picture is up; `pictures`: each as bright as its light ever makes it (light_up)."""
    out = []; lamps = {k: words.lamp(p) for k, p in pictures.items()}; swept = {k: moving(p) for k, p in pictures.items()}
    for kind, seq, fade in (("title", titles, 1.2), ("line", lines, 0.3)):
        for w in seq:
            k = look_at(w.start)
            grey = Image.new("RGB", (W, H), (0, 0, 0))  # the letters alone: drawn on black in white ink
            if kind == "title": img, q = place_like(swept[k], pictures[k], w.text, lamps[k])
            else: img, q = letters_of(swept[k], words.lay_out(words.without_emoji(w.text), room=1240, big=48, small=40, most=2, leading=1.36))
            out.append(Plate(w.start - (0.2 if kind == "line" else 0), w.end, img, q[0], fade, q[1]))
    return out

def letters_of(swept, block, at=None):
    at = at or ((W - block.mask.width) // 2, H - 70 - block.mask.height)
    return finish(swept, [(block, at)])

def place_like(swept, picture, title, light):
    small, big = words.parted(words.without_emoji(title))
    main = words.lay_out(big, room=1060, big=92, small=52, most=3); over = words.lay_out(small, room=900, big=34, small=34, most=1) if small else None
    w = max(main.mask.width, over.mask.width if over else 0); h = main.mask.height + (over.mask.height - 12 if over else 0)
    _, x, y = words.quiet_place(picture, (w, h), light=light, ink=words.LIGHT_INK, keep_out=[(0, .8, 1, 1)])
    bl = []
    if over: bl.append((over, (x + (w - over.mask.width) // 2, y))); y += over.mask.height - 12
    bl.append((main, (x + (w - main.mask.width) // 2, y)))
    return finish(swept, bl)

def finish(swept, blocks):
    whole = Image.new("L", (W, H))
    for b, at in blocks: whole.paste(255, at, b.mask)
    px = max(b.px for b, _ in blocks)
    behind = words.around(swept, whole, (0, 0), most=6000)
    a = words.shade_for(behind, words.LIGHT_INK, 5.5)
    cloud = words.pool(whole, px, (W, H), (0, 0)).resize(MAP, Image.BOX)
    a = min(1.0, a * 1.15)
    after = words.worst([tuple(int(v * (1 - a)) for v in p) for p in behind], words.LIGHT_INK)
    return whole, (cloud.point(lambda v: int(255 - v * a)), after)

def encode_words(rs, masters, out, phases, gop, codec, two, plates_, spot):
    """lab._encode_batch for the GOPs that carry words."""
    out.mkdir(parents=True, exist_ok=True); args = []
    for k in range(2 if two else 1):
        lst = out / f"inw{k}.txt"
        lst.write_text("".join(f"file '{masters[r.to if k and r.to is not None else r.look].loop[r.phase].resolve().as_posix()}'\nduration {gop / FPS:.6f}\n" for r in rs))
        args += ["-threads", str(THREADS), "-f", "concat", "-safe", "0", "-i", str(lst)]
    mist = lab._mist() if two else None
    def frames():
        last = (None, None)
        for r in rs:
            a = masters[r.look]
            for n in range(gop):
                w, d, x = lab._state(r, n, gop, phases); t = (r.words * gop + n) / FPS
                def show(m):
                    return lab.shade(m.maps, w, d, m.look.depth, lab.sway_shift(r.phase * gop + n, phases * gop, m.look.sway, m.light))
                m, mx = show(a), Image.new("L", MAP)
                if two and r.to is not None:
                    b = masters[r.to]; m = Image.blend(m, show(b), x)
                    e = []
                    for v in range(256):
                        u = min(1.0, max(0.0, (x - 0.4 * v / 255) / 0.6)); e.append(int(255 * u * u * (3 - 2 * u) + 0.5))
                    mx = mist.point(e)
                up = []
                for i, p in enumerate(plates_):
                    u = min(1.0, max(0.0, (t - p.start) / p.fade), ) * (1 - min(1.0, max(0.0, (t - p.end) / p.fade)))
                    if u > 0: up.append((i, round(255 * u * u * (3 - 2 * u)) * (0.35 + 0.65 * d)))  # the words go down with the night, slower
                key = tuple((i, round(v)) for i, v in up)
                if key != last[0]:
                    text, sh = Image.new("L", (W, H)), Image.new("L", MAP, 255)
                    for i, v in up:
                        text = ImageChops.lighter(text, plates_[i].letters if v >= 255 else plates_[i].letters.point(lambda q, v=v: int(q * v / 255)))
                        sh = ImageChops.multiply(sh, plates_[i].shade.point(lambda q, v=v: int(255 - (255 - q) * min(1, v / 255))))
                    last = (key, (text.tobytes(), sh))
                m = ImageChops.multiply(m, last[1][1])
                row = Image.new("L", (W, MAP[1])); row.paste(m, (0, 0)); row.paste(mx, (MAP[0], 0))
                yield last[1][0]; yield row.tobytes()
    stamp = f"settb=1/{FPS},setpts=N"; n = 2 if two else 1
    def mask(src, o):
        return (f"{src}scale={W}:{H}:flags=bilinear,split=2[y{o}][c{o}];[c{o}]scale={W // 2}:{H // 2}:flags=neighbor,split=2[u{o}][v{o}];[y{o}][u{o}][v{o}]mergeplanes=0x001020:yuv420p[{o}];")
    args += ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H + MAP[1]}", "-r", str(FPS), "-i", "-"]
    g = "".join(f"[{k}:v]{stamp}[s{k}];" for k in range(n))
    g += f"[{n}:v]{stamp},split={n + 1}[q0][q1]{'[q2]' if two else ''};[q0]crop={W}:{H}:0:0,split=2[ty][tc];[tc]scale={W // 2}:{H // 2}:flags=area,split=2[tu][tv];[ty][tu][tv]mergeplanes=0x001020:yuv420p[t];"
    g += f"[q1]crop={MAP[0]}:{MAP[1]}:0:{H}[ka];" + mask("[ka]", "k")
    if two: g += f"[q2]crop={MAP[0]}:{MAP[1]}:{MAP[0]}:{H}[kx];" + mask("[kx]", "x") + "[s0][s1][x]maskedmerge[p];"
    else: g += "[s0]null[p];"
    ink = "0x%02X%02X%02X" % words.LIGHT_INK
    g += f"color=black:s={W}x{H}:r={FPS},format=yuv420p,trim=end_frame=1,loop=-1:1:0,{stamp}[z];[z][p][k]maskedmerge[lit];"
    g += f"color={ink}:s={W}x{H}:r={FPS},format=rgb24,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,trim=end_frame=1,loop=-1:1:0,{stamp}[ink];[lit][ink][t]maskedmerge,{TAG_709}[v]"
    dst = out / "words.h264"
    lab.ff([*args, "-filter_complex", g, "-map", "[v]", "-frames:v", str(len(rs) * gop), *codec.args(gop), "-f", "h264", str(dst)], feed=frames())
    gops = lab.split_gops(dst.read_bytes()); dst.unlink()
    if len(gops) != len(rs) or any(k != gop for k, _ in gops): raise RuntimeError("GOPs")
    return {r: b for r, (_, b) in zip(rs, gops)}

_plain = lab._encode_batch
def _batch(rs, masters, out, phases, gop, codec, two, w, spot):
    return encode_words(rs, masters, out, phases, gop, codec, two, w, spot) if w else _plain(rs, masters, out, phases, gop, codec, two, w, spot)
lab._encode_batch = _batch
