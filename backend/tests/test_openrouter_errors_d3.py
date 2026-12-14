"""D3: typed OpenRouter errors, honest spend on time-outs, credit headroom.

- Every 402/403/400 shape seen on the servers lands in its class (credit,
  param, refused) from metadata.reason / limit_source, with a plain message
  that carries no link and no provider body.
- A failed submit keeps the plain message, the typed fields, its provider
  and its model; the in-flight-credit 402 waits for the account's running
  jobs, then is sent once more.
- A poll refused for good fails the job at once; a transient one doesn't.
- A job past our deadline is read again later: a cost it reports is
  recorded and its clip kept; one that expired unbilled records nothing.
- A batch the OpenRouter credit or key limit can't cover is stopped before
  it starts; an unreadable balance doesn't stop it.
"""
from __future__ import annotations

import re
import time
from datetime import timedelta

import httpx
import pytest

from .test_cancel_render import _planned
from .test_video_webhooks import OR, _clip, _jobs, _status, live_video  # noqa: F401

LINK = "https://x.test/settings/credits"


def _err(status: int, message: str, **meta) -> httpx.Response:
    body = {"error": {"code": status, "message": message}}
    if meta:
        body["error"]["metadata"] = {**meta, "remedy_hint": f"See {LINK}"}
    return httpx.Response(status, json=body)


IN_FLIGHT = dict(reason="in_flight_budget_exhausted", limit_source="openrouter_in_flight_budget")
SEEN = [
    (_err(402, "This request would exceed your available credits given your current in-flight requests. "
               f"Retry after in-flight requests settle, or add credits at {LINK}", **IN_FLIGHT),
     "credit", "in_flight_budget_exhausted", "held by jobs still running"),
    (_err(402, "This request's maximum cost exceeds your available credits. Add credits, or request a "
               "shorter or lower-resolution video.", reason="weight_exceeds_budget",
          limit_source="openrouter_credits"),
     "credit", "weight_exceeds_budget", "shorter or lower-resolution"),
    (_err(402, f"Insufficient credits. Add more using {LINK}", limit_source="openrouter_credits"),
     "credit", "", "credit has run out"),
    (_err(403, "Key limit exceeded (total limit) for key 'render-box'. This limit does not reset.",
          limit_source="openrouter_key_limit"),
     "credit", "", "key's spending limit"),
    (_err(400, "HeyGen Video 1 supports prompt_enhancement turbo, quality; received fast"),
     "param", "", "didn't accept a setting"),
    (_err(400, "This model supports a single keyframe image: send either a first_frame or a last_frame, not both"),
     "param", "", "didn't accept a setting"),
    (_err(400, "The request failed because the input text 'content[0]' may contain sensitive information"),
     "refused", "", "for its content"),
    (httpx.Response(503, text="upstream down"), "transient", "", "busy or down"),
    (httpx.Response(429, json={"error": {"code": 429, "message": "Rate limited"}}), "transient", "", "busy or down"),
]


@pytest.mark.parametrize("resp, kind, reason, says", SEEN)
def test_each_seen_error_is_typed_with_a_plain_message(resp, kind, reason, says):
    from app.providers import openrouter_errors as errors
    from app.providers.refusals import is_content_refusal, is_refusal_text

    resp.request = httpx.Request("POST", f"{OR}/videos")
    e = errors.from_response(resp)
    assert e.kind == kind and e.reason == reason and says in str(e)
    # Never the provider's body: no link, no key name.
    assert "x.test" not in str(e) and "render-box" not in str(e) and e.body == ""
    assert "x.test" not in repr(e.fields()) and e.fields()["kind"] == kind
    # The app's refusal rule reads the refused one (and only it) as a refusal.
    assert is_content_refusal(e) is (kind == "refused")
    assert is_refusal_text(str(e)) is (kind == "refused")
    assert e.in_flight is (reason == "in_flight_budget_exhausted")
    assert e.transient is (kind == "transient")


def test_a_dropped_connection_is_transient():
    from app.providers import openrouter_errors as errors

    e = errors.from_transport(httpx.ReadTimeout("slow"))
    assert e.kind == "transient" and "timed out" in str(e)


