"""Story videos: a finished story's render under still pictures that change
with the chapters, made without a paid call, and published as any video."""
from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from .test_adult_features_off import _clean
from .test_download_as import _bytes, _picture
from .test_sound_clips import SMALL, _spend_rows, calls  # noqa: F401
from .test_sound_render import _made, _probe, _render, _renders, _set_story
from .test_sound_scripts import _db

RED, BLUE = (200, 40, 30), (30, 60, 200)
FPS = 30
sc = sv = vc = None


@pytest.fixture(autouse=True)
def _modules(_isolated_env, monkeypatch, request):
    """Imported once a test has its own data folder: storage keeps the one it
    was first imported with, for every test of the process."""
    global sc, sv, vc
    from app.config import get_settings
    from app.services import storage, story_compose, story_video, video_check

    monkeypatch.setattr(storage, "settings", get_settings())
    sc, sv, vc = story_compose, story_video, video_check
    if "auth_client" in request.fixturenames and "finished_story" not in request.node.name:
        monkeypatch.setattr(sc, "WIDTH", 480)  # quicker; one test makes a full-size one
        monkeypatch.setattr(sc, "HEIGHT", 270)


# ---------- what is on screen when ----------


def _on_screen(states: list) -> list[tuple[float, str, float]]:
    return [(round(s.at / FPS, 2), s.image, round(s.dissolve / FPS, 2)) for s in states]


def test_pictures_change_at_the_chapters():
    st = sc.plan_states(600, [(3, "a"), (100, "b"), (200, "b"), (300, "a")])
    # From black, half the dissolve before each chapter, nothing where the
    # picture stays, and out to black at the end.
    assert _on_screen(st) == [(0, "a", 1.5), (98.77, "b", 2.5), (298.77, "a", 2.5), (597, "black", 3)]


def test_it_goes_dark_when_asked_and_stays_dark():
    st = sc.plan_states(3600, [(3, "a"), (300, "b"), (900, "c")], dark_after=600)
    assert _on_screen(st) == [(0, "a", 1.5), (298.77, "b", 2.5), (600, "black", 30)]
    # Asked for later than the story lasts: the usual end.
    assert _on_screen(sc.plan_states(60, [(0, "a")], dark_after=600)) == [(0, "a", 1.5), (57, "black", 3)]


def test_night_closes_in_step_by_step():
    st = sc.plan_states(3600, [(0, "a"), (200, "b"), (450, "c"), (900, "d")], dark_after=600, night=True)
    # Black at ten minutes, from five on; the chapter at 7:30 comes with the
    # step that ends there, the one after the dark is never seen.
    assert _on_screen(st) == [
        (0, "a", 1.5), (198.77, "b", 2.5), *[(300 + 30 * i, f"b@{i + 1}", 30) for i in range(4)],
        *[(420 + 30 * i, f"c@{i + 5}", 30) for i in range(5)], (570, sc.BLACK, 30)]
    # Two minutes: half of that. No time given: no night.
    assert _on_screen(sc.plan_states(600, [(0, "a")], dark_after=120, night=True))[1] == (60, "a@1", 6)
    assert len(sc.plan_states(600, [(0, "a")], night=True)) == 2


