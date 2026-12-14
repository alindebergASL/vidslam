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
import respx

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
    # Refusals carried outside error.message, or on another status.
    (httpx.Response(403, json={"error": {"code": 403, "message": "Your input was flagged for \"sexual\".",
                                         "metadata": {"reasons": ["sexual"], "flagged_input": "..."}}}),
     "refused", "", "for its content"),
    (httpx.Response(403, json={"error": {"code": 403, "message": "Request rejected",
                                         "metadata": {"reasons": ["violence"]}}}),
     "refused", "", "for its content"),
    (httpx.Response(400, json={"error": {"code": "InputTextSensitiveContentDetected", "message": "Bad request"}}),
     "refused", "", "for its content"),
    (httpx.Response(400, json={"code": "InputTextSensitiveContentDetected"}), "refused", "", "for its content"),
    (httpx.Response(400, json={"error": {"code": 400, "message": "Provider returned error",
                                         "metadata": {"raw": f"content_policy_violation, see {LINK}"}}}),
     "refused", "", "for its content"),
    (httpx.Response(422, json={"error": {"code": 422, "message": "Your prompt was flagged by moderation"}}),
     "refused", "", "for its content"),
    (httpx.Response(408, json={"error": {"code": 408, "message": "Request timed out"}}),
     "transient", "", "busy or down"),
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

    e = errors.from_transport(httpx.ConnectError("down"))
    assert e.kind == "transient" and "couldn't be reached" in str(e) and "tried again" in str(e)
    # Sent, then no answer: it may be running at OpenRouter, so not "try again".
    e = errors.from_transport(httpx.ReadTimeout("slow"))
    assert e.kind == "transient" and "may have started at OpenRouter" in str(e)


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
    monkeypatch.setattr(video_jobs, "_wait_for_in_flight", lambda db, wanted=None: (waits.append(1), real(db, wanted)))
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

    monkeypatch.setattr(video_jobs, "_wait_for_in_flight", lambda db, wanted=None: None)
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

    def wait(db, wanted=None):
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


# ---------- host review: waits, cancel, lip-sync, webhooks, late spend ----------


def _in_flight_error():
    from app.providers import openrouter_errors as errors

    resp = SEEN[0][0]
    resp.request = httpx.Request("POST", f"{OR}/videos")
    return errors.from_response(resp)


def test_the_wait_ends_as_soon_as_one_of_ours_finishes_at_openrouter(monkeypatch):
    from app.services import video_jobs

    slept: list[float] = []
    monkeypatch.setattr(video_jobs, "time", type("T", (), {"sleep": staticmethod(slept.append),
                                                          "time": staticmethod(time.time)}))
    # (finished, running): 7 runs, then finishes at the second step.
    answers = iter([(set(), {7}), (set(), {7}), ({7}, set())])
    monkeypatch.setattr(video_jobs, "_finished_at_openrouter", lambda db, known=frozenset(): next(answers))
    video_jobs._wait_for_in_flight(None)
    assert sum(slept) == 2 * video_jobs.IN_FLIGHT_POLL_SECONDS


def test_the_wait_asks_openrouter_not_our_rows(auth_client, live_video):  # noqa: F811
    from app.db import SessionLocal
    from app.services import video_jobs

    _submitted_project(auth_client)
    route = live_video.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(
        return_value=httpx.Response(200, json={"status": "in_progress"}))
    with SessionLocal() as db:
        done, running = video_jobs._finished_at_openrouter(db)
        assert done == set() and running and route.called
        route.mock(return_value=httpx.Response(200, json={"status": "completed", "unsigned_urls": []}))
        done, _ = video_jobs._finished_at_openrouter(db)
        assert done == running and video_jobs._finished_at_openrouter(db, frozenset(done)) == (set(), set())
    # Asking doesn't change our rows: the sweeper still settles them.
    assert all(j[3] == "submitted" for j in _jobs())