@pytest.mark.parametrize("state, error, kind, says", [
    ("failed", "Generated video rejected by content moderation.", "refused", "for its content"),
    ("failed", "Failure to pass the risk control system", "refused", "for its content"),
    ("failed", "Green net check rejected text (input)", "refused", "for its content"),
    ("failed", "Video generation failed", "failed", "failed to make the clip"),
    ("expired", "Job exceeded maximum time to live", "expired", "expired the job"),
    ("cancelled", None, "cancelled", "cancelled"),
])
def test_a_failed_job_says_why(state, error, kind, says):
    from app.providers import openrouter_errors as errors
    from app.providers.refusals import is_refusal_text

    got, text = errors.job_failure(state, error)
    assert got == kind and says in text
    assert is_refusal_text(text) is (kind == "refused")


# ---------- submit ----------


def _project_with_failed_submit(auth_client, live_video, resp):  # noqa: F811
    live_video.post(f"{OR}/videos").mock(return_value=resp)
    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    return pid


def test_a_refused_submit_keeps_a_plain_message_its_fields_provider_and_model(auth_client, live_video):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    pid = _project_with_failed_submit(auth_client, live_video, SEEN[2][0])
    db = SessionLocal()
    try:
        jobs = db.query(models.VideoJob).filter_by(project_id=pid).all()
        assert jobs and all(j.status == "failed" for j in jobs)
        for j in jobs:
            shot = db.get(models.VideoShot, j.ref_id)
            assert j.provider == "openrouter" and j.model and j.model == shot.provider_model
            assert "credit has run out" in j.error and "x.test" not in j.error
            assert j.context_json["error"] == {"kind": "credit", "status": 402,
                                               "limit_source": "openrouter_credits"}
    finally:
        db.close()
    shots = _status(auth_client, pid)["shots"]
    assert any("credit has run out" in (s["error"] or "") for s in shots)
    assert not any("x.test" in (s["error"] or "") for s in shots)


def test_in_flight_credit_waits_for_running_jobs_then_sends_once_more(auth_client, live_video, monkeypatch):  # noqa: F811
    from app.services import video_jobs

    slept: list[float] = []
    monkeypatch.setattr(video_jobs, "time", type("T", (), {"sleep": staticmethod(slept.append), "time": staticmethod(time.time)}))
    waits: list[int] = []
    real = video_jobs._wait_for_in_flight
    monkeypatch.setattr(video_jobs, "_wait_for_in_flight", lambda db: (waits.append(1), real(db)))
    n = {"i": 0}

    def submit(request):
        n["i"] += 1
        if n["i"] == 1:
            return SEEN[0][0]
        return httpx.Response(202, json={"id": f"v{n['i']}", "polling_url": f"{OR}/videos/v{n['i']}",
                                         "status": "pending"})

    live_video.post(f"{OR}/videos").mock(side_effect=submit)
    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    jobs = _jobs(project_id=pid)
    # The first shot waited once and was sent again; every shot is in flight.
    assert len(waits) == 1
    # None of ours finished meanwhile: it waited the whole time, a step at a time.
    assert sum(slept) == video_jobs.IN_FLIGHT_WAIT_SECONDS
    assert jobs and all(j[3] == "submitted" for j in jobs)
    shots = _status(auth_client, pid)["shots"]
    assert not any("Waiting for OpenRouter credit" in (s["error"] or "") for s in shots)


def test_in_flight_credit_twice_fails_the_shot(auth_client, live_video, monkeypatch):  # noqa: F811
    from app.services import video_jobs

    monkeypatch.setattr(video_jobs, "_wait_for_in_flight", lambda db: None)
    notes: list[str] = []
    real_submit = video_jobs.submit

    def submit(*a, **kw):
        wait = kw.get("on_wait")
        kw["on_wait"] = (lambda text: (notes.append(text), wait(text))) if wait else None
        return real_submit(*a, **kw)

    monkeypatch.setattr(video_jobs, "submit", submit)
    pid = _project_with_failed_submit(auth_client, live_video, SEEN[0][0])
    jobs = _jobs(project_id=pid)
    assert jobs and all(j[3] == "failed" for j in jobs)
    assert notes and "Waiting for OpenRouter credit" in notes[0]
    assert any("held by jobs still running" in (s["error"] or "") for s in _status(auth_client, pid)["shots"])