@pytest.mark.parametrize("total", [1.0, 19.9, 20.0, 45.3, 599.98, 601.7])
def test_a_story_over_before_it_is_dark_closes_in_by_its_end(total):
    chapters = [(0, "a"), (total * 0.4, "b"), (total * 0.97, "c")]
    st = sc.plan_states(total, chapters, dark_after=600, night=True)
    end = -int(-total * FPS // 1)
    assert st[-1].image == sc.BLACK and (total > 600 or st[-1].at + st[-1].dissolve >= end - 1)
    for a, b in zip(st, st[1:], strict=False):
        assert a.at + a.dissolve <= b.at and a.dissolve >= 10 and a.image != b.image
    assert any("@" in s.image for s in st) == (total >= 20)


def test_the_edges_go_dark_first_and_the_light_last(tmp_path):
    img = Image.new("L", (1920, 1080), 60)
    img.paste(220, (1300, 500, 1400, 640))  # a lamp, right of the middle
    pic = tmp_path / "p.png"
    pic.write_bytes(sc.fit_picture(_bytes(img.convert("RGB"), "PNG")))

    def at(step: int, box: tuple) -> float:
        from PIL import ImageStat

        shot = Image.open(sc.night_picture(pic, step, tmp_path / "n.png"))
        assert shot.size == (1920, 1080)
        return ImageStat.Stat(shot.convert("L").crop(box)).mean[0]

    corner, middle, lamp = (0, 0, 100, 100), (910, 490, 1010, 590), (1310, 510, 1390, 630)
    assert abs(at(0, middle) - 60) < 1 and abs(at(0, lamp) - 220) < 1, "nothing is lost by rounding"
    assert at(5, corner) < 2 and at(5, middle) > 45 and at(5, lamp) > 200
    assert at(9, middle) < 10
    for box in (corner, middle, lamp):
        light = [at(n, box) for n in range(0, 10, 3)]
        assert all(b < a + 0.1 for a, b in zip(light, light[1:], strict=False)), light


def _light(video: Path, seconds: float) -> list[list[int]]:
    """Every picture of the video as 16x9 areas, in 1/256 of a level."""
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-t", str(seconds), "-i", str(video), "-vf", "scale=16:9:flags=area,format=gray16le",
         "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    vals = memoryview(raw).cast("H")
    return [list(vals[i:i + 144]) for i in range(0, len(vals), 144)]


def test_the_night_closes_in_without_visible_steps(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "WIDTH", 480)
    monkeypatch.setattr(sc, "HEIGHT", 270)
    monkeypatch.setattr(sc, "NIGHT_STEPS", 2)
    monkeypatch.setitem(sc.renderer.GRAIN_CRF, 270, sc.renderer.GRAIN_CRF[1080])  # as a full-size one
    pic = tmp_path / "a.png"
    pic.write_bytes(sc.fit_picture(_bytes(Image.new("RGB", (640, 360), (40, 32, 24)), "PNG")))
    sound = tmp_path / "s.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=300:r=48000", "-t", "82",
                    "-c:a", "aac", str(sound)], check=True)
    total = sc.audio_seconds(sound)
    (tmp_path / "w").mkdir()
    final, _ = sc.compose(audio=sound, total=total, pictures={"a": pic}, scratch=tmp_path / "w",
                          states=sc.plan_states(total, [(0, "a")], dark_after=80, night=True))
    seen = _light(final, 82)
    biggest = max(abs(a - b) for one, two in zip(seen[39 * FPS:], seen[39 * FPS + 1:], strict=False)
                  for a, b in zip(one, two, strict=True)) / 256
    assert biggest < 0.9, "an area steps by a whole brightness level at once"
    assert max(seen[-1]) < 256 < min(seen[38 * FPS])
    # Nor does its grain change where the night begins and at its next step.
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(final), "-vf",
                          f"select='between(n,{40 * FPS - 1},{40 * FPS})+between(n,{60 * FPS - 1},{60 * FPS})',"
                          "format=gray", "-fps_mode", "passthrough", "-f", "rawvideo", "-"],
                         capture_output=True, check=True).stdout
    one = 480 * 270
    assert len(raw) == 4 * one
    for k in (0, 2):
        a, b = raw[k * one:(k + 1) * one], raw[(k + 1) * one:(k + 2) * one]
        assert sum(abs(x - y) for x, y in zip(a, b, strict=True)) / one < 1.0


@pytest.mark.parametrize("total,starts", [(1.0, [0]), (4.0, [0, 1, 2, 3]), (30.3, [0, 0.2, 0.5, 15, 15.1, 29.9])])
def test_very_short_chapters_still_add_up(total, starts):
    st = sc.plan_states(total, [(s, f"p{i}") for i, s in enumerate(starts)])
    end = 31 if total == 1.0 else 0
    assert st[0].at == 0 and st[-1].image == sc.BLACK
    for a, b in zip(st, st[1:], strict=False):
        assert a.at + a.dissolve <= b.at and a.dissolve >= 10 and a.image != b.image
    assert st[-1].dissolve >= 10, "a piece of a few pictures can't be joined to the others"
    assert st[-1].at + st[-1].dissolve <= max(end, round(total * FPS) + 1)


def test_a_picture_with_no_time_to_appear_is_left_out():
    # Just before the screen goes dark, and just before the last fade.
    st = sc.plan_states(1800, [(0, "a"), (601, "b"), (900, "c")], dark_after=600)
    assert [s.image for s in st] == ["a", sc.BLACK]
    st = sc.plan_states(300, [(0, "a"), (298, "b")])
    assert [s.image for s in st] == ["a", sc.BLACK]
    st = sc.plan_states(300, [(0, "a"), (290, "b")])
    assert [(s.image, s.dissolve) for s in st] == [("a", 45), ("b", 75), (sc.BLACK, 90)]


