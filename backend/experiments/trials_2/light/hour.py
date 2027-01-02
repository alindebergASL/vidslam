"""An hour's plan without rendering it: how often the light moves and how many GOPs are distinct. Six pictures, all with a
lamp (the worst case), sentences of 3 to 9 s, pauses as in PAUSES, a 7 s silence between chapters."""
import random, voicelight as vl
PAUSES = {"few long": [(1.0, 70), (2.0, 20), (3.5, 8), (6, 2)], "sleep story": [(1.2, 50), (2.5, 25), (4, 15), (7, 10)]}
CPU = {"still": (3.5, 0.95), "moving 16 s": (29.5, 1.16)}  # master, GOP: measured here
for name, ps in PAUSES.items():
    rng = random.Random(1); t, v, ch = 3.0, [], [0.0]
    while t < 3590:
        d = rng.uniform(3, 9); v.append((t, t + d)); t += d + rng.choices([p for p, _ in ps], [w for _, w in ps])[0]
        if t > 600 * len(ch): ch.append(t); t += 7
    for man, m in vl.MANNERS.items():
        p = vl.voice_path(v, 3600, m); ups = sum(a < 1 and b == 1 for a, b in zip(p, p[1:]))
        row = []
        for cam, (ma, c) in CPU.items():
            ph = 1 if cam == "still" else 16
            look = lambda g: sum(g >= x for x in ch) - 1
            n = len({(look(g), g % ph, p[g], p[g + 1]) for g in range(3600)}) + 5 * 4 + 20  # dissolves and the ends
            row.append(f"{cam}: {n} distinct GOPs, {(ma * 6 + n * c) / 60:.1f} CPU min")
        print(f"{name:12s} {man:9s} light goes down and up {ups:3d} times; " + "; ".join(row))