def test_a_job_waiting_for_credit_is_not_polled(auth_client):
    from app import models
    from app.db import SessionLocal
    from app.providers import openrouter_errors as errors
    from app.services import video_jobs

    resp = SEEN[0][0]
    resp.request = httpx.Request("POST", f"{OR}/videos")
    seen: dict = {}

    def start(_cb):
        raise errors.from_response(resp)

    def wait(db):
        job = db.query(models.VideoJob).order_by(models.VideoJob.id.desc()).first()
        seen["next"] = job.next_check_at
        seen["now"] = video_jobs._now()

    db = SessionLocal()
    try:
        import app.services.video_jobs as vj

        orig = vj._wait_for_in_flight
        vj._wait_for_in_flight = wait
        try:
            with pytest.raises(errors.OpenRouterError):
                video_jobs.submit(db, purpose="studio", ref_id=1, project_id=None, start=start, model="acme/vid-1")
        finally:
            vj._wait_for_in_flight = orig
    finally:
        db.close()
    assert seen["next"] > seen["now"] + timedelta(seconds=video_jobs.IN_FLIGHT_WAIT_SECONDS)


# ---------- poll ----------


def _submitted_project(auth_client):
    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    return pid


def _due(**extra):
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    db = SessionLocal()
    past = video_jobs._now() - timedelta(seconds=1)
    db.query(models.VideoJob).update({"next_check_at": past, **extra})
    db.commit()
    db.close()


def test_a_poll_refused_for_good_fails_the_job_at_once(auth_client, live_video):  # noqa: F811
    from app.services import video_jobs

    pid = _submitted_project(auth_client)
    live_video.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(
        return_value=_err(403, "Key limit exceeded (total limit)", limit_source="openrouter_key_limit"))
    _due()
    video_jobs.sweep()
    jobs = _jobs(project_id=pid)
    assert jobs and all(j[3] == "failed" for j in jobs)
    assert _status(auth_client, pid)["latest_render"]["status"] == "failed"
    assert any("key's spending limit" in (s["error"] or "") for s in _status(auth_client, pid)["shots"])


def test_a_transient_poll_error_is_asked_again(auth_client, live_video):  # noqa: F811
    from app.services import video_jobs

    pid = _submitted_project(auth_client)
    live_video.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(return_value=httpx.Response(503))
    _due()
    video_jobs.sweep()
    assert all(j[3] in ("submitted", "running") for j in _jobs(project_id=pid))


def test_a_job_refused_at_poll_reads_as_a_refusal(auth_client, live_video):  # noqa: F811
    from app import models
    from app.db import SessionLocal
    from app.providers.refusals import is_refusal_text
    from app.services import video_jobs

    pid = _submitted_project(auth_client)
    live_video.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(return_value=httpx.Response(
        200, json={"status": "failed", "error": "Generated video rejected by content moderation."}))
    _due()
    video_jobs.sweep()
    db = SessionLocal()
    try:
        jobs = db.query(models.VideoJob).filter_by(project_id=pid).all()
        assert jobs and all(j.status == "failed" and is_refusal_text(j.error) for j in jobs)
        assert all(j.context_json["error"] == {"kind": "refused"} for j in jobs)
    finally:
        db.close()


# ---------- a job past our deadline ----------


def _timed_out(auth_client, live_video):  # noqa: F811
    from app.services import video_jobs

    pid = _submitted_project(auth_client)
    route = live_video.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(
        return_value=httpx.Response(200, json={"status": "in_progress"}))
    _due(deadline_at=video_jobs._now() - timedelta(seconds=1))
    video_jobs.sweep()
    return pid, route


def _late_now(pid):
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    db = SessionLocal()
    try:
        ids = [j.id for j in db.query(models.VideoJob).filter_by(project_id=pid)]
        now = video_jobs._now()
        # Due now; still armed (past its completed_at), as the late marking leaves it.
        db.query(models.VideoJob).update({"next_check_at": now - timedelta(seconds=1),
                                          "completed_at": now - timedelta(minutes=11)})
        db.commit()
        assert sorted(video_jobs.late_due(db)) == sorted(ids)
        return [video_jobs.late_check(db, i) for i in ids]
    finally:
        db.close()


def _spend(pid):
    from app import models
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        return [(e.cost_usd, e.is_estimate) for e in db.query(models.SpendEntry).filter_by(project_id=pid)
                if (e.ref or "").startswith("video_job:")]
    finally:
        db.close()


