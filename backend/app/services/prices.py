"""Rough prices in plain words for pickers and buttons ("about $0.04 per
image"), from what the model catalog knows. Empty text = price unknown."""
from __future__ import annotations

import re
from typing import Optional


def money(usd: Optional[float]) -> str:
    """$0.30, $0.04, $0.018, $0.0006: enough digits to show the price.
    A positive price too small to show in 4 digits is "" (unknown), never
    "$0.0000"."""
    if usd is None:
        return ""
    x = float(usd)
    if x <= 0:
        return "$0"
    if round(x, 4) <= 0:
        return ""
    if x >= 0.1:
        return f"${x:.2f}"
    for digits in (2, 3, 4):
        if round(x, digits) > 0 and abs(round(x, digits) - x) < x * 0.1:
            return f"${x:.{digits}f}"
    return f"${x:.4f}"


def _sku_audio(key: str) -> Optional[bool]:
    """Whether a pricing SKU is for video with sound (True), without it
    (False), or doesn't say (None)."""
    k = key.lower()
    if "audio" not in k:
        return None
    return not any(w in k for w in ("without", "no_audio", "no-audio", "noaudio", "silent", "mute"))


def _per_second(entry: dict, audio: Optional[bool] = None) -> Optional[float]:
    """Price per second of video. `audio` picks the price with (True) or
    without (False) sound where the catalog has both; None: the lowest."""
    if audio:
        rate = entry.get("audio_price_per_second")
        if isinstance(rate, (int, float)) and rate > 0:
            return float(rate)
    rate = entry.get("price_per_second")
    if isinstance(rate, (int, float)) and rate > 0:
        return float(rate)
    rates: list[tuple[float, Optional[bool]]] = []
    for k, v in (entry.get("pricing_skus") or {}).items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0 and ("second" in k.lower() or k.lower() in ("duration", "per_second")):
            rates.append((f, _sku_audio(k)))
    if not rates:
        return None
    if audio is not None:
        # The SKU for this choice; else one that doesn't mention sound.
        for says in (bool(audio), None):
            hit = [f for f, a in rates if a is says]
            if hit:
                return min(hit)
    return min(f for f, _ in rates)


# A size, or a quality and a size, as OpenRouter names a price's variant:
# "2k", "768", "high_2k", "ultra_high_resolution".
_SIZED = re.compile(r"^(?:(?P<quality>[a-z_]+)_)?(?P<size>\d+(?:\.\d+)?k|\d+|resolution)$")


def _endpoint_price(rows: list[dict], settings: dict) -> Optional[tuple[float, bool, float]]:
    """One endpoint's price for a picture made with `settings`: (USD, whether
    that is only the most it can be, USD more per reference picture). None:
    not priced per picture (per token or megapixel)."""
    plain: Optional[float] = None
    sized: list[tuple[str, str, float]] = []
    per_ref = 0.0
    for row in rows:
        what, unit = row.get("billable"), row.get("unit")
        variant = str(row.get("variant") or "").lower()
        try:
            usd = float(row.get("cost_usd"))
        except (TypeError, ValueError):
            return None
        if what in ("input_image", "input_reference") and unit in ("image", "request"):
            per_ref = max(per_ref, usd)
        elif what == "output_image" and variant and not _SIZED.match(variant):
            continue  # an extra the app doesn't ask for (a style, more thinking)
        elif what == "output_image" and unit != "image":
            return None
        elif what == "output_image" and not variant:
            plain = usd
        elif what == "output_image":
            m = _SIZED.match(variant)
            sized.append((m["quality"] or "", m["size"], usd))
    size, quality = (str(settings.get(k) or "").lower() for k in ("resolution", "quality"))
    # Sizes said in words ("high_resolution") don't say which size they are.
    vague = any(s == "resolution" for _, s, _ in sized)
    hits = {usd for q, s, usd in sized if s == size and (not q or not quality or q == quality)}
    if len(hits) == 1:
        return hits.pop(), False, per_ref
    if not hits and plain is not None and not vague:
        return plain, False, per_ref
    most = hits or {usd for *_, usd in sized} | ({plain} if plain is not None else set())
    return (max(most), True, per_ref) if most else None


def openrouter_image_price(endpoints: list[dict], settings: dict) -> Optional[dict]:
    """What a picture made with `settings` costs on an OpenRouter model, from
    its published endpoints: {"usd", "up_to", "per_ref"}. The dearest endpoint
    counts, since any may serve it. None when one isn't priced per picture."""
    found = [_endpoint_price(ep.get("pricing") or [], settings) for ep in endpoints]
    if not found or any(f is None or f[0] <= 0 for f in found):
        return None
    usd, up_to, _ = max(found)
    return {"usd": usd, "up_to": up_to, "per_ref": max(f[2] for f in found)}


