"""A clip OpenRouter won't take because running clips hold the account's
credit waits as a row, not in a worker: it survives a restart, is sent at
most once more, takes its turn, and isn't sent (or paid for) once cancelled."""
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
        router.post(f"{OR}/videos").mock(side_effect=self._post)
        router.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(side_effect=self._get)

    def _post(self, request):
        body = json.loads(request.content)
        self.posts.append(body)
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
    assert len(rows) >= 2 and rows[0].provider_job_id == "v1"
    assert all(video_jobs.is_waiting(r) for r in waiting) and len(_notes(auth_client, pid)) == len(waiting)
    first_try = fake.posts[1]
    clock(times=3)
    assert len(fake.posts) == len(rows)  # nothing sent while the credit is held
    fake.finish("v1")
    clock()
    assert fake.posts[len(rows)] == first_try  # the same request, callback address and all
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
    assert fake.accepted() == n and len(fake.posts) == 2 * n - 1  # each paid once


def test_with_nothing_finishing_it_is_sent_after_five_minutes_and_only_once(auth_client, live_video, clock):  # noqa: F811
    fake, pid = _render(auth_client, live_video)
    n = len(fake.posts)
    clock(times=300 // STEP)
    assert len(fake.posts) == n
    clock(times=4)
    assert len(fake.posts) == n + 1  # its one resend, refused again
    st = _status(auth_client, pid)
    assert st["latest_render"]["status"] == "failed"
    assert any("held by jobs still running" in (s["error"] or "") for s in st["shots"])


def test_a_clip_that_had_already_finished_frees_nothing(auth_client, live_video, clock):  # noqa: F811
    """Our row hasn't heard yet that j1 is done; the 402 came all the same."""
    fake = FakeOpenRouter(live_video, 1)
    fake.after_accept = lambda jid: fake.jobs.update({jid: "completed"}) if jid == "v1" else None
    real = fake._post

    def post(request):
        if len(fake.posts) == 1:  # the second clip: refused though j1 is finished
            fake.posts.append(json.loads(request.content))
            return SEEN[0][0]
        return real(request)

    live_video.post(f"{OR}/videos").mock(side_effect=post)
    from app.services import video_jobs

    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    row = _rows(project_id=pid)[1]
    wait = row.context_json[video_jobs._WAIT]
    assert wait["known"] == [_rows(project_id=pid)[0].id] and wait["running"] == []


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
    same = [b for b in fake.posts if b["prompt"] == fake.posts[1]["prompt"]]
    assert len(same) == 2  # its first try and its one resend, never a third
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
    assert len(fake.posts) == 5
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
    assert _sent(ids) == [True] * 4 and len(fake.posts) == 6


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
    assert _sent(ids) == [True, False, True] and len(fake.posts) == 4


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
    clock(times=300 // STEP + 3)
    assert _rows(project_id=pid, purpose="shot") == [] and fake.accepted() == 1
    assert len(fake.posts) == (2 if cancelled else 3)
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
