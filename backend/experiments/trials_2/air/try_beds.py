import sys
from movement import hear
import beds_test
rows = getattr(beds_test, sys.argv[1] if len(sys.argv) > 1 else "BEFORE")
bad = place_bad = shown = wrong_shown = 0
for text, kind, place in rows:
    h = hear(text)
    ok = h.kind in kind.split("|")
    bad += not ok
    shown += h.kind != "none"
    wrong_shown += (not ok) and h.kind != "none"
    pok = place == "?" or h.place == place
    place_bad += not pok
    if not ok or not pok:
        print(f"{'KIND ' if not ok else ''}{'PLACE' if not pok else ''} | {text!r}: wanted {kind}/{place}, got {h.kind}/{h.place} ({h.why})")
print(f"{len(rows)} descriptions, kind wrong {bad} (of which something shown that shouldn't be: {wrong_shown}), place wrong {place_bad}; movement shown for {shown}")