def test_a_cancel_while_waiting_for_credit_sends_nothing_more(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.services import pipeline, video_jobs

    monkeypatch.setattr(video_jobs, "time", type("T", (), {"sleep": staticmethod(lambda s: None),
                                                          "time": staticmethod(time.time)}))
    monkeypatch.setattr(video_jobs, "_finished_at_openrouter", lambda db, known=frozenset(): (set(), set()))
    sent: list[int] = []

    def start(_cb):
        sent.append(1)
        raise _in_flight_error()

    asked = {"n": 0}

    def wanted():
        asked["n"] += 1
        return asked["n"] < 3  # cancelled during the wait

    with SessionLocal() as db:
        with pytest.raises(pipeline.RenderCancelled):
            video_jobs.submit(db, purpose="studio", ref_id=1, project_id=None, start=start,
                              model="acme/vid-1", still_wanted=wanted)
        job = db.query(models.VideoJob).order_by(models.VideoJob.id.desc()).first()
        assert job.status == "failed" and "cancelled while waiting" in job.error
    assert sent == [1]


def test_a_cancelled_render_is_not_wanted_and_a_superseded_loop_clip_neither(auth_client):
    from app import models
    from app.db import SessionLocal
    from app.services import pipeline

    pid = _planned(auth_client)
    with SessionLocal() as db:
        render = models.Render(project_id=pid, status="generating_shots")
        db.add(render)
        db.commit()
        rid = render.id
        wanted = pipeline._still_wanted(pid, 1, rid, "shot")
        assert wanted() is True
        render.status = "cancelled"
        db.commit()
        assert wanted() is False
        # An Ambient clip no longer in the project's chain.
        assert pipeline._still_wanted(pid, 12345, None, "ambient_segment")() is False


def test_the_resent_clip_gets_its_whole_time(auth_client, monkeypatch):
    from app.db import SessionLocal
    from app.services import video_jobs

    later = timedelta(minutes=5)
    clock = {"shift": timedelta(0)}
    real_now = video_jobs._now
    monkeypatch.setattr(video_jobs, "_now", lambda: real_now() + clock["shift"])
    monkeypatch.setattr(video_jobs, "_wait_for_in_flight", lambda db, wanted=None: clock.update(shift=later))
    calls = {"n": 0}

    def start(_cb):
        from app.providers.base import SubmittedJob

        calls["n"] += 1
        if calls["n"] == 1:
            raise _in_flight_error()
        return SubmittedJob(provider="openrouter", model="acme/vid-1", job_id="v9", polling_url=f"{OR}/videos/v9")

    with SessionLocal() as db:
        job = video_jobs.submit(db, purpose="studio", ref_id=1, project_id=None, start=start, model="acme/vid-1")
        minutes = video_jobs.get_settings().video_job_timeout_minutes
        assert job.deadline_at >= real_now() + later + timedelta(minutes=minutes) - timedelta(seconds=5)


def _lipsync_raises(auth_client, monkeypatch, exc_factory):
    from app.providers import mock_avatar

    from .test_refusal_fallbacks import _lipsync_on, _shots_and_jobs
    from .test_review_fixes import _talking_project

    calls: list[int] = []

    def fail(self, **kw):
        calls.append(1)
        raise exc_factory()

    monkeypatch.setattr(mock_avatar.MockAvatarProvider, "submit_avatar", fail)
    _lipsync_on(auth_client)
    pid = _talking_project(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    return _shots_and_jobs(pid), calls


def test_a_lipsync_credit_error_is_not_redone_on_the_video_model(auth_client, monkeypatch):
    from app.providers import openrouter_errors as errors

    def out():
        resp = SEEN[2][0]
        resp.request = httpx.Request("POST", f"{OR}/videos")
        return errors.from_response(resp, "the talking-head clip")

    (th, video, (status, _)), _ = _lipsync_raises(auth_client, monkeypatch, out)
    assert status == "failed" and th[0][0] == "failed" and "credit has run out" in th[0][2]
    assert video == 0


def test_a_lipsync_in_flight_error_waits_once_then_stops(auth_client, monkeypatch):
    from app.services import video_jobs

    waits: list[int] = []
    monkeypatch.setattr(video_jobs, "_wait_for_in_flight", lambda db, wanted=None: waits.append(1))
    (th, video, (status, _)), calls = _lipsync_raises(auth_client, monkeypatch, _in_flight_error)
    assert waits == [1] and len(calls) == 2  # one wait, one resend, no video-model fallback
    assert th[0][0] == "failed" and video == 0


def test_a_lipsync_clip_too_dear_for_the_credit_may_still_use_the_video_model(auth_client, monkeypatch):
    from app.providers import openrouter_errors as errors

    def too_big():
        resp = SEEN[1][0]
        resp.request = httpx.Request("POST", f"{OR}/videos")
        return errors.from_response(resp, "the talking-head clip")

    (th, video, (status, error)), _ = _lipsync_raises(auth_client, monkeypatch, too_big)
    assert th[0][2].startswith("lip-sync failed, used video model instead") and video >= 1


def test_a_bulk_reroll_stops_at_a_credit_error(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.providers import openrouter_errors as errors
    from app.services import pipeline

    pid = _planned(auth_client)
    tried: list[int] = []

    def regen(db, project, shot, after):
        tried.append(shot.id)
        resp = SEEN[2][0]
        resp.request = httpx.Request("POST", f"{OR}/videos")
        raise errors.from_response(resp)

    monkeypatch.setattr(pipeline, "_submit_regen", regen)
    with SessionLocal() as db:
        ids = [s.id for s in db.get(models.VideoProject, pid).shots if s.shot_type != "end_card"]
        assert len(ids) > 1
        assert pipeline.regenerate_shots_bulk(db, pid, ids) == []
    assert tried == ids[:1]


def test_a_bulk_reroll_waits_for_credit_once_in_all(auth_client, monkeypatch):
    from app.db import SessionLocal
    from app.providers import openrouter_errors as errors
    from app.services import video_jobs

    waits: list[int] = []
    monkeypatch.setattr(video_jobs, "_wait_for_in_flight", lambda db, wanted=None: waits.append(1))

    def start(_cb):
        raise _in_flight_error()

    token = video_jobs.credit_waits.set([1])
    try:
        with SessionLocal() as db:
            for _ in range(2):
                with pytest.raises(errors.OpenRouterError):
                    video_jobs.submit(db, purpose="studio", ref_id=1, project_id=None, start=start)
    finally:
        video_jobs.credit_waits.reset(token)
    assert waits == [1]


def test_a_failed_webhook_is_typed_plain_and_its_cost_recorded_once(auth_client, live_video):  # noqa: F811
    from app import models
    from app.db import SessionLocal

    pid = _submitted_project(auth_client)
    jobs = _jobs(project_id=pid)
    _, token, jid, *_ = jobs[0]
    body = {"type": "video.generation.failed",
            "data": {"id": jid, "status": "failed", "usage": {"cost": 0.12},
                     "error": {"code": "moderation", "message": f"Generated video rejected by content moderation. {LINK}"}}}
    for _ in range(2):  # a retried delivery
        auth_client.post(f"/api/webhooks/openrouter/videos/{token}", json=body)
    with SessionLocal() as db:
        job = db.get(models.VideoJob, jobs[0][0])
        assert job.status == "failed" and job.context_json["error"] == {"kind": "refused"}
        assert "refused the clip for its content" in job.error and "x.test" not in job.error
        assert "{" not in job.error  # no dict repr
    assert _spend(pid) == [(0.12, False)]


def test_a_failed_poll_with_a_cost_records_it_once(auth_client, live_video):  # noqa: F811
    from app.services import video_jobs

    pid = _submitted_project(auth_client)
    live_video.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(return_value=httpx.Response(200, json={
        "status": "failed", "error": "upstream crashed", "usage": {"cost": 0.05}}))
    _due()
    video_jobs.sweep()
    video_jobs.sweep()
    n = len(_jobs(project_id=pid))
    assert _spend(pid) == [(0.05, False)] * n


def test_a_late_success_with_no_cost_still_gets_a_ledger_row(auth_client, live_video):  # noqa: F811
    pid, route = _timed_out(auth_client, live_video)
    route.mock(return_value=httpx.Response(200, json={
        "status": "completed", "unsigned_urls": [f"{OR}/videos/v1/content?index=0"]}))
    assert set(_late_now(pid)) == {"finished"}
    rows = _spend(pid)
    assert rows and all(est is True for _, est in rows) and len(rows) == len(_jobs(project_id=pid))


@pytest.mark.parametrize("status, late", [(403, True), (404, False)])
def test_a_poll_refused_for_good_is_still_read_later_unless_unknown(auth_client, live_video, status, late):  # noqa: F811
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    pid = _submitted_project(auth_client)
    live_video.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(
        return_value=httpx.Response(status, json={"error": {"code": status, "message": "nope"}}))
    _due()
    video_jobs.sweep()
    with SessionLocal() as db:
        jobs = db.query(models.VideoJob).filter_by(project_id=pid).all()
        assert jobs and all(j.status == "failed" for j in jobs)
        assert all(("late_until" in (j.context_json or {})) is late for j in jobs)


def test_the_avatar_submit_raises_typed_errors(monkeypatch):
    from app.providers import openrouter_errors as errors
    from app.providers.openrouter_avatar import OpenRouterAvatarProvider

    with respx.mock(assert_all_called=False) as router:
        router.post(f"{OR}/videos").mock(return_value=SEEN[2][0])
        with pytest.raises(errors.OpenRouterError) as e:
            OpenRouterAvatarProvider(api_key="sk-or").submit_avatar(
                portrait_url="https://x.test/p.png", audio_url=None, script="hi")
        assert e.value.kind == "credit" and e.value.what == "the talking-head clip"
        router.post(f"{OR}/videos").mock(side_effect=httpx.ConnectError("down"))
        with pytest.raises(errors.OpenRouterError) as e:
            OpenRouterAvatarProvider(api_key="sk-or").submit_avatar(
                portrait_url="https://x.test/p.png", audio_url=None, script="hi")
        assert e.value.transient


@pytest.mark.parametrize("resp", [httpx.Response(401, json={"error": {"message": "no"}}),
                                  httpx.Response(200, text="<html>oops</html>"),
                                  httpx.Response(200, json=["not", "an", "object"])])
def test_an_unreadable_credit_answer_reads_as_unknown(resp):
    from app.services import openrouter_credit

    with respx.mock(assert_all_called=False) as router:
        router.get("https://x.test/credits").mock(return_value=resp)
        with httpx.Client() as client:
            assert openrouter_credit._get(client, "https://x.test", "/credits", "sk-or") is None


def test_a_refused_reading_is_read_afresh_on_the_next_try(headroom):
    from fastapi import HTTPException

    from app.services import openrouter_credit

    headroom["/credits"] = {"total_credits": 1.0, "total_usage": 1.0}
    with pytest.raises(HTTPException):
        openrouter_credit.require_headroom(1.0, "this video")
    headroom["/credits"] = {"total_credits": 50.0, "total_usage": 1.0}  # credit added
    openrouter_credit.require_headroom(1.0, "this video")


def test_generate_loop_is_refused_before_anything_is_sent(auth_client, headroom, monkeypatch):
    from app.providers import registry

    from .test_ambient import SHORT

    headroom["/credits"] = {"total_credits": 1.0, "total_usage": 1.0}
    monkeypatch.setattr(registry, "provider_label", lambda kind, model: "openrouter")
    sid = auth_client.post("/api/ambient", json={"config": SHORT, "generate": False}).json()["id"]
    r = auth_client.post(f"/api/ambient/{sid}/generate-loop")
    assert r.status_code == 402 and "OpenRouter credit is left" in r.json()["detail"]
    assert auth_client.get(f"/api/ambient/{sid}").json()["status"] != "generating"


# ---------- headroom at every batch entry point (the real gate) ----------


@pytest.fixture
def broke(headroom, monkeypatch):
    """No OpenRouter credit left, and every video model served by OpenRouter
    (the mock stands in): the gates themselves decide."""
    from app.providers import registry

    headroom["/credits"] = {"total_credits": 1.0, "total_usage": 1.0}

    def gate():
        monkeypatch.setattr(registry, "provider_label", lambda kind, model: "openrouter")
    return gate


def _refused_for_credit(r):
    assert r.status_code == 402, r.text
    assert "OpenRouter credit is left" in r.json()["detail"]


def test_retry_resume_checks_headroom(auth_client, broke):
    pid = _planned(auth_client)
    broke()
    _refused_for_credit(auth_client.post(f"/api/projects/{pid}/retry"))
    assert _jobs(project_id=pid) == []


def test_bulk_reroll_checks_headroom(auth_client, broke):
    from app import models
    from app.db import SessionLocal

    pid = _planned(auth_client)
    with SessionLocal() as db:
        ids = [s.id for s in db.get(models.VideoProject, pid).shots if s.shot_type != "end_card"]
    broke()
    _refused_for_credit(auth_client.post(f"/api/projects/{pid}/shots/regenerate-bulk", json={"shot_ids": ids}))
    assert _jobs(project_id=pid) == []


def test_ambient_create_and_generate_checks_headroom(auth_client, broke):
    from .test_ambient import SHORT

    broke()
    _refused_for_credit(auth_client.post("/api/ambient", json={"config": SHORT, "generate": True}))
    # Creating without generating is free, and not checked.
    assert auth_client.post("/api/ambient", json={"config": SHORT, "generate": False}).status_code == 201


def test_ambient_batch_checks_headroom(auth_client, broke):
    from .test_ambient import SHORT

    broke()
    r = auth_client.post("/api/ambient/batch", json={"presets": ["waterfall", "ocean"], "config": SHORT})
    _refused_for_credit(r)
    assert "This batch would cost" in r.json()["detail"]


def test_resume_loop_checks_headroom_for_the_clips_left(auth_client, broke, monkeypatch):
    from .test_ambient_waste import CHAIN, _scene, _spy_submits

    calls = _spy_submits(monkeypatch, fail_on={3})
    sid = _scene(auth_client, **CHAIN)["id"]
    broke()
    r = auth_client.post(f"/api/ambient/{sid}/resume-loop")
    _refused_for_credit(r)
    assert "The rest of this loop" in r.json()["detail"] and len(calls) == 3


def test_hook_lab_make_checks_headroom_for_a_new_shot_1(auth_client, broke):
    from .test_hook_lab import _base, _create, _make

    pid, base_id = _base(auth_client)
    made = _create(auth_client, pid, base_id, [
        {"hook_text": "Fact: stop scrolling.", "style": "stat", "shot1_source": "new", "shot1_prompt": "a red car"}])
    broke()
    r = _make(auth_client, pid, [v["id"] for v in made["variants"]])
    _refused_for_credit(r)
    assert "These openings would cost" in r.json()["detail"]


# ---------- re-review: one refusal rule, the wait, cancel, one wait per batch ----------


@pytest.mark.parametrize("state, error, says", [
    ("failed", {"code": "content_policy_violation", "message": "Video generation failed"}, "content_policy_violation"),
    ("cancelled", "Generated video rejected by content moderation.", "content moderation"),
    ("expired", {"message": "stopped", "metadata": {"raw": {"detail": "NSFW content detected"}}}, "NSFW"),
    ("failed", {"message": "x", "metadata": {"reasons": ["violence"]}}, "x"),
    ("failed", {"message": "Video generation failed", "type": "content_policy_violation"}, "content_policy"),
    ("failed", ["upstream", "content_policy_violation"], "content_policy"),
])
def test_a_refusal_anywhere_in_a_job_error_is_a_refusal(state, error, says):
    from app.providers import openrouter_errors as errors

    kind, msg = errors.job_failure(state, error)
    assert kind == "refused" and "for its content" in msg and says in msg
    assert "{" not in msg  # never a dict repr


@pytest.mark.parametrize("body", [
    {"error": "Your prompt was flagged"},
    {"detail": "content policy violation"},
    {"error": {"message": "bad", "metadata": {"provider_name": "acme", "other": "sensitive content"}}},
])
def test_a_refusal_anywhere_in_a_response_is_a_refusal(body):
    from app.providers import openrouter_errors as errors

    e = errors.from_response(httpx.Response(400, json=body, request=httpx.Request("POST", f"{OR}/videos")))
    assert e.kind == "refused"


def _avatar_job_ends(auth_client, monkeypatch, kind: str, error) -> int:
    """A talking-head render whose lip-sync job (on OpenRouter) is accepted,
    then reported `kind` by webhook with `error`."""
    from app import config, models, providers
    from app.db import SessionLocal
    from app.providers.openrouter_avatar import OpenRouterAvatarProvider

    from .test_review_fixes import _talking_project

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")
    config.get_settings.cache_clear()
    real = OpenRouterAvatarProvider(api_key="sk-or")
    monkeypatch.setattr(providers, "get_avatar", lambda: real)
    pid = _talking_project(auth_client)
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{OR}/videos").mock(return_value=httpx.Response(202, json={
            "id": "a1", "polling_url": f"{OR}/videos/a1"}))
        auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
        with SessionLocal() as db:
            token = db.query(models.VideoJob).filter_by(purpose="avatar").one().callback_token
        r = auth_client.post(f"/api/webhooks/openrouter/videos/{token}", json={
            "type": f"video.generation.{kind}", "data": {"id": "a1", "status": kind, "error": error}})
        assert r.status_code == 204
    return pid


