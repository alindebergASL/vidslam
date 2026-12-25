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
