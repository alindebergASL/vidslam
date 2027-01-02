"""Contrast in the finished MP4s: the letters' own colour against the pixels right around them, read from decoded pictures."""
import json, subprocess
from pathlib import Path
from PIL import Image, ImageChops, ImageFilter
import words, film
def frame(v, t):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", str(t), "-i", v, "-frames:v", "1", "-vf", "scale=in_color_matrix=bt709:in_range=tv,format=rgb24", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    return Image.frombytes("RGB", (1920, 1080), raw)
def measure(img, mask, at):
    img = img.crop((at[0], at[1], at[0] + mask.width, at[1] + mask.height)); px = list(img.get_flattened_data())
    core = [words.luminance(p) for p, m in zip(px, mask.filter(ImageFilter.MinFilter(3)).get_flattened_data()) if m > 250]
    wide = mask.filter(ImageFilter.MaxFilter(13)); tight = mask.filter(ImageFilter.MaxFilter(5))
    ring = sorted(words.luminance(p) for p, a, b in zip(px, wide.get_flattened_data(), tight.get_flattened_data()) if a > 127 and b < 8)
    core.sort(); ink = core[len(core) // 2]; far = ring[int(.95 * len(ring))] if ink > .3 else ring[int(.05 * len(ring))]
    return round(words.ratio(ink, far), 2), round(words.ratio(ink, ring[len(ring) // 2]), 2)
def sub(text):
    b = words.lay_out(words.without_emoji(text), room=1240, big=48, small=40, most=2, leading=1.36); return b.mask, ((1920 - b.mask.width) // 2, 1080 - 70 - b.mask.height)
out = {}
for v, t, text in (("words_1_title_then_subtitles_then_none", 5.0, "The lake was so still that night, it held every star."), ("words_1_title_then_subtitles_then_none", 17.0, "She let the boat drift, and the light lay on the water like a long, slow road."),
                   ("words_2_moving_picture", 9.0, "She lit one candle, and set it by the window,"), ("words_2_moving_picture", 14.5, "There. That is better."),
                   ("words_3_bright_pictures", 4.6, "In the morning the whole world was white, and the sea beside it was very blue."), ("words_3_bright_pictures", 10.6, "She stood at the edge of the snow for a while, and was glad of it."),
                   ("words_3_bright_pictures", 20.6, "By noon the clouds had lifted off the mountain, and the grass was green below."), ("words_3_bright_pictures", 24.6, "She sat down among the stones, where it was warm.")):
    m, at = sub(text); a, b = measure(frame(f"samples/{v}.mp4", t), m, at); print(v, t, "95% of the surround at least", a, "| typical", b)
import story_video_lab
for t, title, p in ((4.5, "Goodnight, little lake 🌙✨", "lake"), (12, "Глава 3: Тихий снег над Онежским озером", "snowday"), (19.5, "פרק 5: המגדלור של Skagen, 1912", "berck"), (27, "الفصل 3: البيت القريب من البحيرة", "schroon"),
                    (32.8, "Chapter 12: In which the old lighthouse keeper finally writes the letter he has been putting off for thirty-one winters", "wintersky")):
    img = Image.open(f"pictures/{p}.png").convert("RGB"); _, q = words.title_card(img, title, light=words.lamp(img))
    # the letters' mask again: where the card differs from the picture by ink
    small, big = words.parted(words.without_emoji(title)); b = words.lay_out(big, room=1060, big=92, small=52, most=3); o = words.lay_out(small, room=900, big=34, small=34, most=1) if small else None
    h = b.mask.height + (o.mask.height - 12 if o else 0); w = max(b.mask.width, o.mask.width if o else 0)
    _, x, y = words.quiet_place(img, (w, h), light=words.lamp(img), keep_out=[(0, .80, 1, 1)])
    a, c = measure(frame("samples/words_4_titles_of_every_kind.mp4", t), b.mask, (x + (w - b.mask.width) // 2, y + (o.mask.height - 12 if o else 0))); print("title", p, t, "95% of the surround at least", a, "| typical", c)
