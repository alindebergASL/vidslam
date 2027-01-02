"""The words on the cover of a story's video: how they are drawn, and that
the picture without words always comes back."""
from __future__ import annotations

import base64
import io
import os
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, features

from app.services import story_cover as cov


def _scene(path: Path, kind: str) -> Path:
    """Night with a lit window, snow, or stripes and blobs everywhere."""
    img = Image.new("RGB", (1280, 720), {"night": (14, 18, 40), "snow": (232, 236, 242), "busy": (120, 120, 120)}[kind])
    d = ImageDraw.Draw(img)
    if kind == "night":
        d.rectangle((120, 90, 200, 170), fill=(255, 214, 120))
    if kind == "busy":
        for i in range(0, 1280, 20):
            d.line((i, 0, 1280 - i, 720), fill=((i * 7) % 256, (i * 13) % 256, (i * 29) % 256), width=9)
    img.save(path, quality=92)
    return path


@pytest.mark.parametrize(("title", "name"), [
    ("Episode 12: The Sleepy Fox", "The Sleepy Fox"), ("Night 3 - The Long Walk Home", "The Long Walk Home"),
    ("Kapitel 11 – Zwölf Boxkämpfer", "Zwölf Boxkämpfer"), ("Sleep Story #7 | Rain on the Canal", "Rain on the Canal"),
    ("Part Two: Home", "Home"), ("7. The Well", "The Well"),
    # No number in front, or nothing but one.
    ("1984", "1984"), ("Winter: A Letter", "Winter: A Letter"), ("Night Train: Home", "Night Train: Home"),
    ("Episode 12: 14", "Episode 12: 14"), ("Half-past 3", "Half-past 3"),
    ("🌙 Goodnight ❤️ Moon\n", "Goodnight Moon"), ("🌙🌙", ""), ("20° at Nº 5 ™", "20° at Nº 5 ™")])
def test_the_name_without_its_number(title, name):
    assert cov.name_only(title) == name


LONG = "In Which the Old Lighthouse Keeper Finally Sleeps"


@pytest.mark.parametrize("kind", ["night", "snow", "busy"])
@pytest.mark.parametrize("words", ["Home", LONG])
def test_it_reads_on_any_picture(tmp_path, kind, words):
    pic = _scene(tmp_path / "p.jpg", kind)
    before = pic.read_bytes()
    for place in cov.PLACES:
        c = cov.draw(pic, words, place)
        assert c.contrast >= cov.CONTRAST, (place, c.contrast)
        x0, y0, x1, y1 = c.box
        assert 40 <= x0 < x1 <= 1240 and 40 <= y0 < y1 <= 600, "inside, and off the corner where the length is"
        assert y0 < 60 if place == "top" else y1 > 560 if place == "bottom" else True
        img = Image.open(io.BytesIO(c.jpeg))
        assert (img.format, img.size) == ("JPEG", (1280, 720))
    assert pic.read_bytes() == before


def test_the_words_stay_off_the_lit_window(tmp_path):
    for words in ("Home", "The Sleepy Fox", LONG):
        x0, y0, x1, y1 = cov.draw(_scene(tmp_path / "p.jpg", "night"), words).box
        assert x0 > 200 or y0 > 170 or x1 < 120 or y1 < 90, words


def test_only_the_words_change_the_picture(tmp_path):
    from PIL import ImageChops, ImageStat

    pic = _scene(tmp_path / "p.jpg", "snow")
    c = cov.draw(pic, "Home", "top")
    lower = (0, 500, 1280, 720)
    diff = ImageChops.difference(Image.open(pic).convert("RGB").crop(lower), Image.open(io.BytesIO(c.jpeg)).crop(lower))
    assert max(hi for _, hi in diff.getextrema()) <= 3
    top = Image.open(io.BytesIO(c.jpeg)).convert("L").crop(c.box)
    assert ImageStat.Stat(top).extrema[0][0] < 60, "dark letters on snow"


