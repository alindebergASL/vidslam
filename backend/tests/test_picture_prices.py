"""Real prices per picture for OpenRouter's image models, read from each
model's published endpoints at the settings the app asks for."""
from __future__ import annotations

import httpx
import pytest
import respx

from .test_models_catalog import GEM, GEMINI_MODELS, OR, VIDEOS, _real


def _out(usd, variant=None, unit="image", billable="output_image") -> dict:
    return {"billable": billable, "unit": unit, "cost_usd": usd, **({"variant": variant} if variant else {})}


def _ep(*pricing, **params) -> dict:
    return {"pricing": list(pricing),
            "supported_parameters": {k: {"type": "enum", "values": v} for k, v in params.items()}}


def _text(*endpoints, **settings) -> str:
    from app.services.prices import openrouter_image_price, price_text

    price = openrouter_image_price(list(endpoints), settings)
    return price_text({"provider": "openrouter", "picture_price": price}, "image")


@pytest.mark.parametrize("pricing,settings,said", [
    ([_out(0.04)], {}, "about $0.04 per image"),
    # The size asked for, else the plain price.
    ([_out(0.13), _out(0.15, "2k"), _out(0.17, "4k")], {"resolution": "2K"}, "about $0.15 per image"),
    ([_out(0.13), _out(0.15, "2k"), _out(0.17, "4k")], {"resolution": "1K"}, "about $0.13 per image"),
    ([_out(0.03, "low_2k"), _out(0.045, "high_2k"), _out(0.21, "high_4k")],
     {"resolution": "2K", "quality": "high"}, "about $0.045 per image"),
    # Which of these it will be isn't said: the most it can be.
    ([_out(0.06, "low_2k"), _out(0.08, "medium_2k"), _out(0.04, "low_1k")], {"resolution": "2K"},
     "up to $0.08 per image"),
    ([_out(0.02), _out(0.035, "high_resolution"), _out(0.079, "ultra_high_resolution")], {"resolution": "2K"},
     "up to $0.08 per image"),
    # Extras the app doesn't ask for.
    ([_out(0.06), _out(0.07, "moodboards"), _out(0.02, "high_thinking_surcharge", unit="request")],
     {"resolution": "1K"}, "about $0.06 per image"),
    # Pictures sent along are billed too.
    ([_out(0.06), _out(0.02, billable="input_image")], {}, "about $0.06 per image; about $0.08 with reference pictures"),
    ([_out(0.04), _out(0, billable="input_image")], {}, "about $0.04 per image"),
    # Not a price per picture.
    ([_out(0.00003, unit="token")], {"resolution": "2K"}, ""),
    ([_out(0.014), _out(0.001, unit="megapixel")], {}, ""),
    ([_out(None)], {}, ""),
    ([], {}, ""),
])
def test_the_price_for_what_is_asked(pricing, settings, said):
    assert _text(_ep(*pricing), **settings) == said


def test_the_dearest_endpoint_counts_and_every_one_must_say():
    assert _text(_ep(_out(0.04)), _ep(_out(0.05))) == "about $0.05 per image"
    assert _text(_ep(_out(0.04)), _ep(_out(0.00003, unit="token"))) == ""
    assert _text() == ""


@respx.mock
def test_the_model_list_and_ambient_show_them(auth_client, monkeypatch):
    from app.services import ambient, model_catalog

    _real(monkeypatch)
    ids = ("made/flat", "made/tokens", "google/gemini-nano-banana-2.1")
    respx.get(f"{OR}/models").mock(return_value=httpx.Response(200, json={"data": []}))
    respx.get(f"{OR}/videos/models").mock(return_value=httpx.Response(200, json=VIDEOS))
    respx.get(f"{GEM}/models").mock(return_value=httpx.Response(200, json=GEMINI_MODELS))
    respx.get(f"{OR}/images/models").mock(return_value=httpx.Response(200, json={"data": [{"id": i} for i in ids]}))
    flat = respx.get(f"{OR}/images/models/made/flat/endpoints").mock(return_value=httpx.Response(
        200, json={"endpoints": [_ep(_out(0.03), _out(0.09, "2k"), resolution=["1K", "2K"])]}))
    for i in ids[1:]:
        respx.get(f"{OR}/images/models/{i}/endpoints").mock(return_value=httpx.Response(
            200, json={"endpoints": [_ep(_out(0.00003, unit="token"), resolution=["1K", "2K"])]}))

    def shown() -> list[str]:
        assert auth_client.post("/api/models/refresh").status_code == 200
        rows = {m["id"]: m["price_text"] for m in auth_client.get("/api/providers/openrouter/image-models").json()}
        return [rows[i] for i in ids]

    # Billed per token: the price measured in the app, or none.
    want = ["about $0.09 per image", "", "about $0.06 per image"]
    assert shown() == want
    assert ambient._still_model_cost("made/flat") == 0.09
    assert ambient._still_model_cost("made/tokens") == 0.04  # the general estimate, as before
    entry = next(e for e in auth_client.get("/api/models/catalog?kind=image").json()["entries"] if e["id"] == ids[0])
    assert entry["price_text"] == want[0]
    # The listing is down at the next poll: the last known price stays.
    flat.mock(return_value=httpx.Response(503))
    assert shown() == want
    assert model_catalog.picture_usd("made/flat") == 0.09