@pytest.mark.parametrize("kind, error", [
    ("failed", {"code": "content_policy_violation", "message": "Video generation failed"}),
    ("cancelled", "Generated video rejected by content moderation."),
])
def test_a_lipsync_job_refused_by_webhook_is_not_redone_on_the_video_model(auth_client, monkeypatch, kind, error):
    from .test_refusal_fallbacks import _shots_and_jobs

    pid = _avatar_job_ends(auth_client, monkeypatch, kind, error)
    th, video, (status, _) = _shots_and_jobs(pid)
    assert th[0][0] == "failed" and "refused this shot for its content" in th[0][2]
    assert video == 0 and status == "failed"


def test_a_lipsync_job_refused_at_poll_with_a_dict_error_is_not_redone(auth_client, monkeypatch):
    from app import config, models, providers
    from app.db import SessionLocal
    from app.providers.openrouter_avatar import OpenRouterAvatarProvider
    from app.services import video_jobs

    from .test_refusal_fallbacks import _shots_and_jobs
    from .test_review_fixes import _talking_project

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")
    monkeypatch.setenv("VIDEO_WEBHOOKS", "off")
    config.get_settings.cache_clear()
    real = OpenRouterAvatarProvider(api_key="sk-or")
    monkeypatch.setattr(providers, "get_avatar", lambda: real)
    pid = _talking_project(auth_client)
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{OR}/videos").mock(return_value=httpx.Response(202, json={
            "id": "a1", "polling_url": f"{OR}/videos/a1"}))
        router.get(f"{OR}/videos/a1").mock(return_value=httpx.Response(200, json={
            "status": "failed", "error": {"code": "content_policy_violation", "message": "Video generation failed"}}))
        auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
        with SessionLocal() as db:
            db.query(models.VideoJob).update({"next_check_at": video_jobs._now() - timedelta(seconds=1)})
            db.commit()
        video_jobs.sweep()
    th, video, _ = _shots_and_jobs(pid)
    assert th[0][0] == "failed" and "refused this shot for its content" in th[0][2] and video == 0


