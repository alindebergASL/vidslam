"""A clip OpenRouter won't take because running clips hold the account's
credit waits as a row, not in a worker: it survives a restart, is never bought
twice, takes its turn, and isn't sent (or paid for) once nobody wants it."""
from __future__ import annotations

import json
import re
from datetime import timedelta

import httpx
import pytest

from .test_ambient import SHORT
from .test_cancel_render import _planned
from .test_openrouter_errors_d3 import SEEN
from .test_video_webhooks import OR, _hook, _status, live_video  # noqa: F401

STEP = 16  # a little over IN_FLIGHT_POLL_SECONDS


class FakeOpenRouter:
    """Credit for `slots` running clips; the rest get the in-flight 402."""

    def __init__(self, router, slots):
        self.slots, self.posts, self.jobs = slots, [], {}
        self.after_accept = None  # called once a clip is accepted
        self.answer = None  # given instead of any other answer
        router.post(f"{OR}/videos").mock(side_effect=self._post)
        router.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(side_effect=self._get)

    def _post(self, request):
        body = json.loads(request.content)
        self.posts.append(body)
        if self.answer is not None:
            return self.answer
        if sum(st == "in_progress" for st in self.jobs.values()) >= self.slots:
            return SEEN[0][0]
        jid = f"v{len(self.jobs) + 1}"
        self.jobs[jid] = "in_progress"
        if self.after_accept:
            self.after_accept(jid)
        return httpx.Response(202, json={"id": jid, "polling_url": f"{OR}/videos/{jid}", "status": "pending"})

    def _get(self, request):
        jid = str(request.url).rsplit("/", 1)[-1]
        st = self.jobs[jid]
        return httpx.Response(200, json={"status": st, "usage": {"cost": 0.25} if st == "completed" else None,
                                         "unsigned_urls": [f"{OR}/videos/v1/content?index=0"]})

    def finish(self, jid):
        self.jobs[jid] = "completed"

    def accepted(self):
        return len(self.jobs)


@pytest.fixture
def clock(monkeypatch):
    """Time as the jobs see it; tick() moves it on and runs the sweeper."""
    from app.services import video_jobs

    real, at = video_jobs._now, {"shift": timedelta(0)}
    monkeypatch.setattr(video_jobs, "_now", lambda: real() + at["shift"])

    def tick(seconds=STEP, times=1):
        for _ in range(times):
            at["shift"] += timedelta(seconds=seconds)
            video_jobs.sweep()

    return tick


def _rows(**by):
    from app import models
    from app.db import SessionLocal

    with SessionLocal() as db:
        rows = db.query(models.VideoJob).filter_by(**by).order_by(models.VideoJob.id).all()
        db.expunge_all()
        return rows


def _render(auth_client, live_video, slots=1):  # noqa: F811
    fake = FakeOpenRouter(live_video, slots)
    pid = _planned(auth_client)
    r = auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    assert r.status_code == 202, r.text
    return fake, pid


def _notes(auth_client, pid):
    return [s["error"] for s in _status(auth_client, pid)["shots"] if (s["error"] or "").startswith("Waiting for")]


# ---------- the wait ----------


def test_a_waiting_clip_holds_no_worker_and_is_sent_as_it_was(auth_client, live_video, clock, monkeypatch):  # noqa: F811
    from app.services import video_jobs

    monkeypatch.setattr(video_jobs.time, "sleep", lambda s: pytest.fail("slept in the worker"))
    fake, pid = _render(auth_client, live_video)
    rows = _rows(project_id=pid)
    waiting = rows[1:]
    assert len(fake.posts) == 2  # the third clip on joins the line without being sent
    assert len(rows) >= 2 and rows[0].provider_job_id == "v1"
    assert all(video_jobs.is_waiting(r) for r in waiting) and len(_notes(auth_client, pid)) == len(waiting)
    first_try = fake.posts[1]
    clock(times=3)
    assert len(fake.posts) == 2  # nothing sent while the credit is held
    fake.finish("v1")
    clock()
    assert fake.posts[2] == first_try  # the same request, callback address and all
    again = _rows(project_id=pid)[1]
    assert again.provider_job_id == "v2" and again.status == "submitted"
    assert not {"request", "credit_wait"} & set(again.context_json)
    # Its whole time runs from when it was sent.
    assert again.deadline_at > again.created_at + timedelta(
        minutes=video_jobs.get_settings().video_job_timeout_minutes, seconds=STEP * 3)
    assert len(_notes(auth_client, pid)) == len(waiting) - 1


def test_the_whole_video_is_made_with_credit_for_one_clip_at_a_time(auth_client, live_video, clock):  # noqa: F811
    fake, pid = _render(auth_client, live_video)
    n = len(_rows(project_id=pid))
    for i in range(1, n + 1):
        assert fake.accepted() == i
        fake.finish(f"v{i}")
        row = next(r for r in _rows(project_id=pid) if r.provider_job_id == f"v{i}")
        assert _hook(auth_client, row.callback_token, f"v{i}").status_code == 204
        clock()
    assert _status(auth_client, pid)["latest_render"]["status"] == "completed"
    assert fake.accepted() == n and len(fake.posts) == n + 1  # each paid once