@pytest.mark.parametrize("n", [1, 2, 3])
def test_a_very_short_piece_still_joins(tmp_path, monkeypatch, n):
    monkeypatch.setattr(sc, "WIDTH", 480)
    monkeypatch.setattr(sc, "HEIGHT", 270)
    pics = {k: tmp_path / f"{k}.png" for k in "ab"}
    for k, colour in (("a", RED), ("b", BLUE)):
        pics[k].write_bytes(sc.fit_picture(_bytes(Image.new("RGB", (640, 360), colour), "PNG")))
    sound = tmp_path / "s.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=300:r=48000", "-t", "12",
                    "-c:a", "aac", str(sound)], check=True)
    total = sc.audio_seconds(sound)
    end = -int(-total * FPS // 1)
    # Two holds and the last stretch of black of n pictures each.
    states = [sc.State(0, "a", 45), sc.State(45 + n, "b", 75), sc.State(end - 30 - n, sc.BLACK, 30)]
    (tmp_path / "w").mkdir()
    final, said = sc.compose(audio=sound, total=total, states=states, pictures=pics, scratch=tmp_path / "w")
    assert final.is_file() and "every one as made" in said[1]


def test_an_upright_picture_is_shown_whole_and_a_wide_one_fills():
    def at(img: Image.Image, x: int, y: int) -> tuple:
        return img.convert("RGB").getpixel((x, y))

    wide = Image.open(io.BytesIO(sc.fit_picture(_bytes(Image.new("RGB", (1600, 900), RED), "PNG"))))
    assert wide.size == (1920, 1080)
    assert all(abs(a - b) < 40 for a, b in zip(at(wide, 5, 5), RED, strict=True))
    tall = Image.new("RGB", (900, 1600), RED)
    tall.paste(BLUE, (0, 0, 900, 60))  # the very top is kept
    out = Image.open(io.BytesIO(sc.fit_picture(_bytes(tall, "PNG"))))
    assert at(out, 960, 10)[2] > 150, "the top of an upright picture isn't cut off"
    assert at(out, 960, 540)[0] > 150 and at(out, 100, 540)[0] < 130, "its sides are a dim copy"
    with pytest.raises(sc.PictureProblem):
        sc.fit_picture(b"not a picture")
    with pytest.raises(sc.PictureProblem):
        sc.fit_picture(_bytes(Image.new("RGB", (100, 100)), "PNG"))


def test_a_held_picture_never_moves_or_flickers(tmp_path):
    """Its pieces repeat with no visible step, also where a dissolve ends."""
    noise = Image.effect_noise((1280, 720), 12).convert("RGB")
    pictures = {}
    for name, img in (("a", noise), ("b", Image.new("RGB", (1280, 720), (12, 16, 30)))):
        pictures[name] = tmp_path / f"{name}.png"
        pictures[name].write_bytes(sc.fit_picture(_bytes(img, "PNG")))
    sound = tmp_path / "s.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=300:r=48000", "-t", "31.37", "-c:a", "aac",
                    str(sound)], check=True)
    total = sc.audio_seconds(sound)
    st = sc.plan_states(total, [(0, "a"), (12, "b")])
    (tmp_path / "w").mkdir()
    final, _ = sc.compose(audio=sound, total=total, states=st, pictures=pictures, scratch=tmp_path / "w")
    n, _keys = vc.key_pictures(final)
    assert 0 <= n / FPS - total < 1 / FPS + 0.001
    steps = vc._steps(["-i", str(final)], n, "x")
    # (In grey levels of 255: a step anywhere else would show as a tick.)
    still = [s for i, s in enumerate(steps) if not any(x.at <= i <= x.at + x.dissolve + 1 for x in st)]
    assert len(still) > 700 and max(still) < 0.05
    # Its sound is the story's own, not made again.
    def packets(p: Path) -> str:
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", "0:a", "-c", "copy", "-f", "md5", "-"],
                              capture_output=True, text=True, check=True).stdout

    assert packets(final) == packets(sound)


def test_tiny_steps_are_read_as_tiny(monkeypatch):
    """FFmpeg writes them as 8.7e-05, once read as 8.7."""
    said = "frame:0\nlavfi.signalstats.YDIF=0\nframe:1\nlavfi.signalstats.YDIF=8.68056e-05\n"
    monkeypatch.setattr(vc, "_run", lambda cmd, **kw: (0, said))
    assert vc._steps([], 2, "x") == [0, 8.68056e-05]


# ---------- the chapters YouTube reads ----------


def _ch(*starts: float) -> list[dict]:
    return [{"index": i, "title": f"Part {i}", "start": s} for i, s in enumerate(starts)]


def test_youtube_chapters():
    assert sv.youtube_chapters(_ch(3, 75.9, 600), 700) == ["0:00 Part 0", "1:15 Part 1", "10:00 Part 2"]
    assert sv.youtube_chapters(_ch(3, 75, 3700), 5000)[1:] == ["0:01:15 Part 1", "1:01:40 Part 2"]
    # One under ten seconds goes with the one before; a short last one too.
    assert sv.youtube_chapters(_ch(3, 5, 60, 90, 295), 300) == ["0:00 Part 0", "1:00 Part 2", "1:30 Part 3"]
    assert sv.youtube_chapters(_ch(0, 60), 300) == [], "fewer than three: YouTube ignores them"
    assert sv.youtube_chapters([], 300) == []


# ---------- making one ----------


def _pictures(client) -> tuple[int, int]:
    return (_picture(client, _bytes(Image.new("RGB", (1280, 720), RED), "PNG"), "png"),
            _picture(client, _bytes(Image.new("RGB", (720, 1280), BLUE), "PNG"), "png"))