def test_a_timed_out_job_that_finishes_later_records_its_cost_and_keeps_its_clip(auth_client, live_video):  # noqa: F811
    from pathlib import Path

    from app import models
    from app.db import SessionLocal

    pid, route = _timed_out(auth_client, live_video)
    assert _status(auth_client, pid)["latest_render"]["status"] == "failed"
    assert _spend(pid) == []
    route.mock(return_value=httpx.Response(200, json={"status": "completed", "usage": {"cost": 0.42}}))
    assert set(_late_now(pid)) == {"finished"}
    assert _spend(pid) and all(c == (0.42, False) for c in _spend(pid))
    db = SessionLocal()
    try:
        for j in db.query(models.VideoJob).filter_by(project_id=pid):
            assert j.status == "failed" and Path(j.result_path).is_file()
            assert "billed $0.42 (recorded)" in j.error and "late_until" not in j.context_json
    finally:
        db.close()
    assert _late_now_none(pid)


def _late_now_none(pid):
    from app.db import SessionLocal
    from app.services import video_jobs

    db = SessionLocal()
    try:
        return video_jobs.late_due(db) == []
    finally:
        db.close()


def test_a_timed_out_job_that_expires_unbilled_records_nothing_and_says_so(auth_client, live_video):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    pid, route = _timed_out(auth_client, live_video)
    route.mock(return_value=httpx.Response(200, json={
        "status": "expired", "error": "Job exceeded maximum time to live", "usage": None}))
    assert set(_late_now(pid)) == {"expired"}
    assert _spend(pid) == []
    db = SessionLocal()
    try:
        assert all("expired it without billing; nothing was recorded" in j.error
                   for j in db.query(models.VideoJob).filter_by(project_id=pid))
    finally:
        db.close()


def test_a_timed_out_job_still_running_is_given_up_after_the_window(auth_client, live_video):  # noqa: F811
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    pid, _ = _timed_out(auth_client, live_video)
    assert set(_late_now(pid)) == {"waiting"}
    db = SessionLocal()
    try:
        for j in db.query(models.VideoJob).filter_by(project_id=pid):
            j.context_json = {**j.context_json, "late_until": (video_jobs._now() - timedelta(minutes=1)).isoformat()}
        db.commit()
    finally:
        db.close()
    assert set(_late_now(pid)) == {"gave up"}
    assert _spend(pid) == []


# ---------- credit headroom ----------


@pytest.fixture
def headroom(monkeypatch):
    """OpenRouter's /credits and /key answers (dict by path; missing: unreadable)."""
    from app.services import openrouter_credit

    openrouter_credit._reset_cache()
    answers: dict = {}
    monkeypatch.setattr(openrouter_credit, "_mocked", lambda: False)
    monkeypatch.setattr(openrouter_credit.provider_keys, "resolve", lambda name: "sk-or")
    monkeypatch.setattr(openrouter_credit, "_get", lambda client, base, path, key: answers.get(path))
    yield answers
    openrouter_credit._reset_cache()


def test_headroom_stops_a_batch_the_credit_cant_cover(headroom):
    from app.services import openrouter_credit

    headroom["/credits"] = {"total_credits": 10.0, "total_usage": 9.0}
    headroom["/key"] = {"limit": None, "limit_remaining": None}
    msg = openrouter_credit.shortfall(2.5, "this video")
    assert "about $2.50" in msg and "$1.00 of OpenRouter credit is left" in msg
    assert openrouter_credit.shortfall(0.8, "this video") is None


def test_headroom_stops_a_batch_past_the_keys_limit(headroom):
    from app.services import openrouter_credit

    headroom["/credits"] = {"total_credits": 100.0, "total_usage": 1.0}
    headroom["/key"] = {"limit": 5.0, "limit_remaining": 0.5}
    msg = openrouter_credit.shortfall(2.0, "this loop")
    assert msg.startswith("This loop would cost") and "key's spending limit has only $0.50 left" in msg


def test_an_unreadable_balance_lets_the_batch_go_ahead(headroom):
    from app.services import openrouter_credit

    assert openrouter_credit.headroom() == {"credit_left": None, "key_left": None}
    assert openrouter_credit.shortfall(50.0, "this video") is None


def test_generate_video_is_refused_before_anything_is_sent(auth_client, headroom, monkeypatch):
    from app.api import generation

    headroom["/credits"] = {"total_credits": 1.0, "total_usage": 1.0}
    # The project's video model is served by OpenRouter (the mock stands in).
    monkeypatch.setattr(generation, "openrouter_share", lambda db, project, plan: max(plan["total"], 0.5))
    pid = _planned(auth_client)
    r = auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    assert r.status_code == 402 and "OpenRouter credit is left" in r.json()["detail"]
    assert _jobs(project_id=pid) == []