def test_long_names_and_endless_words(tmp_path):
    pic = _scene(tmp_path / "p.jpg", "night")
    assert not cov.draw(pic, LONG).cut
    endless = cov.draw(pic, "Die Donaudampfschifffahrtsgesellschaftskapitänsmützenfabrik")
    assert not endless.cut and endless.box[2] <= 1240, "smaller, and whole"
    assert cov.draw(pic, " ".join(["Woodcutters"] * 10)).cut
    for words in ("W" * 120, "Hm " + "W" * 117):  # too long at any size: said, not tried for ever
        with pytest.raises(cov.CoverError, match="too long"):
            cov.draw(pic, words)
    with pytest.raises(cov.CoverError, match="120"):
        cov.draw(pic, "a" * 121)
    with pytest.raises(cov.CoverError, match="Type"):
        cov.draw(pic, "🌙 ")


def test_other_alphabets(tmp_path):
    pic = _scene(tmp_path / "p.jpg", "night")
    assert cov.draw(pic, "Тихий снег").contrast >= cov.CONTRAST
    with pytest.raises(cov.CoverError, match="月"):
        cov.draw(pic, "月 Moon")
    # The server's image must be able to: CI runs this file in it.
    assert features.check("raqm") and features.check("fribidi")
    for words in ("הבקתה שליד האגם", "الليل الهادئ"):
        assert cov.draw(pic, words).contrast >= cov.CONTRAST


def test_the_servers_image_has_the_covers_font():
    if not Path("/app/pyproject.toml").exists():
        pytest.skip("only in the backend image")
    assert cov._font_for("The Sleepy Fox…") == cov.FONTS[0]


@pytest.mark.parametrize("links", [True, False])
def test_the_bare_picture_is_kept_once(tmp_path, monkeypatch, links):
    if not links:
        monkeypatch.setattr(os, "link", lambda *a: (_ for _ in ()).throw(PermissionError()))
    thumb = tmp_path / "render_1.jpg"
    thumb.write_bytes(b"bare")
    cov.use(thumb, b"one")
    cov.use(thumb, b"two")
    assert (thumb.read_bytes(), cov.bare(thumb).read_bytes()) == (b"two", b"bare")
    cov.use(thumb, None)
    assert thumb.read_bytes() == b"bare"
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == ["render_1.jpg", "render_1.plain.jpg"]


# ---------- on a video ----------


def _video(mode: str = "story_video", status: str = "completed", **comp) -> tuple[int, Path]:
    from app import models
    from app.db import SessionLocal
    from app.services import storage

    with SessionLocal() as db:
        p = models.VideoProject(title="Episode 2: The Cabin", mode=mode, aspect_ratio="16:9", status="completed")
        db.add(p)
        db.flush()
        r = models.Render(project_id=p.id, status=status, composition_json={"kind": mode, "duration_seconds": 60, **comp})
        db.add(r)
        db.flush()
        home = storage.render_subdir(p.id)
        thumb = _scene(home / f"render_{r.id}.jpg", "night")
        (home / f"render_{r.id}.mp4").write_bytes(b"video")
        r.thumbnail_path, r.final_video_path = str(thumb), str(home / f"render_{r.id}.mp4")
        db.commit()
        return r.id, thumb


@pytest.fixture(autouse=True)
def _data_folder(request, monkeypatch):
    if "auth_client" in request.fixturenames:
        request.getfixturevalue("auth_client")
        from app.config import get_settings
        from app.services import storage

        monkeypatch.setattr(storage, "settings", get_settings())


def test_words_on_the_cover_and_off_again(auth_client):
    rid, thumb = _video(story_title="Episode 2: The Cabin by the Lake")
    url, bare = f"/api/renders/{rid}/cover", thumb.read_bytes()
    assert auth_client.get(url).json() == {"words": "", "place": "auto", "suggested": "The Cabin by the Lake"}

    look = auth_client.post(f"{url}/preview", json={"words": "The Cabin", "place": "bottom"}).json()
    drawn = base64.b64decode(look["image"].split(",", 1)[1])
    assert look["cut"] is False and drawn != bare
    assert thumb.read_bytes() == bare and len(list(thumb.parent.iterdir())) == 2, "a preview keeps nothing"

    r = auth_client.put(url, json={"words": " The  Cabin ", "place": "bottom"})
    assert r.status_code == 200, r.text
    assert r.json()["composition_json"]["cover"] == {"words": "The Cabin", "place": "bottom", "version": 1}
    assert r.json()["composition_json"]["duration_seconds"] == 60, "the rest of the record stays"
    got = auth_client.get(f"/api/renders/{rid}/thumbnail")
    assert got.content == drawn == thumb.read_bytes() and got.headers["cache-control"] == "no-cache"
    public = auth_client.get(f"/api/public-renders/{r.json()['share_token']}/thumbnail")
    assert public.content == drawn and public.headers["cache-control"] == "no-cache"
    assert auth_client.get(url).json()["words"] == "The Cabin"

    # Other words start from the bare picture, not from the last cover.
    fresh = cov.draw(cov.plain_path(thumb), "Home", "top").jpeg
    assert auth_client.put(url, json={"words": "Home", "place": "top"}).status_code == 200
    assert thumb.read_bytes() == fresh

    r = auth_client.put(url, json={"words": "", "place": "top"})
    assert r.json()["composition_json"]["cover"] == {"words": "", "place": "top", "version": 3}
    assert thumb.read_bytes() == bare
    assert thumb.with_suffix(".mp4").read_bytes() == b"video"