def known_picture_price(published: Optional[dict], billed: Optional[float], billed_with_refs: Optional[float],
                        measured: Optional[float]) -> Optional[dict]:
    """The best price for a picture on an OpenRouter model: the published one
    where it is exact, else what one really cost lately, else the most it can
    be, else what was measured. `with_refs`: what one with reference pictures
    really cost, None when unknown."""
    if published and not published.get("up_to"):
        out = dict(published)
    elif billed:
        out = {"usd": billed, "up_to": False, "per_ref": (published or {}).get("per_ref") or 0.0}
    elif published:
        out = dict(published)
    elif measured:
        out = {"usd": measured, "up_to": False, "per_ref": 0.0}
    elif billed_with_refs:
        out = {"usd": None, "up_to": False, "per_ref": 0.0}
    else:
        return None
    return {**out, "with_refs": billed_with_refs or None}


def _openrouter_image_text(price: dict) -> str:
    usd, real = price.get("usd"), price.get("with_refs")
    word = "up to" if price.get("up_to") else "about"
    plain = f"{word} {money(usd)}" if usd and money(usd) else ""
    if real:
        refs = f"about {money(real)}" if money(real) else ""
    else:
        refs = f"{word} {money(usd + (price.get('per_ref') or 0))}" if plain else ""
    parts = [f"{plain} per image"] if plain else []
    if refs and refs != plain:
        parts.append(f"{refs} with reference pictures")
    return "; ".join(parts)


def image_price(entry: dict) -> Optional[float]:
    """Price of one OUTPUT picture, or None when the catalog doesn't say.

    OpenRouter's `pricing.image` is the price per INPUT image, and
    `image_output` is per token, so neither is a per-picture price: its
    entries carry the one read from the model's endpoints as `picture_price`
    (openrouter_image_price), or none. Entries built locally (Runware, Sogni)
    have a real per-picture `image` price."""
    if (entry.get("provider") or "") == "openrouter":
        return (entry.get("picture_price") or {}).get("usd")
    pricing = entry.get("pricing") or {}
    for key in ("image", "per_image"):
        v = pricing.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


FREE_SPARK = "free (Free Spark)"


def sogni_image_text(usd: float) -> str:
    """One Sogni picture's price as Spend counts it (a picture model's or an
    editor's): "about $0.15 per image", or "free (Free Spark)" at 0."""
    return f"about {money(usd)} per image" if usd > 0 else FREE_SPARK


def _sogni_price_text(model: str, kind: str) -> str:
    """A Sogni model's price as Spend will count it: Free Spark models are
    free unless SOGNI_COUNT_FREE_SPARK is on. A picture made with reference
    pictures runs on an edit model, so the text also says when that one is
    free and the plain picture isn't, or the other way round."""
    from ..providers import sogni

    if kind == "video":
        rate = sogni.video_spend_rate_usd(model)
        return f"about {money(rate * 5)} per 5 s" if rate > 0 else FREE_SPARK
    usd = sogni.image_spend_usd(model)
    text = sogni_image_text(usd)
    # The editor a guide or place picture sends it to (with_pictures has
    # the editor for each kind of picture, which Studio shows once picked).
    editor = sogni.editor_for(model, "guide")
    if editor is not None:
        ref_usd = sogni.edit_spend_usd(editor.selector, 1)
        if (ref_usd > 0) != (usd > 0):
            text += f"; {f'about {money(ref_usd)}' if ref_usd > 0 else 'free'} with reference pictures"
    return text


def price_text(entry: Optional[dict], kind: str, *, audio: Optional[bool] = None) -> str:
    """"about $0.04 per image" / "about $0.30 per 5 s" for a catalog entry.
    A video's `audio`: priced with (True) or without (False) sound where
    that differs (Sogni's doesn't); None: the lowest price."""
    if not entry:
        return ""
    if entry.get("price_text"):
        return str(entry["price_text"])
    if (entry.get("provider") or "") == "sogni" and entry.get("id") and kind in ("image", "video"):
        return _sogni_price_text(str(entry.get("id") or ""), kind)
    if kind == "image" and entry.get("picture_price"):
        return _openrouter_image_text(entry["picture_price"])
    if kind == "image":
        usd = image_price(entry)
        shown = money(usd) if usd else ""
        return f"about {shown} per image" if shown else ""
    if kind == "video":
        rate = _per_second(entry, audio)
        shown = money(rate * 5) if rate else ""
        return f"about {shown} per 5 s" if shown else ""
    return ""