def _state(c, sid) -> dict:  # noqa: ANN001
    r = c.get(f"/api/sound/stories/{sid}/video")
    assert r.status_code == 200, r.text
    return r.json()


def _make(c, sid, picks, status=202, **body):  # noqa: ANN001
    body.setdefault("sound_render_id", _state(c, sid)["sound_render_id"] or 0)
    r = c.post(f"/api/sound/stories/{sid}/video",
               json={"pictures": [{"chapter": ch, "kind": "studio", "id": i} for ch, i in picks], **body})
    assert r.status_code == status, r.text
    return r.json()


def _pixel(video: Path, at: float) -> tuple:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1", "-vf",
                          "scale=16:9:flags=area,format=rgb24", "-f", "rawvideo", "-"],
                         capture_output=True, check=True).stdout
    mid = (4 * 16 + 8) * 3
    return tuple(raw[mid:mid + 3])


def _near(got: tuple, want: tuple) -> bool:
    return all(abs(a - b) < 25 for a, b in zip(got, want, strict=True))


def _video_rows():
    from app import models

    db = _db()
    try:
        return [(r.id, r.status, r.final_video_path) for r in db.query(models.Render).order_by(models.Render.id)]
    finally:
        db.close()


def test_a_finished_story_becomes_a_video(auth_client, calls):  # noqa: F811
    from app import models

    sid = _made(auth_client, title="The Cabin")["id"]
    assert _state(auth_client, sid)["blocked"] == sv.RENDER_FIRST
    red, blue = _pictures(auth_client)
    _make(auth_client, sid, [(0, red)], 409)
    far = lambda: [s["made"] for s in auth_client.get("/api/sound/stories").json()]  # noqa: E731
    assert far() == [""]
    _render(auth_client, sid)
    assert far() == ["audio"]
    before = len(_spend_rows())
    st = _state(auth_client, sid)
    assert (st["blocked"], st["video"], st["dark_after_minutes"]) == ("", None, None)
    first, second = [c["index"] for c in st["chapters"]]
    pid = _make(auth_client, sid, [(first, red), (second, blue)])["project_id"]
    assert len(_spend_rows()) == before, "nothing is paid for"
    assert far() == ["video"]

    st = _state(auth_client, sid)
    assert (st["project_id"], st["busy"], st["error"], st["video"]["outdated"]) == (pid, False, "", False)
    assert [c["picture"]["id"] for c in st["chapters"]] == [red, blue]
    assert auth_client.get(st["chapters"][0]["picture"]["url"]).status_code == 200
    rid = st["video"]["render_id"]
    ((_, status, path),) = _video_rows()
    assert status == "completed"
    video = Path(path)
    info = _probe(video)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"], v["codec_name"]) == (1920, 1080, "h264")
    assert abs(float(info["format"]["duration"]) - st["duration"]) < 0.1
    assert len(info["chapters"]) == 2
    turn = st["chapters"][1]["start"]
    assert _near(_pixel(video, turn / 2), RED) and _near(_pixel(video, turn + 4), BLUE)
    assert max(_pixel(video, 0)) < 30 and max(_pixel(video, st["duration"] - 0.1)) < 30
    assert auth_client.get(f"/api/renders/{rid}/thumbnail").headers["content-type"] == "image/jpeg"
    # Only what the video needs is kept.
    assert sorted(p.name for p in video.parent.iterdir()) == [f"render_{rid}.jpg", f"render_{rid}.mp4"]

    # An ordinary video everywhere else, of its own kind.
    p = auth_client.get(f"/api/projects/{pid}").json()
    assert (p["mode"], p["title"], p["story_id"], p["status"]) == ("story_video", "The Cabin", sid, "completed")
    (item,) = auth_client.get("/api/publishing/not-posted").json()["items"]
    assert (item["project_kind"], item["project_url"]) == ("story", f"/projects/{pid}/render")
    db = _db()
    try:
        urls = {e.url for e in db.query(models.Event).filter(models.Event.project_id == pid)}
    finally:
        db.close()
    assert urls == {f"/projects/{pid}/render"}

    # A second one is another version of the same project.
    assert _make(auth_client, sid, [(second, blue)])["project_id"] == pid
    assert [r[1] for r in _video_rows()] == ["completed", "completed"]
    assert _near(_pixel(Path(_video_rows()[1][2]), turn / 2), BLUE), "chapters before the first picture show it too"