def test_what_cant_have_words(auth_client):
    assert auth_client.get("/api/renders/999/cover").status_code == 404
    for kw in ({"mode": "ambient_loop"}, {"status": "expired"}, {"status": "rendering"}):
        rid, thumb = _video(**kw)
        before = thumb.read_bytes()
        assert auth_client.put(f"/api/renders/{rid}/cover", json={"words": "Hi"}).status_code == 409, kw
        assert thumb.read_bytes() == before
    rid, thumb = _video()
    before = thumb.read_bytes()
    for words, why in (("月", "月"), ("🌙", "Type"), ("a " * 100, "120")):
        r = auth_client.put(f"/api/renders/{rid}/cover", json={"words": words})
        assert r.status_code == 422 and why in r.json()["detail"], r.text
    assert thumb.read_bytes() == before and not cov.plain_path(thumb).exists()
    assert auth_client.put(f"/api/renders/{rid}/cover", json={"words": "Hi", "place": "left"}).status_code == 422
    thumb.unlink()
    assert auth_client.get(f"/api/renders/{rid}/cover").status_code == 409


def test_a_clean_deployment_checks_words_shown_on_screen(auth_client, monkeypatch):
    from app.services import explicit_check

    def no(*texts):
        raise explicit_check.ExplicitContentError(f"refused {texts[0]}")

    monkeypatch.setattr(explicit_check, "check", no)
    rid, thumb = _video()
    before = thumb.read_bytes()
    r = auth_client.put(f"/api/renders/{rid}/cover", json={"words": "Some words"})
    assert (r.status_code, r.json()["detail"]) == (422, "refused Some words")
    assert thumb.read_bytes() == before
    assert auth_client.put(f"/api/renders/{rid}/cover", json={"words": ""}).status_code == 200


def test_the_copy_on_s3_follows(auth_client, monkeypatch):
    from types import SimpleNamespace

    from app.services import render_files

    done: list = []
    sent = {"ok": True}
    monkeypatch.setattr(render_files.s3, "mirror_to_s3", lambda p, content_type: done.append(("put", p.name)) or sent["ok"])
    monkeypatch.setattr(render_files.s3, "delete_from_s3", lambda p: done.append(("delete", p.name)))
    monkeypatch.setattr(render_files, "get_settings", lambda: SimpleNamespace(s3_bucket="b"))
    rid, thumb = _video()
    auth_client.put(f"/api/renders/{rid}/cover", json={"words": "Home"})
    assert done == [("put", thumb.name)]
    sent["ok"] = False  # the old cover must not be served instead
    auth_client.put(f"/api/renders/{rid}/cover", json={"words": "Away"})
    assert done[1:] == [("put", thumb.name), ("delete", thumb.name)]


def test_an_expired_version_leaves_nothing(auth_client, monkeypatch):
    from types import SimpleNamespace

    from app import models
    from app.db import SessionLocal
    from app.services import render_files

    rid, thumb = _video()
    auth_client.put(f"/api/renders/{rid}/cover", json={"words": "Home"})
    assert cov.plain_path(thumb).exists()
    with SessionLocal() as db:
        pid = db.get(models.Render, rid).project_id
        db.add(models.Render(project_id=pid, status="completed"))
        db.commit()
        monkeypatch.setattr(render_files, "get_settings", lambda: SimpleNamespace(render_retention_keep=1, s3_bucket=""))
        assert render_files.prune(db, pid) == 1
    assert list(thumb.parent.iterdir()) == []
