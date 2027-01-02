"""TRIAL. Which movement a chapter's picture gets, from the script's own beds.

    hear(text)                what one bed description says: kind, where the listener is, how strong
    hear_chapter(doc, index)  the same for a chapter: every ambience bed HEARD in it, also one that
                              started in an earlier chapter, weighed by how much of the chapter it covers
    decide(heard, picture, place, window)
                              the movement for one picture, or nothing, and why in plain words

"none" is the answer whenever the words, or the picture, don't settle it. No model call.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

KINDS = ("none", "rain", "snow", "mist", "fireflies", "dust")


@dataclass(frozen=True)
class Heard:
    kind: str = "none"
    place: str = "?"  # where the listener is: in | out | ?
    amount: float = 1.0
    why: str = ""


def _w(*words: str) -> re.Pattern:
    return re.compile(r"(?<!\w)(?:" + "|".join(words) + r")(?!\w)")


# Things that carry a weather word and aren't weather.
_TRAPS = _w(r"snow ?globes?", r"rain ?sticks?", r"rain ?makers?", r"rain ?forests?", r"rain ?coats?", r"rain ?barrels?", r"snow ?shoes?",
            r"snow ?mobiles?", r"fog ?horns?", r"fog machine", r"dust ?storms?", r"rain ?bows?", r"brain ?storm\w*", r"shower curtain",
            r"snow ?drops?", r"dust ?bins?", r"white noise", r"(?:storm|shower|rain|hail|blizzard) of (?!rain|snow|hail|water)\w+",
            r"steam (?:train|engine|locomotive|whistle|iron|radiator)")
# From these words on, something is only compared or remembered, not heard.
_LIKE = re.compile(r"\b(?:sounds?|sounding|sounded)?\s*(?:almost |just |much |a bit |a little )*(?:like|as if|as though|reminiscent of|resembling)\b[^,;.]*")
_RAIN = r"(?:rain\w*|drizzl\w*|downpours?|showers?|storms?|thunderstorms?|snow\w*|blizzards?|fog\w*|mist\w*|regen|lluvia|pluie|regn|pioggia|chuva)"
_OVER = [re.compile(p) for p in (
    rf"\b(?:no|without|not any|never any|no more)\s+(?:\w+\s+)?{_RAIN}\b",
    rf"\b(?:after|before|between|since|until)\s+(?:the |a |some |last |an )?(?:\w+\s+)?{_RAIN}\b",
    rf"\b{_RAIN}\s+(?:has |have |had |is |was |just |finally )*(?:stopped|stops|ended|ending|over(?=\s*(?:$|[,;.]|and\b|now\b))|gone|passed|cleared|clearing|melting|fades? away|lifting|lifts)\b",
)]

_RAINS = _w(r"rain", r"rains", r"raining", r"rainy", r"rainfall", r"rain ?drops?", r"rain ?storms?", r"drizzl\w+", r"downpours?",
            r"cloudbursts?", r"rain showers?", r"thunder ?storms?", r"regen\w*", r"nieselregen", r"lluvia", r"llovizna", r"pluie",
            r"regn", r"pioggia", r"chuva", r"sleet", r"patter of (?:water )?droplets")
_STORM = _w(r"storms?", r"stormy", r"gale")
_SNOWS = _w(r"snow ?fall", r"snow ?falling", r"falling snow", r"snowing", r"snow ?flakes?", r"snow ?storms?", r"blizzards?", r"blowing snow",
            r"drifting snow", r"snow (?:is |gently |softly |quietly )*(?:falling|falls|drifting|blowing|swirling|settling)", r"flurries",
            r"schneefall", r"nevada", r"nevando", r"snöfall", r"schneesturm")
_MISTS = _w(r"mist", r"mists", r"misty", r"fog", r"fogs", r"foggy", r"haze", r"hazy", r"nebel", r"neblig", r"niebla", r"brume", r"brouillard",
            r"dimma", r"waterfalls?")
_GLOWS = _w(r"fire ?fl(?:y|ies)", r"lightning bugs?", r"glow ?worms?")
_CRICKETS = _w(r"crickets", r"cricket (?:song|chirp\w*|chorus)", r"katydids?", r"grillen", r"grillos", r"syrsor")
_DARK = _w(r"nights?", r"night ?time", r"evenings?", r"dusk", r"twilight", r"midnight", r"moon\w*", r"nacht", r"noche", r"owls?")
_DUSTS = _w(r"dusty", r"dust motes?", r"attic", r"library", r"barn", r"hay ?loft", r"sunlit", r"sunbeams?", r"old bookshop", r"bookshop",
            r"archive", r"fire ?place", r"hearth", r"wood ?stove", r"log fire", r"candles?", r"candle ?light", r"workshop", r"crackling fire",
            r"fire inside", r"church", r"chapel", r"cathedral", r"kamin\w*", r"chimenea")
_COLD = _w(r"winter\w*", r"frozen", r"frost\w*", r"ice", r"icy", r"snow\w*", r"cold")
_DAY = _w(r"midday", r"noon", r"day ?time", r"morning", r"sunny", r"afternoon", r"sunrise", r"dawn")

_IN = _w(r"windows?", r"window ?panes?", r"panes?", r"roofs?", r"roof ?tops?", r"rooms?", r"bed ?rooms?", r"kitchen", r"attic", r"library", r"inside",
         r"indoors?", r"interior", r"muffled", r"tent", r"cabin", r"cottage", r"hut", r"house", r"barn", r"church", r"chapel", r"cathedral",
         r"hall", r"corridor", r"caf[eé]", r"coffee ?shop", r"tavern", r"inn", r"train", r"carriage", r"car", r"bus", r"ship'?s? cabin",
         r"spaceship", r"greenhouse", r"conservatory", r"cave", r"cavern", r"office", r"shop", r"bookshop", r"fire ?place", r"hearth", r"stove", r"skylight",
         r"fenster\w*", r"dach", r"zimmer", r"ventana", r"techo", r"tejado", r"fen[eê]tre", r"toit", r"f[oö]nster\w*", r"tak", r"finestra",
         r"walls?", r"shutters?", r"canvas", r"study", r"parlou?r", r"theat(?:re|er)", r"fan", r"radiator", r"next door", r"elevator", r"museum")
_OUT = _w(r"lakes?", r"forests?", r"woods", r"woodland", r"trees?", r"leaves", r"meadows?", r"fields?", r"grass", r"gardens?", r"park", r"harbou?rs?",
          r"sea", r"ocean", r"beach", r"shore", r"waves", r"river", r"brook", r"stream", r"creek", r"waterfalls?", r"streets?", r"alley", r"city", r"town", r"village",
          r"mountains?", r"hills?", r"moors?", r"plains?", r"desert", r"dunes?", r"valley", r"jungle", r"rain ?forest", r"swamp", r"pond", r"balcony", r"porch",
          r"camp ?fire", r"bonfire", r"path", r"road", r"cicadas", r"birds?", r"crickets?", r"fireflies", r"wald", r"bosque", r"skog", r"pier", r"docks?",
          r"open air", r"outdoors?", r"countryside", r"canal", r"marsh\w*", r"branches", r"pines?", r"birdsong", r"cowbells?", r"courtyard", r"water")
# "outside", with somebody inside to say so.
_FROM_INSIDE = _w(r"outside", r"draußen", r"afuera", r"beyond the (?:window|wall|walls|glass)", r"on the other side of the")
_OUTRIGHT = _w(r"balcony", r"porch", r"outdoors?", r"open air", r"street", r"veranda", r"pier")
_SOFT = _w(r"soft", r"softly", r"light", r"gentle", r"gently", r"faint", r"distant", r"far", r"drizzl\w+", r"quiet", r"slow", r"thin", r"leichter?", r"suave", r"sparse")
_HARD = _w(r"heavy", r"hard", r"hammering", r"pouring", r"downpours?", r"storms?", r"blizzards?", r"torrential", r"lashing", r"thick", r"dense")
_FAR = re.compile(r"\b(?:distant|far(?:away| away)?)\s+(?:thunder)?storms?\b")
_BATH = re.compile(r"\bshowers?\b(?=.*\b(?:running|bathroom|tiles|next room)\b)|\bbathroom\b")


def _plain(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text or "").lower().replace("-", " ").replace("’", "'").split())


def hear(text: str) -> Heard:
    """What one ambience description says. The order matters: what falls from
    the sky first, then what hangs in the air, then living light, then dust."""
    t = _plain(text)
    if not t:
        return Heard(why="no description")
    full = t
    t = _TRAPS.sub(" ", t)
    t = _LIKE.sub(" ", t)
    for p in _OVER:
        t = p.sub(" ", t)
    t = _BATH.sub(" ", t)
    inside, outside = bool(_IN.search(t)), bool(_OUT.search(full))
    if _FROM_INSIDE.search(t) and not _OUTRIGHT.search(t):
        place = "in"
    elif inside and not _OUTRIGHT.search(t):
        place = "in"  # "rain on a cabin roof": heard from under it
    else:
        place = "out" if outside else "?"
    amount = 0.6 if _SOFT.search(t) and not _HARD.search(t) else 1.4 if _HARD.search(t) else 1.0

    def said(p: re.Pattern) -> str:
        m = p.search(t)
        return m.group(0) if m else ""

    if said(_SNOWS):
        return Heard("snow", place, amount, f'"{said(_SNOWS)}"')
    if said(_RAINS):
        return Heard("rain", place, amount, f'"{said(_RAINS)}"')
    if said(_STORM) and not _FAR.search(t) and not _COLD.search(t):
        return Heard("rain", place, amount, f'"{said(_STORM)}" (a storm usually brings rain)')
    if said(_MISTS) and place != "in":
        return Heard("mist", place, amount, f'"{said(_MISTS)}"')
    if said(_GLOWS) and place != "in":
        return Heard("fireflies", place, amount, f'"{said(_GLOWS)}"')
    if said(_CRICKETS) and place != "in" and not said(_COLD) and not said(_DAY):
        return Heard("fireflies", place, 0.7, f'"{said(_CRICKETS)}": a warm night')
    if said(_DUSTS) and place != "out":
        return Heard("dust", "in", amount, f'"{said(_DUSTS)}"')
    return Heard("none", place, 1.0, "nothing in the words moves through the air")


def _weight(item) -> float:  # noqa: ANN001 - roughly the item's seconds
    if item.kind == "speech":
        return 0.5 * len(item.spoken_text.split()) + 0.5
    if item.kind == "pause":
        return item.seconds or 1.0
    return 0.5 if item.kind == "sfx" else 0.0


def chapter_beds(doc, index: int) -> list[tuple[str, float]]:  # noqa: ANN001
    """(description, the share of the chapter it is heard in) for every
    ambience bed, also one still playing from an earlier chapter."""
    spans = [(n, _weight(i)) for n, i in enumerate(doc.items) if i.chapter == index]
    total = sum(w for _, w in spans) or 1.0
    out = []
    for b in doc.beds:
        if b.layer != "ambience":
            continue  # a music bed called "gentle rain" is a tune
        last = b.stop_item if b.stop_item is not None else len(doc.items)
        part = sum(w for n, w in spans if b.start_item <= n < last) / total
        if part > 0:
            out.append((b.prompt, part))
    return out


def hear_chapter(doc, index: int, most: float = 0.6) -> Heard:  # noqa: ANN001
    """One picture shows the whole chapter, so its movement has to fit most of
    it: a rain that stops halfway would keep falling in silence."""
    votes: dict[str, float] = {}
    first: dict[str, Heard] = {}
    for text, part in chapter_beds(doc, index):
        h = hear(text)
        votes[h.kind] = votes.get(h.kind, 0.0) + part
        first.setdefault(h.kind, h)
    if not votes:
        return Heard(why="the chapter has no ambience")
    kind = max(votes, key=votes.get)
    if kind == "none" or votes[kind] >= most:
        return first[kind]
    return Heard(why=f"{kind} is heard in only {votes[kind]:.0%} of the chapter")


@dataclass(frozen=True)
class Movement:
    air: str = "none"
    amount: float = 1.0
    why: str = ""
    ask: str = ""  # what one answer from the person would allow


def decide(heard: Heard, seen, *, place: Optional[str] = None, window=None) -> Movement:  # noqa: ANN001 - seen: air.Seen
    """`place`: what the PICTURE shows, as its maker said: "out", "in" or None (nobody said).
    Where the listener is can't stand in for it: "rain on a cabin roof" goes as well with
    the cabin from outside as with its room."""
    k, n = heard.kind, heard.amount
    if k == "none":
        return Movement(why=heard.why)
    if k == "dust":
        if place == "out":
            return Movement(why="dust belongs in a room, and the picture is outdoors")
        if seen.light is None:
            return Movement(why="no single light in the picture for dust to float in")
        return Movement("dust", n, f"{heard.why}, and the picture has a light")
    if k == "fireflies" and seen.bright > 70:
        return Movement(why="fireflies need a dark picture")
    if window and k in ("rain", "snow"):
        return Movement(k, max(1.0, n), f"{heard.why}, behind the marked window")
    if place is None:
        return Movement(why=f"{k} was heard, but nobody said whether the picture is outdoors", ask="Is this picture outdoors, or a room?")
    if place == "in":
        return Movement(why=f"{k} in a room would look wrong, and no window is marked", ask="Draw a box around the window.")
    if k == "rain" and seen.sunny > 0.25:
        return Movement(why="the sun is out in this picture; rain would look pasted on")
    return Movement(k, n, heard.why)