def test_the_night_is_asked_for_kept_and_recorded(auth_client, calls, monkeypatch):  # noqa: F811
    from app import models

    asked = []
    plan = sc.plan_states
    monkeypatch.setattr(sc, "plan_states", lambda *a, **k: asked.append(k) or plan(*a, **k))
    monkeypatch.setattr(sc, "SHORTEST", 10)  # this story is a few seconds long
    sid = _made(auth_client)["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    st = _state(auth_client, sid)
    assert st["night"] is False
    body = {"sound_render_id": st["sound_render_id"], "dark_after_minutes": 1, "night": True,
            "pictures": [{"chapter": st["chapters"][0]["index"], "kind": "studio", "id": red}]}
    assert auth_client.post(f"/api/sound/stories/{sid}/video", json=body).status_code == 202
    assert asked == [{"dark_after": 60.0, "night": True}]
    st = _state(auth_client, sid)
    assert (st["error"], st["night"], st["dark_after_minutes"]) == ("", True, 1)
    db = _db()
    try:
        r = db.query(models.Render).one()
        assert r.composition_json["night"] is True
        # From the middle on, in ten steps, black at the end.
        assert r.render_log.startswith("story video: 11 changes"), r.render_log
    finally:
        db.close()


def test_the_video_outlives_its_story_and_the_pictures(auth_client, calls):  # noqa: F811
    sid = _made(auth_client)["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    pid = _make(auth_client, sid, [(ch, red)])["project_id"]
    auth_client.delete(f"/api/studio/jobs/{red}")
    assert _state(auth_client, sid)["chapters"][0]["picture"] is None
    assert _make(auth_client, sid, [(ch, red)], 409)["detail"] == sv.PICTURE_GONE
    assert auth_client.delete(f"/api/sound/stories/{sid}").status_code == 204
    p = auth_client.get(f"/api/projects/{pid}").json()
    assert (p["story_id"], p["status"]) == (None, "completed")
    ((rid, _, path),) = _video_rows()
    assert Path(path).is_file()
    assert auth_client.get(f"/api/projects/{pid}/publish-meta?render_id={rid}").json()["title"] == p["title"]
    assert auth_client.delete(f"/api/projects/{pid}").status_code == 204
    assert not Path(path).exists()


def test_a_picture_in_studios_bin_is_kept_for_the_story(auth_client, calls):  # noqa: F811
    from datetime import datetime, timedelta

    from app.api.studio import purge_bin

    sid = _made(auth_client)["id"]
    _render(auth_client, sid)
    red, blue = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    put = lambda ids: auth_client.post("/api/studio/jobs/bulk-bin", json={"ids": ids, "binned": True})  # noqa: E731
    put([red])
    _make(auth_client, sid, [(ch, red)])  # chosen: out of the bin
    assert auth_client.get(f"/api/studio/jobs/{red}").json()["binned_at"] is None
    assert put([red, blue]).json()["changed"] == [red, blue]
    db = _db()
    try:
        assert purge_bin(db, datetime.utcnow() + timedelta(days=31)) == 1
    finally:
        db.close()
    assert _state(auth_client, sid)["chapters"][0]["picture"]["id"] == red  # for its next video


def test_a_changed_story_must_be_rendered_again(auth_client, calls):  # noqa: F811
    sid = _made(auth_client)["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    _make(auth_client, sid, [(ch, red)])
    r = auth_client.patch(f"/api/sound/stories/{sid}", json={"script_text": SMALL.replace("pine", "cedar")})
    assert r.status_code == 200, r.text
    st = _state(auth_client, sid)
    assert st["blocked"] == sv.OUT_OF_DATE and st["video"]["outdated"]
    assert _make(auth_client, sid, [(ch, red)], 409)["detail"] == sv.OUT_OF_DATE
    assert len(_video_rows()) == 1


def test_what_is_refused_leaves_nothing_behind(auth_client, calls, monkeypatch):  # noqa: F811
    from app.config import get_settings

    sid = _made(auth_client)["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    tiny = _picture(auth_client, _bytes(Image.new("RGB", (64, 64)), "PNG"), "png")
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    _make(auth_client, sid, [], 422)
    _make(auth_client, sid, [(99, red)], 409)
    _make(auth_client, sid, [(ch, red), (ch, red)], 409)
    _make(auth_client, sid, [(ch, 12345)], 409)
    assert "too small" in _make(auth_client, sid, [(ch, tiny)], 422)["detail"]
    with monkeypatch.context() as m:
        m.setattr(sv.disk, "free_bytes", lambda p: 1000)
        assert "Not enough disk space" in _make(auth_client, sid, [(ch, red)], 409)["detail"]
    _set_story(sid, status="generating")
    assert _make(auth_client, sid, [(ch, red)], 409)["detail"] == sv.BUSY
    assert _video_rows() == []
    assert list((get_settings().data_path / "renders").glob("*/tmp_*")) == []


def test_a_clean_deployment_makes_it_only_of_what_was_checked_there(auth_client, calls, monkeypatch):  # noqa: F811
    from app import models

    sid = _made(auth_client)["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    db = _db()
    try:
        story = db.get(models.SoundStory, sid)
        story.progress_json = {k: v for k, v in (story.progress_json or {}).items() if k != "clean_checked"}
        db.commit()
    finally:
        db.close()
    _clean(monkeypatch)
    assert "Generate on this server first" in _make(auth_client, sid, [(ch, red)], 409)["detail"]
    assert _video_rows() == []


@pytest.fixture
def held(monkeypatch):
    """The jobs asked for, not run."""
    from app.workers import queue

    jobs: list = []
    monkeypatch.setattr(queue, "enqueue", lambda f, *a, **k: jobs.append((f, a, k)) or "inline:held")
    return jobs


def _run(job) -> None:  # noqa: ANN001
    f, a, k = job
    f(*a, **k)


def test_cancelled_while_it_waits(auth_client, calls, held, monkeypatch):  # noqa: F811
    sid = _story_ready(auth_client, held, monkeypatch)
    red, _ = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    held.clear()
    pid = _make(auth_client, sid, [(ch, red)])["project_id"]
    assert _state(auth_client, sid)["busy"]
    assert _make(auth_client, sid, [(ch, red)], 409)["detail"] == sv.ALREADY
    assert auth_client.post(f"/api/projects/{pid}/cancel").status_code == 200
    _run(held[0])
    assert _video_rows() == [] and not _state(auth_client, sid)["busy"]
    # Asked again: its own job runs, and the cancelled one's pictures go.
    monkeypatch.setattr(sv, "LEFT_BEHIND_SECONDS", -1.0)
    _make(auth_client, sid, [(ch, red)])
    _run(held[1])
    ((rid, status, path),) = _video_rows()
    assert status == "completed"
    assert sorted(p.name for p in Path(path).parent.iterdir()) == [f"render_{rid}.jpg", f"render_{rid}.mp4"]


def _story_ready(c, held, monkeypatch) -> int:  # noqa: ANN001
    """A rendered story, its own jobs run as they are asked for."""
    from app.workers import queue

    with monkeypatch.context() as m:
        m.setattr(queue, "enqueue", lambda f, *a, **k: f(*a, **k) or "inline:done")
        sid = _made(c)["id"]
        _render(c, sid)
    if _renders(c, sid)["render"] is None:
        for job in list(held):
            _run(job)
    return sid


def test_cancelled_while_it_is_made(auth_client, calls, monkeypatch):  # noqa: F811
    from app import models
    from app.services import renderer

    sid = _made(auth_client)["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    real, seen = renderer._run, []

    def run(cmd, *a, **k):  # noqa: ANN001, ANN002, ANN003
        if "-map_chapters" in cmd and not seen:
            db = _db()
            try:
                pid = db.query(models.VideoProject).filter_by(story_id=sid).one().id
            finally:
                db.close()
            seen.append(auth_client.post(f"/api/projects/{pid}/cancel").status_code)
        return real(cmd, *a, **k)

    monkeypatch.setattr(renderer, "_run", run)
    pid = _make(auth_client, sid, [(ch, red)])["project_id"]
    ((_, status, path),) = _video_rows()
    assert (seen, status, path) == ([200], "cancelled", "")
    st = _state(auth_client, sid)
    assert (st["busy"], st["video"], st["error"]) == (False, None, "")
    assert auth_client.get(f"/api/projects/{pid}").json()["status"] == "cancelled"


def test_a_story_rendered_again_while_it_waits(auth_client, calls, held, monkeypatch):  # noqa: F811
    from app import models

    sid = _story_ready(auth_client, held, monkeypatch)
    red, _ = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    held.clear()
    pid = _make(auth_client, sid, [(ch, red)])["project_id"]
    db = _db()
    try:
        p = db.get(models.VideoProject, pid)
        p.story_config_json = {**p.story_config_json, "sound_render_id": 999, "after_render_id": 0}
        db.commit()
    finally:
        db.close()
    _run(held[0])
    st = _state(auth_client, sid)
    assert "made again while this waited" in st["error"] and not st["busy"]
    assert auth_client.get(f"/api/projects/{pid}").json()["status"] == "failed"
    # A second try that is cancelled doesn't bring the first one's reason back.
    _make(auth_client, sid, [(ch, red)])
    auth_client.post(f"/api/projects/{pid}/cancel")
    assert _state(auth_client, sid)["error"] == ""


def test_a_lost_job_says_so_and_its_files_go(auth_client, calls, held, monkeypatch):  # noqa: F811
    from app import models
    from app.services import storage, sweepers

    sid = _story_ready(auth_client, held, monkeypatch)
    red, _ = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    held.clear()
    pid = _make(auth_client, sid, [(ch, red)])["project_id"]
    home = storage.render_subdir(pid)
    killed = home / "tmp_77"  # a working folder of a render that is over
    killed.mkdir()
    monkeypatch.setattr(sv, "LEFT_BEHIND_SECONDS", -1.0)
    assert "story_videos" in sweepers.run_once()
    assert not killed.exists() and [p.name for p in home.iterdir()][0].startswith("tmp_pictures_"), "still waiting"
    db = _db()
    try:
        db.get(models.VideoProject, pid).status = "failed"  # what the sweeper does
        db.commit()
    finally:
        db.close()
    assert _state(auth_client, sid)["error"] == sv.STOPPED
    sweepers.run_once()
    assert list(home.iterdir()) == []


@pytest.mark.parametrize("when", ["-filter_complex", "signalstats"])
def test_the_story_deleted_while_its_video_is_made(auth_client, calls, monkeypatch, when):  # noqa: F811
    """Before and after the sound is copied in: the video is finished."""
    from app.services import renderer

    sid = _made(auth_client, title="The Cabin")["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    real, seen = renderer._run, []

    def run(cmd, *a, **k):  # noqa: ANN001, ANN002, ANN003
        if not seen and any(when in str(x) for x in cmd):
            seen.append(auth_client.delete(f"/api/sound/stories/{sid}").status_code)
        return real(cmd, *a, **k)

    monkeypatch.setattr(renderer, "_run", run)
    pid = _make(auth_client, sid, [(ch, red)])["project_id"]
    ((rid, status, path),) = _video_rows()
    assert seen and seen[0] < 300 and status == "completed" and Path(path).is_file()
    meta = auth_client.get(f"/api/projects/{pid}/publish-meta?render_id={rid}").json()
    assert meta["title"] == "The Cabin"


# ---------- when the chapters change ----------


def _titles(*names: str) -> list[dict]:
    return [{"index": i, "title": t} for i, t in enumerate(names)]


def test_pictures_stay_with_their_chapters():
    def same(before, now):  # noqa: ANN001, ANN202
        return sv.same_chapters(_titles(*before), _titles(*now))

    assert same(["The cabin", "Morning"], ["Prologue", "The cabin", "Morning"]) == {1: 0, 2: 1}
    assert same(["Chapter 1: The cabin", "Chapter 2: Morning"],
                ["Chapter 1: Prologue", "Chapter 2: The cabin", "Chapter 3: Morning"]) == {1: 0, 2: 1}
    assert same(["A", "B", "C"], ["C", "A"]) == {0: 2, 1: 0}
    assert same(["Rain", "Rain"], ["Rain", "Rain"]) == {0: 0, 1: 1}
    assert same(["A", "Bee"], ["A", "Bea"]) == {0: 0, 1: 1}, "renamed: by its place"
    assert same([], ["A"]) == {}


def test_a_new_first_chapter_doesnt_take_the_pictures(auth_client, calls):  # noqa: F811
    s = _made(auth_client)
    sid = s["id"]
    _render(auth_client, sid)
    red, blue = _pictures(auth_client)
    old = _state(auth_client, sid)
    first, second = [c["index"] for c in old["chapters"]]
    _make(auth_client, sid, [(first, red), (second, blue)])
    names = [c["title"] for c in old["chapters"]]
    at = s["script_text"].index("# ")
    text = s["script_text"][:at] + "# Prologue\nIt began long before that, on a quiet road.\n\n" + s["script_text"][at:]
    r = auth_client.patch(f"/api/sound/stories/{sid}", json={"script_text": text})
    assert r.status_code == 200, r.text
    assert auth_client.post(f"/api/sound/stories/{sid}/generate").status_code < 300
    _render(auth_client, sid)
    now = _state(auth_client, sid)
    assert [(c["title"], (c["picture"] or {}).get("id")) for c in now["chapters"]] == [
        ("Prologue", None), (names[0], red), (names[1], blue)]
    # A page still showing the old chapters is told, not obeyed.
    assert _make(auth_client, sid, [(first, red)], 409,
                 sound_render_id=old["sound_render_id"])["detail"] == sv.RENDERED_AGAIN


def test_results_know_each_versions_length_and_the_storys_cost(auth_client, calls):  # noqa: F811
    from app import models
    from app.services import publishing

    sid = _made(auth_client)["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    st = _state(auth_client, sid)
    pid = _make(auth_client, sid, [(st["chapters"][0]["index"], red)])["project_id"]
    db = _db()
    try:
        rid = _video_rows()[0][0]
        db.add(models.PublishJob(render_id=rid, platform="youtube", status="published", title="x", external_id="abc"))
        db.get(models.VideoProject, pid).target_duration_seconds = 4000  # a later, longer version was asked for
        spent = sum(e.cost_usd for e in db.query(models.SpendEntry).filter_by(ref=f"sound_story:{sid}"))
        db.add(models.SpendEntry(provider="x", kind="tts", ref=f"sound_story:{sid}", cost_usd=1.25))
        db.commit()
        (row,) = publishing.result_rows(db)
        assert abs(row["duration_seconds"] - st["duration"]) < 0.1
        assert row["cost_usd"] == pytest.approx(spent + 1.25, abs=1e-3)
        db.delete(db.get(models.SoundStory, sid))
        db.commit()
        assert publishing.result_rows(db)[0]["cost_usd"] == pytest.approx(spent + 1.25, abs=1e-3)
    finally:
        db.close()


def test_the_storyboard_tools_refuse_it(auth_client, calls):  # noqa: F811
    sid = _made(auth_client)["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    ch = _state(auth_client, sid)["chapters"][0]["index"]
    pid = _make(auth_client, sid, [(ch, red)])["project_id"]
    rid = _video_rows()[0][0]
    for method, path, body in (("post", "generate-plan", {}), ("post", "generate-video", {}), ("post", "recompose", {}), ("post", "retry", None),
                               ("post", "music/generate", {"prompt": "calm"}), ("patch", "", {"title": "x"}),
                               ("patch", "", {"mode": "reel_montage"}), ("patch", "cast", [])):
        r = getattr(auth_client, method)(f"/api/projects/{pid}" + (f"/{path}" if path else ""), json=body)
        assert r.status_code == 409 and "Sound Studio" in r.json()["detail"], (path, r.status_code, r.text)
    assert auth_client.get(f"/api/projects/{pid}/hook-lab?base={rid}").status_code in (404, 409)
    assert _video_rows()[0][1] == "completed"


# ---------- publishing ----------


def test_the_publish_form_is_filled_in_and_asks_about_kids(auth_client, calls, monkeypatch):  # noqa: F811
    from app.api import youtube as api

    three = SMALL + "\n# Chapter 3: Home\nWe drove home slowly that evening, and nobody said a word about it.\n"
    sid = _made(auth_client, text=three, title="The Cabin")["id"]
    _render(auth_client, sid)
    red, _ = _pictures(auth_client)
    st = _state(auth_client, sid)
    pid = _make(auth_client, sid, [(st["chapters"][0]["index"], red)])["project_id"]
    rid = _video_rows()[0][0]
    meta = auth_client.get(f"/api/projects/{pid}/publish-meta?render_id={rid}").json()
    assert (meta["title"], meta["made_for_kids"], meta["contains_synthetic_media"]) == ("The Cabin", None, True)
    assert meta["description"].startswith("The Cabin: a cozy story to listen to")
    assert "made with AI" in meta["description"] and "ads" not in meta["description"]
    assert meta["notes"] == []
    assert "Chapters" not in meta["description"], "these are too short for YouTube"
    monkeypatch.setattr(sv, "MIN_CHAPTER_SECONDS", 1)
    text = auth_client.get(f"/api/projects/{pid}/publish-meta?render_id={rid}").json()["description"]
    assert "\nChapters\n0:00 Chapter 1: The cabin\n0:" in text and " Chapter 3: Home\n" in text

    monkeypatch.setattr(api.yt, "status", lambda: {"connected": True})
    monkeypatch.setattr(api, "enqueue", lambda *a, **k: "inline:held")
    url = f"/api/renders/{rid}/publish/youtube"
    r = auth_client.post(url, json={"title": "The Cabin"})
    assert r.status_code == 422 and "made for kids" in r.json()["detail"]
    r = auth_client.post(url, json={"title": "The Cabin", "made_for_kids": False})
    assert r.status_code == 202, r.text


def test_who_the_story_is_for():
    from types import SimpleNamespace

    from app.services import sound_studio

    def who(text: str, style: str = "cozy", premise: str = "") -> dict:
        s = SimpleNamespace(settings_json={"style": style}, script_text=text, title="A night", premise=premise)
        return sv.audience(s, sound_studio.parse_story(s))

    assert who(SMALL) == {"adult": False, "child": False}
    assert who(SMALL, style="romance")["adult"]
    assert who(SMALL.replace("[whispers]", "[sultry, whispers]"))["adult"]
    assert who(SMALL, premise="A bedtime story for a five year old girl")["child"]


def test_migration_0015_adds_the_link_and_goes_back(tmp_path, monkeypatch):
    from alembic import command
    from sqlalchemy import inspect, text

    from app import config
    from app import db as dbmod

    url = f"sqlite:///{tmp_path / 'm.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config.get_settings.cache_clear()
    dbmod.reset_engine(url)
    cfg = dbmod._alembic_config()
    command.upgrade(cfg, "head")
    from app import models

    with dbmod.SessionLocal() as db:
        db.add_all([models.VideoProject(id=1, title="Old"), models.VideoProject(id=2, title="Other")])
        db.commit()
    command.downgrade(cfg, "0014")
    assert "story_id" not in {c["name"] for c in inspect(dbmod.engine).get_columns("video_projects")}
    command.upgrade(cfg, "head")
    with dbmod.engine.begin() as conn:
        assert conn.execute(text("SELECT id, title, story_id FROM video_projects ORDER BY id")).all() == [
            (1, "Old", None), (2, "Other", None)]
    insp = inspect(dbmod.engine)
    assert [u["column_names"] for u in insp.get_unique_constraints("video_projects")] == [["story_id"]]
    (fk,) = [f for f in insp.get_foreign_keys("video_projects") if f["constrained_columns"] == ["story_id"]]
    assert (fk["referred_table"], fk["options"].get("ondelete")) == ("sound_stories", "SET NULL")