def _charge(model, usd, *, refs=None, days=0, **over):
    from datetime import datetime, timedelta

    from app.db import SessionLocal
    from app.models import SpendEntry
    from app.services import spend

    with SessionLocal() as db:
        db.add(SpendEntry(**{"provider": "openrouter", "kind": "image", "model": model, "cost_usd": usd,
                             "note": "" if refs is None else spend.picture_note(refs),
                             "created_at": datetime.utcnow() - timedelta(days=days), **over}))
        db.commit()


def test_charges_count_by_model_and_reference_pictures(auth_client):
    from app.db import SessionLocal
    from app.models import AssetGenerationJob
    from app.services import spend

    with SessionLocal() as db:
        jobs = [AssetGenerationJob(owner_kind="none", owner_id=0, prompt="a lake",
                                   reference_asset_ids_json=ids) for ids in ([], [4, 5])]
        db.add_all(jobs)
        db.commit()
        plain, with_refs = (f"studio_job:{j.id}" for j in jobs)
    _charge("made/a", 9.0, refs=0)  # one of the last five, but far off
    for usd in (0.02, 0.03, 0.03, 0.04):
        _charge("made/a", usd, refs=0)
    _charge("made/a", 0.05, refs=2)
    # Charges from before the note: told by the Studio picture they belong to.
    _charge("made/b", 0.06, ref=plain)
    _charge("made/b", 0.08, ref=with_refs)
    # Not counted.
    _charge("made/c", 0.5)  # nothing says what was sent
    _charge("made/c", 0.5, ref="studio_job:999999")  # its picture is deleted
    _charge("made/c", 0.5, refs=0, days=120)
    _charge("made/c", 0.5, refs=0, is_estimate=True)
    _charge("made/c", 0.5, refs=0, provider="runware")
    _charge("made/c", 0.5, refs=0, kind="video")
    _charge("made/c", 0.0, refs=0)
    assert spend.picture_charges() == {("made/a", False): 0.03, ("made/a", True): 0.05,
                                       ("made/b", False): 0.06, ("made/b", True): 0.08}


@pytest.mark.parametrize("published,billed,billed_refs,measured,said", [
    # An exact published price stays; what reference pictures add is what it really was.
    ({"usd": 0.15, "up_to": False, "per_ref": 0}, 0.13, 0.16, None,
     "about $0.15 per image; about $0.16 with reference pictures"),
    ({"usd": 0.06, "up_to": False, "per_ref": 0.07}, None, 0.085, None,
     "about $0.06 per image; about $0.09 with reference pictures"),
    # "Up to" gives way to what one really cost.
    ({"usd": 0.079, "up_to": True, "per_ref": 0.008}, 0.02, None, None,
     "about $0.02 per image; about $0.03 with reference pictures"),
    ({"usd": 0.08, "up_to": True, "per_ref": 0}, None, 0.03, None,
     "up to $0.08 per image; about $0.03 with reference pictures"),
    # Billed per token: no published price.
    (None, 0.135, None, None, "about $0.14 per image"),
    (None, 0.12, None, 0.13, "about $0.12 per image"),
    (None, None, None, 0.13, "about $0.13 per image"),
    (None, None, 0.024, None, "about $0.024 with reference pictures"),
    (None, None, None, None, ""),
])
def test_which_price_is_shown(published, billed, billed_refs, measured, said):
    from app.services.prices import known_picture_price, price_text

    price = known_picture_price(published, billed, billed_refs, measured)
    assert price_text({"provider": "openrouter", "picture_price": price}, "image") == said


@respx.mock
def test_a_real_charge_shows_at_once_and_keeps_what_was_sent(auth_client, monkeypatch):
    """No new poll is needed: the next look at the list has it."""
    from app.db import SessionLocal
    from app.models import SpendEntry
    from app.providers.base import ImageRef
    from app.providers.openrouter_image import OpenRouterImageProvider
    from app.services import ambient, model_catalog, model_registry

    _real(monkeypatch)
    model_registry.put_setting(model_catalog.CATALOG_KEY, {"entries": [
        {"id": "made/tokens", "kind": "image", "provider": "openrouter", "name": "T", "pricing": {}}]})
    assert model_catalog.find("image", "made/tokens").get("price_text", "") == ""
    respx.post(f"{OR}/images").mock(return_value=httpx.Response(
        200, json={"id": "g1", "data": [{"b64_json": "aGk="}], "usage": {"cost": 0.024}}))
    provider = OpenRouterImageProvider(model="made/tokens")
    provider.generate(model="made/tokens", prompt="a lake", references=[])
    assert model_catalog.find("image", "made/tokens")["price_text"] == "about $0.024 per image"
    assert ambient._still_model_cost("made/tokens") == 0.024
    provider.generate(model="made/tokens", prompt="a lake",
                      references=[ImageRef(url="https://x.test/a.png", role="scene", name="a")])
    with SessionLocal() as db:
        assert [e.note for e in db.query(SpendEntry).order_by(SpendEntry.id)] == [
            "made without reference pictures", "made with reference pictures: 1"]
    # What is stored stays as polled.
    assert "picture_price" not in model_registry.get_setting(model_catalog.CATALOG_KEY)["entries"][0]