def test_only_clips_routed_to_openrouter_count_toward_headroom(monkeypatch):
    """A shot whose override routes it elsewhere, a reused clip and a
    lip-sync shot on a mocked avatar are not OpenRouter's to bill."""
    from types import SimpleNamespace

    from app.api import generation
    from app.providers import registry
    from app.services import model_registry

    monkeypatch.setattr(model_registry, "active_model", lambda kind: "or/video" if kind == "video" else "or/avatar")
    avatar = {"provider": "openrouter"}
    monkeypatch.setattr(model_registry, "provider_for", lambda kind, model: avatar["provider"])
    monkeypatch.setattr(registry, "provider_label",
                        lambda kind, model: "openrouter" if model.startswith("or/") else "sogni")
    shots = [SimpleNamespace(id=1, model_override=""), SimpleNamespace(id=2, model_override="sogni/cheap"),
             SimpleNamespace(id=3, model_override=""), SimpleNamespace(id=4, model_override="")]
    project = SimpleNamespace(shots=shots)
    plan = {"total": 9.0, "shots": [
        {"id": 1, "action": "generate", "lipsync": False, "cost": 1.0},
        {"id": 2, "action": "generate", "lipsync": False, "cost": 2.0},
        {"id": 3, "action": "reuse", "lipsync": False, "cost": 0.0},
        {"id": 4, "action": "generate", "lipsync": True, "cost": 4.0},
    ]}
    assert generation.openrouter_share(None, project, plan) == 5.0
    avatar["provider"] = "mock"
    assert generation.openrouter_share(None, project, plan) == 1.0


def _loop_headroom(monkeypatch, strategy):
    from types import SimpleNamespace

    from app.api import ambient
    from app.providers import registry
    from app.services import openrouter_credit

    asked: list = []
    monkeypatch.setattr(ambient.svc, "_config_of", lambda project: object())
    monkeypatch.setattr(ambient.svc, "plan_loop", lambda cfg: SimpleNamespace(strategy=strategy, model="or/video"))
    monkeypatch.setattr(registry, "provider_label", lambda kind, model: "openrouter")
    monkeypatch.setattr(ambient.svc, "estimate_ambient_cost", lambda cfg, plan: {"total": 9.0, "lines": [
        {"unit": "image", "cost": 0.5}, {"unit": "sec", "cost": 3.0},
        {"unit": "track", "cost": 4.0}, {"unit": "sound", "cost": 1.5}]})
    monkeypatch.setattr(openrouter_credit, "require_headroom", lambda due, what: asked.append(due))
    ambient._require_openrouter_headroom(object())
    return asked


def test_a_loop_checks_headroom_for_its_clips_only(monkeypatch):
    assert _loop_headroom(monkeypatch, "chain") == [3.0]


def test_a_drift_loop_makes_no_clips_so_needs_no_headroom(monkeypatch):
    assert _loop_headroom(monkeypatch, "drift") == []


def test_old_failures_cant_crowd_out_a_late_check(auth_client, live_video):  # noqa: F811
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    pid, _ = _timed_out(auth_client, live_video)
    db = SessionLocal()
    try:
        late = sorted(j.id for j in db.query(models.VideoJob).filter_by(project_id=pid))
        now = video_jobs._now()
        db.query(models.VideoJob).update({"next_check_at": now - timedelta(seconds=1),
                                          "completed_at": now - timedelta(minutes=11)})
        # Many ordinary failures, newer and due first by next_check_at, parked by fail().
        for i in range(250):
            done = now - timedelta(minutes=30) + timedelta(seconds=i)
            db.add(models.VideoJob(purpose="shot", ref_id=0, provider="openrouter", status="failed",
                                   callback_token=f"old-{i}", completed_at=done, next_check_at=done))
        db.commit()
        assert sorted(video_jobs.late_due(db, limit=len(late))) == late
    finally:
        db.close()


def test_a_failed_job_is_parked_and_settling_parks_it_again(auth_client, live_video):  # noqa: F811
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    pid, _ = _timed_out(auth_client, live_video)
    db = SessionLocal()
    try:
        for j in db.query(models.VideoJob).filter_by(project_id=pid):
            assert j.next_check_at > j.completed_at  # armed for a late check
    finally:
        db.close()
    live_video.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(
        return_value=httpx.Response(200, json={"status": "expired"}))
    assert set(_late_now(pid)) == {"expired"}
    db = SessionLocal()
    try:
        for j in db.query(models.VideoJob).filter_by(project_id=pid):
            assert j.next_check_at == j.completed_at
        assert video_jobs.late_due(db) == []
    finally:
        db.close()