def test_a_job_that_had_already_finished_does_not_end_the_wait(auth_client, live_video, monkeypatch):  # noqa: F811
    from app.db import SessionLocal
    from app.services import video_jobs

    _submitted_project(auth_client)
    # Every running job of ours had already finished at OpenRouter before the 402.
    live_video.get(url__regex=rf"{re.escape(OR)}/videos/v\d+$").mock(
        return_value=httpx.Response(200, json={"status": "completed", "unsigned_urls": []}))
    slept: list[float] = []
    monkeypatch.setattr(video_jobs, "time", type("T", (), {"sleep": staticmethod(slept.append),
                                                          "time": staticmethod(time.time)}))
    with SessionLocal() as db:
        video_jobs._wait_for_in_flight(db)
    assert sum(slept) == video_jobs.IN_FLIGHT_WAIT_SECONDS  # nothing newly finished: the whole wait


def test_the_wait_counts_slow_status_reads_too(monkeypatch):
    from app.services import video_jobs

    clock = {"t": 1000.0}

    def sleep(s):
        clock["t"] += s

    def slow(db, known=frozenset()):
        clock["t"] += 60  # each status read takes a minute
        return set(), set()

    monkeypatch.setattr(video_jobs, "time", type("T", (), {"sleep": staticmethod(sleep),
                                                          "time": staticmethod(lambda: clock["t"])}))
    monkeypatch.setattr(video_jobs, "_finished_at_openrouter", slow)
    video_jobs._wait_for_in_flight(None)
    assert clock["t"] - 1000.0 < video_jobs.IN_FLIGHT_WAIT_SECONDS + 60 + video_jobs.IN_FLIGHT_POLL_SECONDS + 1


