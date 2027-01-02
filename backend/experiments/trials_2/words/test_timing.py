"""How well do today's caption timings (services/caption_timing.by_pauses) find the words of a story take? Against the truth: espeak-ng tells
when each word begins. The reader is made uneven on purpose (pace changes by sentence, breaths inside sentences)."""
import ctypes as C, json, random, statistics as st, struct, sys, time, wave, resource
from pathlib import Path
from app.services import caption_timing as ct, captions, sound_clips
import tales

es = C.CDLL("libespeak-ng.so.1")
class Ev(C.Structure):
    _fields_ = [("type", C.c_int), ("uid", C.c_uint), ("pos", C.c_int), ("length", C.c_int), ("ms", C.c_int), ("sample", C.c_int),
                ("user", C.c_void_p), ("id", C.c_char * 8)]
CB = C.CFUNCTYPE(C.c_int, C.POINTER(C.c_short), C.c_int, C.POINTER(Ev))
RATE = es.espeak_Initialize(2, 500, None, 0)
buf, evs = bytearray(), []
@CB
def got(wav, n, ev):
    if wav and n: buf.extend(C.string_at(wav, n * 2))
    i = 0
    while ev[i].type:
        if ev[i].type == 1: evs.append((ev[i].pos, ev[i].ms / 1000))
        i += 1
    return 0
es.espeak_SetSynthCallback(got)

def say(text, wpm, voice):
    """(pcm, [start of each word of text.split()])"""
    buf.clear(); evs.clear()
    es.espeak_SetVoiceByName(voice.encode()); es.espeak_SetParameter(1, int(wpm), 0)
    b = text.encode()
    es.espeak_Synth(b, len(b) + 1, 0, 1, 0, 1, None, None); es.espeak_Synchronize()
    at, starts = 1, []
    where = dict()
    for p, s in evs: where.setdefault(p, s)
    for w in text.split(" "):
        near = [s for p, s in where.items() if at <= p < at + len(w)]
        starts.append(near[0] if near else None); at += len(w) + 1
    return bytes(buf), starts

def dirty(pcm, rng, truth_gaps):
    """Room noise under everything and an audible breath in every longer pause, as a real recording has."""
    a = list(memoryview(pcm).cast("h")); room = 32768 * 10 ** (-52 / 20); n = len(a)
    out = [v + rng.gauss(0, room) for v in a]
    for s, e in truth_gaps:
        if e - s > .42:
            i0 = int((e - .30) * RATE); m = int(.24 * RATE)
            for i in range(m):
                if i0 + i < n: out[i0 + i] += rng.gauss(0, 32768 * 10 ** (-34 / 20)) * (1 - abs(2 * i / m - 1))
    return struct.pack(f"<{n}h", *[max(-32768, min(32767, int(v))) for v in out])

def read(text, voice, seed, wpm, jitter, breaths, noisy=False):
    """A take of `text`, and the truth."""
    rng = random.Random(seed); pcm, truth, words = bytearray(), [], text.split()
    frag, frags = [], []
    for w in words:
        frag.append(w)
        if captions.ends_sentence(w): frags.append((frag, rng.uniform(.45, 1.1))); frag = []
        elif captions.ends_clause(w) and rng.random() < .75: frags.append((frag, rng.uniform(.15, .45))); frag = []
        elif len(frag) > 3 and rng.random() < breaths: frags.append((frag, rng.uniform(.15, .4))); frag = []
    if frag: frags.append((frag, 0))
    holes = []
    for f, gap in frags:
        p, s = say(" ".join(f), wpm * rng.uniform(1 - jitter, 1 + jitter), voice)
        a = memoryview(p).cast("h"); k = len(a) - 1
        while k > 0 and abs(a[k]) < 60: k -= 1       # espeak's own tail of silence
        base = len(pcm) / 2 / RATE
        truth += [None if x is None else base + x for x in s]
        pcm += p[:(k + 1) * 2] + bytes(int(gap * RATE) * 2)
        holes.append((len(pcm) / 2 / RATE - gap, len(pcm) / 2 / RATE))
    return (dirty(bytes(pcm), rng, holes) if noisy else bytes(pcm)), truth, words

work = Path("work/timing"); work.mkdir(parents=True, exist_ok=True)
rows = []
for name, voice, wpm, jitter, breaths, whisper, target in (
        ("even reader", "en-gb", 130, .05, 0, False, -20.0), ("uneven reader", "en-gb", 130, .18, .05, False, -20.0),
        ("slow sleep voice, -24 LUFS", "en-gb", 105, .15, .07, True, -24.0), ("whisper, -24 LUFS", "en-gb+whisper", 105, .15, .07, True, -24.0),
        ("slow sleep voice with room noise and breaths", "en-gb", 105, .15, .07, True, -24.0)):
    errs, caps, base, capbase, found, secs, cpu, over = [], [], [], [], 0, 0, 0, []
    n = 0
    for c, (_, body) in enumerate(tales.PARTS):
        for text in sound_clips.split_text(" ".join(body.split()), 1800):
            n += 1
            raw, truth, words = read(text, voice, 10 * c + len(name), wpm, jitter, breaths, 'noise' in name)
            f = work / "raw.wav"
            with wave.open(str(f), "wb") as w: w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(raw)
            a = memoryview(raw).cast("h"); first = next(i for i, v in enumerate(a) if abs(v) >= 32768 * 10 ** (-50 / 20)) / RATE
            out = work / "take.wav"
            q = sound_clips.process_voice(f.read_bytes(), out, whisper=whisper, target=target, deess="")  # the app's own trimming
            secs += q["duration"]
            r0 = resource.getrusage(resource.RUSAGE_CHILDREN); t0 = time.process_time()
            sp = ct.spoken_words(text, out)
            r1 = resource.getrusage(resource.RUSAGE_CHILDREN); cpu += time.process_time() - t0 + r1.ru_utime + r1.ru_stime - r0.ru_utime - r0.ru_stime
            tot = [0.0]
            for w in words: tot.append(tot[-1] + captions.word_weight(w))
            flat = [x / tot[-1] * q["duration"] for x in tot]
            if not sp: print(name, "clip", c, "not found"); continue
            found += 1
            assert len(sp) == len(words), (len(sp), len(words))
            tr = [None if t is None else max(0, t - first) for t in truth]
            errs += [s.start - t for s, t in zip(sp, tr) if t is not None]
            base += [x - t for x, t in zip(flat, tr) if t is not None]
            k = 0
            for t in captions.chunk_texts(text, 12):
                m = len(t.split())
                if tr[k] is not None: caps.append(sp[k].start - tr[k]); capbase.append(flat[k] - tr[k])
                k += m
    def q_(v):
        v = sorted(abs(x) for x in v); return dict(median=round(st.median(v), 2), p95=round(v[int(.95 * (len(v) - 1))], 2), worst=round(v[-1], 2))
    rows.append(dict(reader=name, takes=f"{found}/{n}", audio_s=round(secs), cpu_s_per_hour=round(cpu / secs * 3600), word_start=q_(errs), caption_start=q_(caps),
                     caption_start_if_only_take_length_known=q_(capbase)))
    print(json.dumps(rows[-1]), flush=True)
Path("work/timing.json").write_text(json.dumps(rows, indent=1))
