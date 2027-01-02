"""Can the picture itself say whether it is outdoors? 100 photos, labelled by eye from two contact sheets.
WRONG: falling rain over the whole frame would look wrong (rooms, still lifes, views through a window)."""
import glob, os
from PIL import Image, ImageFilter, ImageStat
WRONG = {0,2,4,6,8,20,24,26,30,36,40,42,48,56,60,80,225,248,250,252,208,305,307,265,315}
SKIP = {210,32,311,240}
def features(p):
    im = Image.open(p).convert("RGB").resize((160, 90), Image.BOX); g = im.convert("L")
    top, low = g.crop((0, 0, 160, 18)), g.crop((0, 45, 160, 90))
    e = g.filter(ImageFilter.FIND_EDGES)
    hsv = im.convert("HSV").split()[1]
    return dict(up=ImageStat.Stat(top).mean[0] - ImageStat.Stat(low).mean[0], rough=ImageStat.Stat(e.crop((2, 2, 158, 18))).mean[0],
                even=ImageStat.Stat(top).stddev[0], warm=ImageStat.Stat(im.crop((0,0,160,18))).mean[0]-ImageStat.Stat(im.crop((0,0,160,18))).mean[2])
def outdoors(f):
    """Open sky: the top is brighter than the bottom, smooth, and not warm."""
    return f["up"] > 25 and f["rough"] < 14 and f["even"] < 45 and f["warm"] < 25
if __name__ == "__main__":
    t = dict(yes_right=0, yes_wrong=[], no_right=0, no_missed=[])
    for p in sorted(glob.glob("dl/th/*.jpg"), key=lambda p: int(os.path.basename(p)[:-4])):
        n = int(os.path.basename(p)[:-4])
        if n in SKIP: continue
        f = features(p); y = outdoors(f); w = n in WRONG
        if y and not w: t["yes_right"] += 1
        elif y: t["yes_wrong"].append((n, {k: round(v) for k, v in f.items()}))
        elif w: t["no_right"] += 1
        else: t["no_missed"].append(n)
    print("says outdoors, is:", t["yes_right"], "| says outdoors, ISN'T:", t["yes_wrong"])
    print("says can't tell: indoors", t["no_right"], "| outdoors missed", len(t["no_missed"]), t["no_missed"])