def test_a_talking_head_waits_for_credit_then_is_sent(auth_client, monkeypatch):
    from app.providers import mock_avatar
    from app.services import video_jobs

    from .test_refusal_fallbacks import _lipsync_on, _shots_and_jobs
    from .test_review_fixes import _talking_project

    real = mock_avatar.MockAvatarProvider.submit_avatar
    calls: list[int] = []

    def once(self, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise _in_flight_error()
        return real(self, **kw)

    waits: list[int] = []
    monkeypatch.setattr(video_jobs, "_wait_for_in_flight", lambda db, wanted=None: waits.append(1))
    monkeypatch.setattr(mock_avatar.MockAvatarProvider, "submit_avatar", once)
    _lipsync_on(auth_client)
    pid = _talking_project(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    th, video, (status, error) = _shots_and_jobs(pid)
    assert waits == [1] and len(calls) == 2 and video == 0
    assert status == "completed", error
    assert th[0][1] == "lipsync" and "Waiting for OpenRouter credit" not in (th[0][2] or "")


def test_a_render_cancelled_while_a_clip_waits_sends_nothing_more(auth_client, live_video, monkeypatch):  # noqa: F811
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    pid = _planned(auth_client)
    monkeypatch.setattr(video_jobs, "time", type("T", (), {"sleep": staticmethod(lambda s: None),
                                                          "time": staticmethod(time.time)}))

    def cancel_then_nothing(db, known=frozenset()):
        with SessionLocal() as probe:
            probe.query(models.Render).filter_by(project_id=pid).update({"status": "cancelled"})
            probe.commit()
        return set(), set()

    monkeypatch.setattr(video_jobs, "_finished_at_openrouter", cancel_then_nothing)
    sent = {"n": 0}

    def submit(request):
        sent["n"] += 1
        return SEEN[0][0]  # always the in-flight 402

    live_video.post(f"{OR}/videos").mock(side_effect=submit)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    assert sent["n"] == 1  # the first clip's 402 only: no resend, no other clip
    jobs = _jobs(project_id=pid)
    assert jobs and all(j[3] == "failed" for j in jobs)


def test_a_render_waits_for_credit_once_in_all(auth_client, live_video, monkeypatch):  # noqa: F811
    from app.services import video_jobs

    waits: list[int] = []
    monkeypatch.setattr(video_jobs, "_wait_for_in_flight", lambda db, wanted=None: waits.append(1))
    live_video.post(f"{OR}/videos").mock(return_value=SEEN[0][0])  # every clip meets the in-flight limit
    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    assert waits == [1]


def test_hook_lab_and_studio_clips_check_they_are_still_wanted(auth_client):
    from app import models
    from app.db import SessionLocal
    from app.services import hook_lab, pipeline

    from .test_hook_lab import _base, _create

    pid, base_id = _base(auth_client)
    made = _create(auth_client, pid, base_id, [{"hook_text": "Why stop now?", "style": "question"}])
    vid = made["variants"][0]["id"]
    with SessionLocal() as db:
        v = db.get(models.HookVariant, vid)
        v.status = "making"
        db.commit()
        wanted = hook_lab._variant_wanted(pid, vid, base_id)
        assert wanted() is True
        v.status = "cancelled"
        db.commit()
        assert wanted() is False
        job = models.AssetGenerationJob(owner_kind="ingredient", owner_id=1, output_kind="video_clip", prompt="p",
                                        status="submitted")
        db.add(job)
        db.commit()
        studio = pipeline._studio_wanted(job.id)
        assert studio() is True
        job.status = "cancelled"
        db.commit()
        assert studio() is False


def test_a_late_check_that_never_read_the_job_says_so(auth_client, live_video):  # noqa: F811
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    pid, route = _timed_out(auth_client, live_video)
    route.mock(return_value=httpx.Response(403, json={"error": {"code": 403, "message": "nope"}}))
    assert set(_late_now(pid)) == {"waiting"}
    with SessionLocal() as db:
        for j in db.query(models.VideoJob).filter_by(project_id=pid):
            j.context_json = {**j.context_json, "late_until": (video_jobs._now() - timedelta(minutes=1)).isoformat()}
        db.commit()
    assert set(_late_now(pid)) == {"unread"}
    with SessionLocal() as db:
        assert all("couldn't be read again" in j.error and "may have billed" in j.error
                   for j in db.query(models.VideoJob).filter_by(project_id=pid))


def test_a_refused_retry_keeps_the_failed_shots_as_they_were(auth_client, broke):
    from app import models
    from app.db import SessionLocal

    pid = _planned(auth_client)
    with SessionLocal() as db:
        shot = next(s for s in db.get(models.VideoProject, pid).shots if s.shot_type != "end_card")
        shot.status, shot.error = "failed", "The video model failed to make the clip."
        db.commit()
        sid = shot.id
    broke()
    _refused_for_credit(auth_client.post(f"/api/projects/{pid}/retry"))
    with SessionLocal() as db:
        shot = db.get(models.VideoShot, sid)
        assert shot.status == "failed" and shot.error == "The video model failed to make the clip."


def test_a_failed_submit_is_parked(auth_client):
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    def start(_cb):
        raise RuntimeError("boom")

    with SessionLocal() as db:
        with pytest.raises(RuntimeError):
            video_jobs.submit(db, purpose="studio", ref_id=1, project_id=None, start=start)
        job = db.query(models.VideoJob).order_by(models.VideoJob.id.desc()).first()
        assert job.status == "failed" and job.next_check_at == job.completed_at


def test_a_list_error_is_never_stored_as_its_repr():
    from app.providers import openrouter_errors as errors

    kind, msg = errors.job_failure("failed", ["upstream", "crashed"])
    assert kind == "failed" and msg.endswith("upstream crashed") and "[" not in msg


def test_a_refusal_word_in_a_key_is_not_a_refusal_and_the_raw_body_is_never_kept():
    from app.providers import openrouter_errors as errors

    resp = httpx.Response(400, json={"error": {"message": "duration not supported"}, "metadata": {"nsfw": False}},
                          request=httpx.Request("POST", f"{OR}/videos"))
    e = errors.from_response(resp)
    assert e.kind == "param" and "{" not in str(e)


def test_a_job_seen_finished_first_never_ends_the_wait_however_many_run(monkeypatch):
    """13 running jobs: the 11th to 13th are first read in a later round,
    already finished. Only a job seen running, then finished, ends it."""
    from app.services import video_jobs

    slept: list[float] = []
    monkeypatch.setattr(video_jobs, "time", type("T", (), {"sleep": staticmethod(slept.append),
                                                          "time": staticmethod(time.time)}))
    # Job 1 (in the first read) and 11 to 13 (first read later) had already finished.
    states = {1: "finished"} | {i: "running" for i in range(2, 11)} | {i: "finished" for i in range(11, 14)}

    def read(db, known=frozenset()):
        ids = [i for i in sorted(states) if i not in known][:10]
        return ({i for i in ids if states[i] == "finished"}, {i for i in ids if states[i] == "running"})

    monkeypatch.setattr(video_jobs, "_finished_at_openrouter", read)
    video_jobs._wait_for_in_flight(None)
    assert sum(slept) == video_jobs.IN_FLIGHT_WAIT_SECONDS


def test_a_hook_lab_make_stops_at_a_credit_error(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.providers import openrouter_errors as errors
    from app.services import hook_lab

    from .test_hook_lab import _base, _create

    pid, base_id = _base(auth_client)
    made = _create(auth_client, pid, base_id, [{"hook_text": "Why stop now?", "style": "question"},
                                                {"hook_text": "Stop. Read this.", "style": "bold_claim"}])
    ids = [v["id"] for v in made["variants"]]
    tried: list[int] = []

    def make_one(db, variant):
        tried.append(variant.id)
        resp = SEEN[2][0]
        resp.request = httpx.Request("POST", f"{OR}/videos")
        raise errors.from_response(resp)

    monkeypatch.setattr(hook_lab, "_make_one", make_one)
    with SessionLocal() as db:
        for vid in ids:
            db.get(models.HookVariant, vid).status = "making"
        db.commit()
        hook_lab.make_variants(db, pid, ids)
        statuses = [db.get(models.HookVariant, vid).status for vid in ids]
    assert tried == ids[:1] and statuses == ["failed", "failed"]


def test_stopping_one_opening_while_it_waits_does_not_stop_the_others(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.services import hook_lab, pipeline

    from .test_hook_lab import _base, _create

    pid, base_id = _base(auth_client)
    made = _create(auth_client, pid, base_id, [{"hook_text": "Why stop now?", "style": "question"},
                                                {"hook_text": "Stop. Read this.", "style": "bold_claim"}])
    ids = [v["id"] for v in made["variants"]]
    tried: list[int] = []

    def make_one(db, variant):
        tried.append(variant.id)
        if variant.id == ids[0]:
            # Stopped during its wait for credit: raised from the in-flight 402.
            raise pipeline.RenderCancelled("cancelled while waiting for OpenRouter credit") from _in_flight_error()

    monkeypatch.setattr(hook_lab, "_make_one", make_one)
    with SessionLocal() as db:
        for vid in ids:
            db.get(models.HookVariant, vid).status = "making"
        db.commit()
        hook_lab.make_variants(db, pid, ids)
        second = db.get(models.HookVariant, ids[1])
    assert tried == ids and "credit" not in (second.error or "")


def test_a_retry_refused_by_a_switched_off_provider_keeps_the_failed_shots(auth_client, monkeypatch):
    from app import models
    from app.api import generation
    from app.db import SessionLocal
    from app.services import provider_keys

    pid = _planned(auth_client)
    with SessionLocal() as db:
        shot = next(s for s in db.get(models.VideoProject, pid).shots if s.shot_type != "end_card")
        shot.status, shot.error = "failed", "The video model failed to make the clip."
        db.commit()
        sid = shot.id

    def off(db, project, **kw):
        raise provider_keys.ProviderUnavailable("openrouter", kind="video")

    monkeypatch.setattr(generation.provider_gate, "require_project", off)
    r = auth_client.post(f"/api/projects/{pid}/retry")
    assert r.status_code == 409, r.text
    with SessionLocal() as db:
        shot = db.get(models.VideoShot, sid)
        assert shot.status == "failed" and shot.error == "The video model failed to make the clip."


def test_an_echoed_prompt_is_not_a_refusal():
    from app.providers import openrouter_errors as errors

    kind, _ = errors.job_failure("failed", {"message": "upstream crashed",
                                            "request": {"prompt": "no nsfw content please"}})
    assert kind == "failed"