def test_with_nothing_finishing_it_is_tried_every_five_minutes_then_fails(auth_client, live_video, clock):  # noqa: F811
    """A refusal costs nothing, so the clip keeps its place; after 45 minutes
    its next try is the last."""
    fake, pid = _render(auth_client, live_video)
    clock(times=300 // STEP)
    assert len(fake.posts) == 2
    clock(times=4)
    assert len(fake.posts) == 3 and _status(auth_client, pid)["latest_render"]["status"] == "generating_shots"
    row = _rows(project_id=pid)[1]
    assert row.status == "submitted" and _notes(auth_client, pid)
    clock(seconds=300, times=10)
    assert _rows(id=row.id)[0].status == "failed"
    st = _status(auth_client, pid)
    assert st["latest_render"]["status"] == "failed" and fake.accepted() == 1
    assert any("held by jobs still running" in (s["error"] or "") for s in st["shots"])


def test_a_clip_that_had_already_finished_frees_nothing(auth_client, live_video, clock):  # noqa: F811
    """Our row hasn't heard yet that v1 is done; the 402 came all the same,
    so v1 can't be what frees the credit."""
    fake = FakeOpenRouter(live_video, 1)
    fake.jobs["v0"] = "in_progress"  # another app on the account holds it
    ids = _studio(1)
    from app import models
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.add(models.VideoJob(purpose="studio", ref_id=0, provider="openrouter", provider_job_id="v9",
                               status="submitted", deadline_at=_rows(id=ids[0])[0].deadline_at,
                               next_check_at=_rows(id=ids[0])[0].next_check_at + timedelta(days=1)))
        db.commit()
    fake.jobs["v9"] = "completed"
    n = len(fake.posts)
    clock(times=3)  # (it is tried again only after a minute, as nothing of ours runs)
    assert len(fake.posts) == n and _sent(ids) == [False]


def test_the_line_sees_a_finish_among_more_than_ten_running_clips(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 13)
    ids = _studio(14)
    assert _sent(ids) == [True] * 13 + [False]
    fake.finish("v12")
    clock(times=3)
    assert _sent(ids)[-1] is True


# ---------- cancel while waiting ----------


def test_cancel_while_waiting_sends_nothing(auth_client, live_video, clock):  # noqa: F811
    fake, pid = _render(auth_client, live_video)
    n = len(fake.posts)
    said = auth_client.post(f"/api/projects/{pid}/cancel").json()
    assert said["status"] == "cancelled" and said["clips_in_flight"] == 1  # only the one really sent
    fake.finish("v1")
    clock(times=30)
    assert len(fake.posts) == n and fake.accepted() == 1
    dropped = _rows(project_id=pid)[1:]
    assert all(r.status == "failed" and "nothing was sent" in r.error for r in dropped)
    assert all(not {"request", "credit_wait"} & set(r.context_json) for r in dropped)
    assert _status(auth_client, pid)["project_status"] == "cancelled" and _notes(auth_client, pid) == []


def test_a_retry_takes_over_a_clip_that_is_still_waiting(auth_client, live_video, clock):  # noqa: F811
    fake, pid = _render(auth_client, live_video)
    rows, n = _rows(project_id=pid), len(fake.posts)
    auth_client.post(f"/api/projects/{pid}/cancel")
    assert auth_client.post(f"/api/projects/{pid}/retry").status_code == 202
    assert len(_rows(project_id=pid)) == len(rows) and len(fake.posts) == n  # adopted, not asked for again
    fake.finish("v1")
    clock()
    assert fake.accepted() == 2 and _rows(project_id=pid)[1].status == "submitted"


def test_a_shot_made_again_replaces_its_waiting_clip(auth_client, live_video, clock):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    fake, pid = _render(auth_client, live_video)
    old = _rows(project_id=pid)[1]
    with SessionLocal() as db:
        db.add(models.VideoJob(purpose="shot", ref_id=old.ref_id, project_id=pid, provider="openrouter",
                               provider_job_id="v99", status="submitted", render_id=old.render_id,
                               deadline_at=old.deadline_at))
        db.commit()
    fake.jobs["v99"] = "in_progress"
    clock()
    assert _rows(id=old.id)[0].status == "failed"
    shot = next(s for s in _status(auth_client, pid)["shots"] if s["id"] == old.ref_id)
    assert shot["status"] == "submitted"  # the newer clip's


# ---------- a restart ----------


def test_a_restart_while_waiting_loses_nothing_and_pays_once(auth_client, live_video, clock):  # noqa: F811
    """Only the database is left: every session and connection is dropped."""
    from app import db as _db

    fake, pid = _render(auth_client, live_video)
    n = len(fake.posts)
    _db.engine.dispose()
    fake.finish("v1")
    clock()
    _db.engine.dispose()
    clock(times=5)
    assert fake.accepted() == 2 and len(fake.posts) == n + 1


class Killed(BaseException):
    pass


@pytest.mark.parametrize("webhook", [True, False])
def test_a_worker_killed_while_sending_never_sends_again(auth_client, live_video, clock, monkeypatch, webhook):  # noqa: F811
    """OpenRouter took the clip; the worker died before it could say so."""
    from app import config

    if not webhook:
        monkeypatch.setenv("VIDEO_WEBHOOKS", "off")
        config.get_settings.cache_clear()
    fake, pid = _render(auth_client, live_video)
    n = len(fake.posts)

    def die(jid):
        fake.after_accept = None
        raise Killed()

    fake.after_accept = die
    fake.finish("v1")
    with pytest.raises(Killed):
        clock()
    row = _rows(project_id=pid)[1]
    assert row.status == "sending" and fake.accepted() == 2 and len(fake.posts) == n + 1
    clock(times=8)
    same = [b for b in fake.posts if b["callback_url" if webhook else "prompt"] ==
            fake.posts[1]["callback_url" if webhook else "prompt"]]
    assert len(same) == 2  # its refused try and its one real send, never another
    if webhook:
        # The clip isn't lost: OpenRouter's callback still completes it.
        assert _hook(auth_client, row.callback_token, "v2").status_code == 204
        row = _rows(id=row.id)[0]
        assert row.status == "completed" and row.provider_job_id == "v2" and row.cost_usd == 0.25
    else:
        clock(seconds=600)
        row = _rows(id=row.id)[0]
        assert row.status == "failed" and "wasn't sent again" in row.error


def test_two_workers_on_one_waiting_clip_send_it_once(auth_client, live_video, clock):  # noqa: F811
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    fake, pid = _render(auth_client, live_video)
    n, jid = len(fake.posts), _rows(project_id=pid)[1].id
    fake.finish("v1")
    with SessionLocal() as a, SessionLocal() as b:
        one, two = a.get(models.VideoJob, jid), b.get(models.VideoJob, jid)
        assert video_jobs._send_waiting(a, one) == "sent"
        assert video_jobs._send_waiting(b, two) == "duplicate"
    assert len(fake.posts) == n + 1


# ---------- several waiting ----------


def _studio(n):
    """n Studio clips whose turn is decided only by the line."""
    from app import models
    from app.db import SessionLocal
    from app.providers.openrouter_video import OpenRouterVideoProvider
    from app.services import video_jobs

    video, out = OpenRouterVideoProvider(api_key="sk-or", model="acme/vid-1"), []
    with SessionLocal() as db:
        for i in range(n):
            job = models.AssetGenerationJob(owner_kind="ingredient", owner_id=1, output_kind="video_clip",
                                            prompt=f"clip {i}", status="polling")
            db.add(job)
            db.commit()

            def start(cb, i=i):
                return video.submit(model="acme/vid-1", prompt=f"clip {i}", references=[],
                                    settings={"callback_url": cb} if cb else None)

            out.append(video_jobs.submit(db, purpose="studio", ref_id=job.id, project_id=None, start=start,
                                         model="acme/vid-1").id)
    return out


def _sent(ids):
    return [bool(_rows(id=i)[0].provider_job_id) for i in ids]


def test_two_waiting_clips_take_turns_one_per_finished_clip(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 2)
    ids = _studio(4)
    assert _sent(ids) == [True, True, False, False]
    fake.finish("v2")
    clock(times=4)
    assert _sent(ids) == [True, True, True, False]  # one freed: only the first in line went
    assert len(fake.posts) == 5  # the second tried once and was refused, free
    fake.finish("v1")
    clock(times=2)
    assert _sent(ids) == [True] * 4 and len(fake.posts) == 6
    assert all(_rows(id=i)[0].status in ("submitted", "completed") for i in ids)


def test_two_clips_finishing_together_free_both_waiting(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 2)
    ids = _studio(4)
    fake.finish("v1")
    fake.finish("v2")
    clock(times=2)
    assert _sent(ids) == [True] * 4 and len(fake.posts) == 5


def test_the_line_moves_on_when_its_first_clip_is_cancelled(auth_client, live_video, clock):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    fake = FakeOpenRouter(live_video, 1)
    ids = _studio(3)
    with SessionLocal() as db:
        db.query(models.AssetGenerationJob).filter_by(id=_rows(id=ids[1])[0].ref_id).update({"status": "cancelled"})
        db.commit()
    fake.finish("v1")
    clock(times=2)
    assert _sent(ids) == [True, False, True] and len(fake.posts) == 3


# ---------- lip-sync, Ambient, hook lab ----------


def _talking(auth_client, monkeypatch, live_video, slots):  # noqa: F811
    """A talking-head render on OpenRouter's lip-sync, with another clip
    already holding the account's credit."""
    from app import providers
    from app.providers.openrouter_avatar import OpenRouterAvatarProvider

    from .test_review_fixes import _talking_project

    fake = FakeOpenRouter(live_video, slots)
    _studio(1)
    monkeypatch.setattr(providers, "get_avatar", lambda: OpenRouterAvatarProvider(api_key="sk-or"))
    pid = _talking_project(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    return fake, pid


def test_a_talking_head_waits_and_is_sent_with_its_own_request(auth_client, monkeypatch, live_video, clock):  # noqa: F811
    fake, pid = _talking(auth_client, monkeypatch, live_video, 1)
    row = _rows(project_id=pid, purpose="avatar")[0]
    assert row.provider_job_id == "" and _notes(auth_client, pid)
    fake.finish("v1")
    clock()
    assert fake.posts[-1] == fake.posts[1] and "duration" not in fake.posts[-1]
    row = _rows(id=row.id)[0]
    assert row.provider_job_id == "v2" and row.context_json["duration"] and not _notes(auth_client, pid)


@pytest.mark.parametrize("cancelled", [True, False])
def test_a_talking_head_that_waited_never_falls_back_to_the_video_model(auth_client, monkeypatch, live_video,  # noqa: F811
                                                                        clock, cancelled):
    fake, pid = _talking(auth_client, monkeypatch, live_video, 1)
    if cancelled:
        auth_client.post(f"/api/projects/{pid}/cancel")
    clock(times=2)
    if not cancelled:
        clock(seconds=300, times=11)
    assert _rows(project_id=pid, purpose="shot") == [] and fake.accepted() == 1
    if cancelled:
        assert len(fake.posts) == 2
    shot = next(s for s in _status(auth_client, pid)["shots"] if s["shot_type"] == "talking_head")
    assert shot["status"] == "failed"


def test_a_replaced_ambient_clip_is_dropped_without_failing_the_new_loop(auth_client, live_video, clock):  # noqa: F811
    from app import models
    from app.db import SessionLocal
    from app.services import ambient

    fake = FakeOpenRouter(live_video, 1)
    _studio(1)
    sid = auth_client.post("/api/ambient", json={"config": SHORT, "generate": True}).json()["id"]
    old = _rows(project_id=sid)[0]
    assert not old.provider_job_id
    with SessionLocal() as db:  # a newer Generate holds the scene: another chain
        p = db.get(models.VideoProject, sid)
        chain = p.ambient_config_json[ambient._CHAIN_KEY]
        ambient._set_state(p, ambient._CHAIN_KEY, {**chain, "segment_ids": [987654]})
        db.commit()
    clock()
    assert _rows(id=old.id)[0].status == "failed" and len(fake.posts) == 2
    assert auth_client.get(f"/api/ambient/{sid}").json()["status"] == "generating"


def test_an_ambient_loop_whose_clip_waited_is_made(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    _studio(1)
    sid = auth_client.post("/api/ambient", json={"config": SHORT, "generate": True}).json()["id"]
    fake.finish("v1")
    clock()
    row = _rows(project_id=sid)[0]
    assert row.provider_job_id == "v2"
    fake.finish("v2")
    _hook(auth_client, row.callback_token, "v2")
    assert auth_client.get(f"/api/ambient/{sid}").json()["loop_status"] == "completed"


def test_stopping_one_waiting_opening_leaves_the_other(auth_client, live_video, clock, monkeypatch):  # noqa: F811
    from app.services import pipeline

    from .test_hook_lab import _base, _create, _make

    real = pipeline.get_video
    from app.providers.mock_video import get_singleton

    monkeypatch.setattr(pipeline, "get_video", lambda *a: get_singleton())
    pid, base_id = _base(auth_client)
    monkeypatch.setattr(pipeline, "get_video", real)
    from app import providers

    monkeypatch.setattr(providers, "get_video", real)
    fake = FakeOpenRouter(live_video, 1)
    _studio(1)
    made = _create(auth_client, pid, base_id, [
        {"hook_text": "Fact: stop scrolling.", "style": "stat", "shot1_source": "new", "shot1_prompt": "a red car"},
        {"hook_text": "Why stop now?", "style": "question", "shot1_source": "new", "shot1_prompt": "a blue car"}])
    a, b = [v["id"] for v in made["variants"]]
    assert _make(auth_client, pid, [a, b]).status_code == 202
    rows = _rows(project_id=pid, purpose="hook_shot")
    assert [r.provider_job_id for r in rows] == ["", ""]
    assert auth_client.post(f"/api/hook-variants/{a}/cancel").status_code == 200
    fake.finish("v1")
    clock(times=2)
    assert _sent([r.id for r in rows]) == [False, True] and fake.accepted() == 2


# ---------- the line never buys what nobody wants ----------


def test_a_failed_render_takes_its_waiting_clips_with_it(auth_client, live_video, clock):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    fake, pid = _render(auth_client, live_video)
    with SessionLocal() as db:
        db.query(models.Render).filter_by(project_id=pid).update({"status": "failed"})
        db.commit()
    fake.finish("v1")
    clock(times=4)
    assert fake.accepted() == 1 and all(r.status == "failed" for r in _rows(project_id=pid)[1:])


def _rerolled(auth_client, live_video, monkeypatch, recompose=True):  # noqa: F811
    """A finished video with one shot's re-roll waiting for credit."""
    from app.providers.mock_video import get_singleton
    from app.services import pipeline

    real = pipeline.get_video
    monkeypatch.setattr(pipeline, "get_video", lambda *a: get_singleton())
    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    monkeypatch.setattr(pipeline, "get_video", real)
    fake = FakeOpenRouter(live_video, 1)
    _studio(1)
    shot = _status(auth_client, pid)["shots"][0]
    assert auth_client.post(f"/api/projects/{pid}/shots/{shot['id']}/regenerate"
                            f"?recompose={str(recompose).lower()}").status_code == 202
    row = _rows(project_id=pid, ref_id=shot["id"])[-1]
    assert not row.provider_job_id
    assert _status(auth_client, pid)["project_status"] == ("regenerating" if recompose else "completed")
    return fake, pid, shot, row


def _clip_of(shot_id):
    from app import models
    from app.db import SessionLocal

    with SessionLocal() as db:
        s = db.get(models.VideoShot, shot_id)
        return s.status, s.clip_path


def test_cancelling_a_waiting_reroll_gives_the_old_clip_and_the_project_back(auth_client, live_video, clock,  # noqa: F811
                                                                              monkeypatch):
    fake, pid, shot, row = _rerolled(auth_client, live_video, monkeypatch)
    said = auth_client.post(f"/api/projects/{pid}/cancel").json()
    assert said["action"] == "released" and said["clips_in_flight"] == 0
    st = _status(auth_client, pid)
    assert st["project_status"] == "completed" and st["shots"][0]["status"] == "completed"
    assert _clip_of(shot["id"])[1]  # the clip it was to replace
    fake.finish("v1")
    clock(times=30)
    assert fake.accepted() == 1 and _rows(id=row.id)[0].status == "failed"


def test_a_waiting_reroll_is_dropped_once_its_project_moves_on(auth_client, live_video, clock, monkeypatch):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    fake, pid, shot, row = _rerolled(auth_client, live_video, monkeypatch)
    with SessionLocal() as db:
        db.query(models.VideoProject).filter_by(id=pid).update({"status": "cancelled"})
        db.commit()
    fake.finish("v1")
    clock(times=2)
    assert fake.accepted() == 1 and _clip_of(shot["id"])[0] == "completed"


def test_a_shot_edited_while_it_waits_is_bought_once_as_it_is_now(auth_client, live_video, clock):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    fake, pid = _render(auth_client, live_video)
    rows = _rows(project_id=pid)
    with SessionLocal() as db:
        db.get(models.VideoShot, rows[1].ref_id).prompt = "a green door"
        db.commit()
    n = 1
    for _ in range(len(rows) + 2):
        for jid in [j for j, st in fake.jobs.items() if st == "in_progress"]:
            fake.finish(jid)
            r = next(r for r in _rows(project_id=pid) if r.provider_job_id == jid)
            _hook(auth_client, r.callback_token, jid)
        clock()
        n = fake.accepted()
    assert n == len(rows)  # as many clips bought as there are shots
    assert sum("a green door" in b["prompt"] for b in fake.posts) >= 1
    assert _status(auth_client, pid)["latest_render"]["status"] == "completed"


def test_a_retry_asks_again_for_an_edited_shot_instead_of_taking_the_old_request(auth_client, live_video, clock):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    fake, pid = _render(auth_client, live_video)
    old = _rows(project_id=pid)[1]
    auth_client.post(f"/api/projects/{pid}/cancel")
    with SessionLocal() as db:
        db.get(models.VideoShot, old.ref_id).prompt = "a green door"
        db.commit()
    assert auth_client.post(f"/api/projects/{pid}/retry").status_code == 202
    assert _rows(id=old.id)[0].status == "failed"
    new = _rows(project_id=pid, ref_id=old.ref_id)[-1]
    assert new.id != old.id and "a green door" in new.context_json["request"]["prompt"]


# ---------- its place in line ----------


def test_a_new_clip_joins_the_line_instead_of_taking_the_freed_credit(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    ids = _studio(2)
    fake.finish("v1")
    late = _studio(1)  # asked for right then, before the line is looked at
    assert len(fake.posts) == 2 and _sent(ids + late) == [True, False, False]
    clock(times=2)
    assert _sent(ids + late) == [True, True, False]


def test_a_clip_refused_again_keeps_its_place(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    ids = _studio(3)
    fake.finish("v1")
    fake.jobs["v90"] = "in_progress"  # another app on the account was quicker
    clock(times=2)
    assert _sent(ids) == [True, False, False]
    fake.finish("v90")
    clock(times=300 // STEP + 2)
    assert _sent(ids) == [True, True, False]


# ---------- no answer, and no credit ----------


@pytest.mark.parametrize("first_send", [True, False])
def test_a_clip_whose_answer_was_lost_is_kept_when_openrouter_made_it(auth_client, live_video, clock, first_send):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)

    def lose(jid):
        fake.after_accept = None
        raise httpx.ReadTimeout("slow")

    if first_send:
        fake.after_accept = lose
        jid_row = _studio(1)[0]
        jid = "v1"
    else:
        jid_row = _studio(2)[1]
        fake.finish("v1")
        fake.after_accept = lose
        clock()
        jid = "v2"
    n = len(fake.posts)
    row = _rows(id=jid_row)[0]
    assert row.status == "sending"
    clock(times=5)
    assert len(fake.posts) == n
    assert _hook(auth_client, row.callback_token, jid).status_code == 204
    row = _rows(id=jid_row)[0]
    assert row.status == "completed" and row.cost_usd == 0.25 and row.provider_job_id == jid


def test_a_clip_that_never_reached_openrouter_just_fails(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    ids = _studio(2)
    fake.finish("v1")
    live_video.post(f"{OR}/videos").mock(side_effect=httpx.ConnectError("down"))
    clock()
    assert _rows(id=ids[1])[0].status == "failed"


def test_a_talking_head_whose_answer_was_lost_is_not_bought_again_as_a_video(auth_client, monkeypatch, live_video,  # noqa: F811
                                                                              clock):
    fake, pid = _talking(auth_client, monkeypatch, live_video, 1)
    row = _rows(project_id=pid, purpose="avatar")[0]
    fake.finish("v1")

    def lose(jid):
        raise httpx.ReadTimeout("slow")

    fake.after_accept = lose
    clock()
    assert _rows(id=row.id)[0].status == "sending"
    clock(seconds=3600)
    assert _rows(id=row.id)[0].status == "failed"
    assert _rows(project_id=pid, purpose="shot") == [] and fake.accepted() == 2


def test_out_of_credit_fails_the_whole_line_at_once(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    ids = _studio(4)
    n = len(fake.posts)
    fake.finish("v1")
    fake.answer = SEEN[2][0]
    clock()
    rows = [_rows(id=i)[0] for i in ids[1:]]
    assert all(r.status == "failed" and "credit has run out" in r.error for r in rows)
    assert len(fake.posts) == n + 1


def test_a_clip_too_dear_for_the_credit_fails_alone(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    ids = _studio(3)
    fake.finish("v1")
    real = fake._post
    live_video.post(f"{OR}/videos").mock(
        side_effect=lambda request: SEEN[1][0] if b"clip 1" in request.content else real(request))
    clock(times=2)
    assert [_rows(id=i)[0].status for i in ids[1:]] == ["failed", "submitted"] and _sent(ids)[2]


# ---------- a lip-sync is never bought in a circle ----------


def test_a_voice_changed_while_its_lipsync_is_made_buys_nothing_more(auth_client, monkeypatch, live_video, clock):  # noqa: F811
    """The render keeps the voiceover it was made with: its clip matches it,
    whatever the character's voice is by the time the clip lands."""
    from app import models
    from app.db import SessionLocal

    fake, pid = _talking(auth_client, monkeypatch, live_video, 9)
    row = _rows(project_id=pid, purpose="avatar")[0]
    assert row.provider_job_id == "v2"
    with SessionLocal() as db:
        aid = db.get(models.VideoProject, pid).primary_avatar_id
    r = auth_client.patch(f"/api/avatars/{aid}", json={"elevenlabs_voice_id": "another-voice"})
    assert r.status_code == 200, r.text
    fake.finish("v2")
    _hook(auth_client, row.callback_token, "v2")
    assert fake.accepted() == 2 and len(_rows(project_id=pid, purpose="avatar")) == 1
    assert _status(auth_client, pid)["latest_render"]["status"] == "completed"


def test_a_lipsync_shot_edited_while_it_is_made_is_remade_once(auth_client, monkeypatch, live_video, clock):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    fake, pid = _talking(auth_client, monkeypatch, live_video, 9)
    row = _rows(project_id=pid, purpose="avatar")[0]
    with SessionLocal() as db:
        db.get(models.VideoShot, row.ref_id).camera_direction = "slow push in"
        db.commit()
    for jid in ("v2", "v3"):
        r = next(r for r in _rows(project_id=pid, purpose="avatar") if r.provider_job_id == jid)
        fake.finish(jid)
        _hook(auth_client, r.callback_token, jid)
    assert fake.accepted() == 3 and _status(auth_client, pid)["latest_render"]["status"] == "completed"


# ---------- host re-check ----------


def test_a_silent_projects_waiting_lipsync_isnt_asked_for_again_and_again(auth_client, monkeypatch, live_video,  # noqa: F811
                                                                           clock):
    from app import models
    from app.db import SessionLocal

    fake, pid = _talking(auth_client, monkeypatch, live_video, 1)
    row = _rows(project_id=pid, purpose="avatar")[0]
    with SessionLocal() as db:  # as a re-roll with no voiceover to follow stores it
        j = db.get(models.VideoJob, row.id)
        p = db.get(models.VideoProject, pid)
        j.render_id, p.voiceover_mode = None, "silent"
        j.context_json = {**j.context_json, "after": "none", "asked_at": ""}
        db.commit()
    monkeypatch.setattr("app.services.fingerprints.voice_fingerprint", lambda db, project: "")
    clock(times=6)
    assert len(_rows(project_id=pid)) == 1 and _rows(id=row.id)[0].status == "submitted"


def test_a_clip_asked_for_again_keeps_the_time_it_has_waited(auth_client, live_video, clock):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    _, pid = _render(auth_client, live_video)
    old = _rows(project_id=pid)[1]
    clock(times=5)
    with SessionLocal() as db:
        db.get(models.VideoShot, old.ref_id).prompt = "a green door"
        db.commit()
    clock()
    new = _rows(project_id=pid, ref_id=old.ref_id)[-1]
    assert new.id != old.id
    assert new.context_json["credit_wait"]["since"] == old.context_json["credit_wait"]["since"]


def test_room_for_several_is_used_at_once(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    ids = _studio(12)
    fake.slots = 8
    fake.finish("v1")
    clock(times=2)
    assert sum(_sent(ids)) == 9 and fake.accepted() == 9  # v1 and eight more
    n = len(fake.posts)
    clock(times=4)
    assert len(fake.posts) == n  # then quiet: one refusal ended the round


def test_with_nothing_of_ours_running_it_tries_every_minute(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    fake.jobs["v90"] = "in_progress"  # another app on the account
    ids = _studio(1)
    n = len(fake.posts)
    clock(times=60 // STEP + 2)
    assert len(fake.posts) == n + 1
    fake.jobs["v90"] = "completed"
    clock(times=60 // STEP + 2)
    assert _sent(ids) == [True]


def test_a_clips_first_real_send_is_never_its_last(auth_client, live_video, clock):  # noqa: F811
    FakeOpenRouter(live_video, 1)
    ids = _studio(3)
    assert _rows(id=ids[2])[0].context_json["credit_wait"]["tried"] is False
    clock(seconds=46 * 60)
    # The second was refused once before, so this was its last try; the
    # third had never been sent.
    assert _rows(id=ids[1])[0].status == "failed"
    third = _rows(id=ids[2])[0]
    assert third.status == "submitted" and third.context_json["credit_wait"]["tried"] is True


def test_regenerate_clip_only_can_be_cancelled_while_it_waits(auth_client, live_video, clock, monkeypatch):  # noqa: F811
    fake, pid, shot, _ = _rerolled(auth_client, live_video, monkeypatch, recompose=False)
    said = auth_client.post(f"/api/projects/{pid}/cancel").json()
    assert said["action"] == "released"
    fake.finish("v1")
    clock(times=5)
    assert fake.accepted() == 1 and _clip_of(shot["id"])[0] == "completed"
    assert _status(auth_client, pid)["project_status"] == "completed"


def test_a_cancel_while_a_bulk_reroll_is_sending_stops_it(auth_client, live_video, clock, monkeypatch):  # noqa: F811
    from app.db import SessionLocal
    from app.services import pipeline

    fake, pid, *_ = _rerolled(auth_client, live_video, monkeypatch)
    auth_client.post(f"/api/projects/{pid}/cancel")
    shots = [s["id"] for s in _status(auth_client, pid)["shots"] if s["shot_type"] != "end_card"]
    real, asked = pipeline._submit_regen, []

    def submit(db, project, shot, *, after):
        asked.append(shot.id)
        real(db, project, shot, after=after)
        assert auth_client.post(f"/api/projects/{pid}/cancel").json()["action"] == "released"

    monkeypatch.setattr(pipeline, "_submit_regen", submit)
    with SessionLocal() as db:
        pipeline.regenerate_shots_bulk(db, pid, shots)
    assert asked == shots[:1] and _status(auth_client, pid)["project_status"] == "completed"
    fake.finish("v1")
    clock(times=5)
    assert fake.accepted() == 1


def test_cancelling_a_second_reroll_still_gives_the_first_clip_back(auth_client, live_video, clock, monkeypatch):  # noqa: F811
    from app.db import SessionLocal
    from app.services import pipeline

    fake, pid, shot, _ = _rerolled(auth_client, live_video, monkeypatch)
    before = shot["clip_path"] if "clip_path" in shot else None
    with SessionLocal() as db:
        pipeline.regenerate_shot(db, pid, shot["id"])
    auth_client.post(f"/api/projects/{pid}/cancel")
    status, path = _clip_of(shot["id"])
    assert status == "completed" and path and (before is None or path == before)


def test_cancel_frees_the_project_beside_a_cancelled_renders_clip(auth_client, live_video, clock, monkeypatch):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    fake, pid, shot, row = _rerolled(auth_client, live_video, monkeypatch)
    with SessionLocal() as db:
        r = models.Render(project_id=pid, status="cancelled")
        db.add(r)
        db.flush()
        db.add(models.VideoJob(purpose="shot", ref_id=0, project_id=pid, provider="openrouter", status="submitted",
                               provider_job_id="v1", render_id=r.id, deadline_at=row.deadline_at))
        db.commit()
    auth_client.post(f"/api/projects/{pid}/cancel")
    assert _status(auth_client, pid)["project_status"] == "completed"


@pytest.mark.parametrize("answer", [httpx.Response(504, text="gateway"), httpx.Response(524, text="origin"),
                                    httpx.Response(200, text="<html>"), httpx.Response(202, json={"status": "ok"})])
def test_an_answer_that_leaves_it_open_is_never_followed_by_a_second_buy(auth_client, monkeypatch, live_video,  # noqa: F811
                                                                         clock, answer):
    fake, pid = _talking(auth_client, monkeypatch, live_video, 1)
    row = _rows(project_id=pid, purpose="avatar")[0]
    fake.finish("v1")
    fake.answer = answer
    clock()
    assert _rows(id=row.id)[0].status == "sending"
    n = len(fake.posts)
    clock(times=5)
    assert len(fake.posts) == n and _rows(project_id=pid, purpose="shot") == []
    assert _hook(auth_client, row.callback_token, "v2").status_code == 204
    assert _rows(id=row.id)[0].status == "completed"


def test_a_plain_server_error_still_just_fails(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    ids = _studio(2)
    fake.finish("v1")
    fake.answer = httpx.Response(503, text="down")
    clock()
    assert _rows(id=ids[1])[0].status == "failed"


# ---------- a first send is saved before it goes out ----------


def _calls_back_during_the_send(auth_client, fake, then, **hook):
    """OpenRouter's webhook arrives before its answer; `then` follows it."""
    seen: list = []

    def early(jid):
        fake.after_accept = None
        row = _rows()[-1]
        seen.append((row.status, row.provider_job_id))
        fake.finish(jid)
        seen.append(_hook(auth_client, row.callback_token, jid, **hook).status_code)
        if then is not None:
            raise then

    fake.after_accept = early
    return seen


@pytest.mark.parametrize("then", [None, httpx.ReadTimeout("slow")])
def test_a_webhook_during_the_first_send_finds_its_clip(auth_client, live_video, clock, then):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    fake = FakeOpenRouter(live_video, 1)
    seen = _calls_back_during_the_send(auth_client, fake, then)
    ids = _studio(1)
    assert seen == [("sending", ""), 204]
    row = _rows(id=ids[0])[0]
    assert row.status == "completed" and row.provider == "openrouter" and row.provider_job_id == "v1"
    clock(times=5)
    assert _rows(id=ids[0])[0].status == "completed" and len(fake.posts) == 1
    with SessionLocal() as db:
        spent = [(e.provider, e.cost_usd) for e in db.query(models.SpendEntry)
                 if (e.ref or "") == f"video_job:{ids[0]}"]
    assert spent == [("openrouter", 0.25)]  # recorded once, under its provider


def test_a_first_send_openrouter_called_back_about_outweighs_its_error_answer(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    _calls_back_during_the_send(auth_client, fake, None)
    real = fake._post

    def post(request):
        real(request)
        return httpx.Response(500, text="oops")

    live_video.post(f"{OR}/videos").mock(side_effect=post)
    assert _rows(id=_studio(1)[0])[0].status == "completed"


def test_a_worker_killed_during_a_first_send_loses_nothing(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)

    def die(jid):
        fake.after_accept = None
        raise Killed()

    fake.after_accept = die
    with pytest.raises(Killed):
        _studio(1)
    row = _rows()[-1]
    assert row.status == "sending" and fake.accepted() == 1
    clock(times=5)
    assert len(fake.posts) == 1  # never sent again
    assert _hook(auth_client, row.callback_token, "v1").status_code == 204
    row = _rows(id=row.id)[0]
    assert row.status == "completed" and row.provider == "openrouter" and row.cost_usd == 0.25


def test_a_storyboard_shots_first_send_is_saved_too(auth_client, live_video, clock):  # noqa: F811
    fake = FakeOpenRouter(live_video, 9)
    seen = _calls_back_during_the_send(auth_client, fake, None)
    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    assert seen == [("sending", ""), 204]
    assert [s["status"] for s in _status(auth_client, pid)["shots"]].count("completed") >= 1


@pytest.mark.parametrize("waited", [False, True])
def test_a_studio_clip_called_back_about_early_is_priced_at_its_own_length(auth_client, live_video, clock,  # noqa: F811
                                                                             waited):
    """OpenRouter gave no price, so the clip is estimated from its length,
    which must be known before the answer to the send."""
    from app import models
    from app.config import get_settings
    from app.db import SessionLocal
    from app.services import pipeline

    fake = FakeOpenRouter(live_video, 1)
    if waited:
        _studio(1)
    else:
        _calls_back_during_the_send(auth_client, fake, None, cost=None)
    with SessionLocal() as db:
        job = models.AssetGenerationJob(owner_kind="ingredient", owner_id=1, output_kind="video_clip",
                                        prompt="a lake", status="pending", duration_seconds=8,
                                        provider_model="acme/vid-1")
        db.add(job)
        db.commit()
        pipeline.run_studio_job(db, job.id)
    row = _rows()[-1]
    if waited:
        assert row.status == "submitted" and not row.provider_job_id
        fake.finish("v1")
        _calls_back_during_the_send(auth_client, fake, None, cost=None)
        clock()
    asked = fake.posts[-1]["duration"]
    assert asked > 5
    with SessionLocal() as db:
        e = db.query(models.SpendEntry).filter_by(ref=f"video_job:{row.id}").one()
        assert e.is_estimate and e.cost_usd == pytest.approx(asked * get_settings().cost_video_per_second)


# ---------- a Cancel, or an error, while a clip is being sent ----------


def _finished(auth_client, live_video, monkeypatch):  # noqa: F811
    """A finished video, with the account's credit held by a Studio clip."""
    fake, pid, shot, _ = _rerolled(auth_client, live_video, monkeypatch)
    auth_client.post(f"/api/projects/{pid}/cancel")
    fake.finish("v1")  # the line is empty again: a new re-roll is sent at once
    fake.jobs["v90"] = "in_progress"  # another app's clip holds the credit
    assert _status(auth_client, pid)["project_status"] == "completed"
    return fake, pid, shot


def _cancelled_during_the_send(auth_client, live_video, fake, pid, answer=None):  # noqa: F811
    """The next POST is out when the user presses Cancel; then it is answered."""
    said, real = [], fake._post

    def post(request):
        if not said:
            assert _rows(project_id=pid)[-1].status == "sending"
            said.append(auth_client.post(f"/api/projects/{pid}/cancel").json())
            if answer is not None:
                return answer
        return real(request)

    live_video.post(f"{OR}/videos").mock(side_effect=post)
    return said


@pytest.mark.parametrize("how", ["single", "bulk", "clip only", "resent"])
@pytest.mark.parametrize("answer", [None, httpx.Response(400, json={"error": {"message": "bad request"}})])
def test_a_reroll_cancelled_while_it_is_sent_is_not_bought_once_refused(auth_client, live_video, clock,  # noqa: F811
                                                                          monkeypatch, how, answer):
    from app.db import SessionLocal
    from app.services import pipeline

    if how == "resent":
        fake, pid, shot, _ = _rerolled(auth_client, live_video, monkeypatch)
        fake.finish("v1")
        fake.jobs["v90"] = "in_progress"
        said = _cancelled_during_the_send(auth_client, live_video, fake, pid, answer)
        clock()
    else:
        fake, pid, shot = _finished(auth_client, live_video, monkeypatch)
        said = _cancelled_during_the_send(auth_client, live_video, fake, pid, answer)
        with SessionLocal() as db:
            if how == "bulk":
                ids = [s["id"] for s in _status(auth_client, pid)["shots"] if s["shot_type"] != "end_card"]
                pipeline.regenerate_shots_bulk(db, pid, ids)
            else:
                pipeline.regenerate_shot(db, pid, shot["id"], recompose=how == "single")
    assert said and said[0]["action"] == "released" and said[0]["clips_in_flight"] == 1
    row = _rows(project_id=pid)[-1]
    assert row.status == "failed" and "nothing was paid for" in row.error
    assert _status(auth_client, pid)["project_status"] == "completed"
    assert all(s["status"] == "completed" for s in _status(auth_client, pid)["shots"] if s["shot_type"] != "end_card")
    n, taken = len(fake.posts), fake.accepted()
    fake.finish("v90")
    clock(times=30)
    assert (len(fake.posts), fake.accepted()) == (n, taken)
    assert _status(auth_client, pid)["project_status"] == "completed"


def test_a_reroll_cancelled_while_it_is_sent_is_kept_when_openrouter_takes_it(auth_client, live_video, clock,  # noqa: F811
                                                                                monkeypatch):
    from app.db import SessionLocal
    from app.services import pipeline

    fake, pid, shot = _finished(auth_client, live_video, monkeypatch)
    fake.finish("v90")
    _cancelled_during_the_send(auth_client, live_video, fake, pid)
    with SessionLocal() as db:
        pipeline.regenerate_shot(db, pid, shot["id"])
    row = _rows(project_id=pid)[-1]
    assert row.status == "submitted" and row.provider_job_id and row.error == ""
    assert _status(auth_client, pid)["project_status"] == "regenerating"
    fake.finish(row.provider_job_id)
    assert _hook(auth_client, row.callback_token, row.provider_job_id).status_code == 204
    assert _status(auth_client, pid)["project_status"] == "completed" and _rows(id=row.id)[0].status == "completed"


class TimeLimit(Exception):
    """What the worker's job time limit raises, wherever the code is."""


@pytest.mark.parametrize("resent", [False, True])
@pytest.mark.parametrize("webhook_first", [False, True])
def test_a_plain_error_during_the_send_loses_nothing(auth_client, live_video, clock, webhook_first, resent):  # noqa: F811
    fake = FakeOpenRouter(live_video, 1)
    if resent:
        _studio(2)
        fake.finish("v1")

    def stop(jid):
        fake.after_accept = None
        raise TimeLimit()

    if webhook_first:
        _calls_back_during_the_send(auth_client, fake, TimeLimit())
    else:
        fake.after_accept = stop
    if resent:
        clock()
    else:
        _studio(1)
    row, jid = _rows()[-1], f"v{fake.accepted()}"
    if not webhook_first:
        assert row.status == "sending"
        assert _hook(auth_client, row.callback_token, jid).status_code == 204
    n = len(fake.posts)
    clock(times=5)
    row = _rows(id=row.id)[0]
    assert row.status == "completed" and row.cost_usd == 0.25 and row.provider_job_id == jid
    assert row.provider == "openrouter" and len(fake.posts) == n


def test_a_plain_error_before_the_send_fails_the_clip(auth_client, live_video, clock, monkeypatch):  # noqa: F811
    from app.providers.openrouter_video import OpenRouterVideoProvider

    fake = FakeOpenRouter(live_video, 1)

    def broken(self, body):
        raise TimeLimit("early")

    monkeypatch.setattr(OpenRouterVideoProvider, "send_body", broken)
    with pytest.raises(TimeLimit):
        _studio(1)
    assert _rows()[-1].status == "failed" and not fake.posts
