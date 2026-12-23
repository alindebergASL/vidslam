"""D6: whole-video renders run on their own serial worker, readiness needs a
worker on every queue, a render needs room on the disk, and a shot re-roll
can't cut in on the compose that still needs its clip."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_ambient import SHORT
from .test_cancel_render import _planned
from .test_video_webhooks import _hook, _jobs, _status, live_video  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


class FakeQueue:
    def __init__(self, name):
        self.name, self.jobs = name, []

    def enqueue(self, func, *args, **kw):
        self.jobs.append((func.__name__, args))
        return SimpleNamespace(id=f"{self.name}-{len(self.jobs)}")


@pytest.fixture
def queues(monkeypatch):
    from app.workers import queue

    made = {"default": FakeQueue("default")}
    monkeypatch.setattr(queue, "_try_redis_queue", lambda: made["default"])
    monkeypatch.setattr(queue, "_try_low_queue", lambda name: made.setdefault(name, FakeQueue(name)))
    return made


# ---------- routing ----------


def test_every_render_job_exists_and_goes_on_the_render_queue(queues):
    from app.workers import jobs, queue

    for name in queue.RENDER_JOBS:
        assert queue.enqueue(getattr(jobs, name), 1).startswith("render-")
    assert {n for n, _ in queues["render"].jobs} == set(queue.RENDER_JOBS)
    assert queues["default"].jobs == []


@pytest.mark.parametrize("name", ["generate_video_job", "check_video_job", "complete_video_job", "fail_video_job",
                                  "late_check_video_job", "generate_ambient_loop_job", "ambient_batch_job",
                                  "regenerate_shot_job", "make_hook_variants_job", "story_render_job"])
def test_generation_and_checks_stay_on_default(queues, name):
    from app.workers import jobs, queue

    assert queue.enqueue(getattr(jobs, name), 1).startswith("default-")
    assert "render" not in queues


# ---------- readiness ----------


def _workers(monkeypatch, *lists):
    import rq

    from app.workers import queue

    monkeypatch.setenv("QUEUE_MODE", "required")
    from app import config

    config.get_settings.cache_clear()
    monkeypatch.setattr(queue, "_try_redis_queue", lambda: FakeQueue("default"))
    found = [SimpleNamespace(queue_names=lambda q=q: list(q)) for q in lists]
    monkeypatch.setattr(rq.Worker, "all", staticmethod(lambda connection=None: found))
    return queue.queue_status()


def test_not_ready_with_the_render_worker_dead(monkeypatch):
    st = _workers(monkeypatch, ("default", "director", "inspect"))
    assert st["workers"] == 1 and st["unserved"] == ["render"] and st["ok"] is False


def test_not_ready_with_only_the_render_worker(monkeypatch):
    st = _workers(monkeypatch, ("render",))
    assert st["unserved"] == ["default", "director", "inspect"] and st["ok"] is False


def test_ready_with_every_queue_served(monkeypatch):
    st = _workers(monkeypatch, ("default", "director", "inspect"), ("render",))
    assert st["unserved"] == [] and st["ok"] is True


# ---------- deployment files ----------


def test_the_compose_files_run_a_worker_for_every_queue():
    from app.workers import queue

    base, prod = (ROOT / "docker-compose.yml"), (ROOT / "docker-compose.prod.yml")
    if not base.exists():
        pytest.skip("the image has only backend/")
    commands = re.findall(r"command: rq worker --url \S+ (.+)", base.read_text())
    assert commands == ["default director inspect", "render"]
    assert {q for c in commands for q in c.split()} == set(queue.REQUIRED_QUEUES)
    # Production: the render worker is set up as the worker is.
    blocks = {name: re.search(rf"\n  {name}:\n(.*?)(?=\n  \S|\n\S)", prod.read_text(), re.S).group(1)
              for name in ("worker", "render-worker")}
    for block in blocks.values():
        for part in ("QUEUE_MODE: required", "@postgres:5432/avs", "volumes: !override", "postgres:\n", "mem_limit:"):
            assert part in block
    # A restore must stop everything that writes to the database and media.
    restore = (ROOT / "scripts" / "restore.sh").read_text()
    assert "stop backend worker render-worker frontend" in restore


# ---------- disk space ----------


def _free(monkeypatch, n):
    import shutil

    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(total=n, used=0, free=n))


def _scene(auth_client):
    scene = auth_client.post("/api/ambient", json={"config": SHORT, "generate": True}).json()
    return scene["id"]


def test_a_render_without_room_is_refused_and_claims_nothing(auth_client, monkeypatch):
    sid = _scene(auth_client)
    before = auth_client.get(f"/api/ambient/{sid}").json()["status"]
    _free(monkeypatch, 1_000_000_000)
    r = auth_client.post(f"/api/ambient/{sid}/render?accept_seam=true")
    assert r.status_code == 409
    said = r.json()["detail"]
    assert "Not enough disk space to render: about 1.3 GB is needed and 1.0 GB is free." in said
    assert "Delete scenes, projects or stories" in said
    after = auth_client.get(f"/api/ambient/{sid}").json()
    assert after["status"] == before and after["latest_render"] is None


def test_the_worker_asks_again_before_any_work(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.services import ambient

    sid = _scene(auth_client)
    _free(monkeypatch, 1_000_000_000)
    monkeypatch.setattr(ambient, "compose_ambient", lambda *_: pytest.fail("composed without room"))
    with SessionLocal() as db:
        with pytest.raises(ambient.NoRenderSpace):
            ambient.render_scene(db, sid, accept_seam=True)
        render = db.query(models.Render).filter_by(project_id=sid).one()
        assert render.status == "failed" and "Not enough disk space" in render.error
        assert db.get(models.VideoProject, sid).status == "failed"


def test_the_room_needed_follows_length_resolution_and_the_last_render(auth_client, tmp_path):
    from app import models
    from app.db import SessionLocal
    from app.services import ambient

    sid = _scene(auth_client)
    with SessionLocal() as db:
        project = db.get(models.VideoProject, sid)
        project.target_duration_seconds = 3600
        assert ambient.expected_render_bytes(db, project) == 4_500_000_000
        project.ambient_config_json = {**project.ambient_config_json, "output_resolution": "4k"}
        assert ambient.expected_render_bytes(db, project) == 13_500_000_000
        # A finished 20 s render of 10 MB at this resolution: 0.5 MB/s.
        final = tmp_path / "r.mp4"
        final.write_bytes(b"\0" * 10_000_000)
        r = models.Render(project_id=sid, status="completed", final_video_path=str(final),
                          render_log="ambient: clips=1 unit=4.00s total=20s res=4k overlays=none\nmore")
        db.add(r)
        db.flush()
        assert ambient.expected_render_bytes(db, project) == 1_800_000_000
        # One at another resolution says nothing about this one.
        r.render_log = r.render_log.replace("res=4k", "res=1080p")
        db.flush()
        assert ambient.expected_render_bytes(db, project) == 13_500_000_000


# ---------- a re-roll next to a compose ----------


def _state(pid, project_status, *render_statuses):
    from app import models
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.get(models.VideoProject, pid).status = project_status
        db.query(models.Render).filter_by(project_id=pid).delete()
        for st in render_statuses:
            db.add(models.Render(project_id=pid, status=st))
        db.commit()
        return next(s.id for s in db.get(models.VideoProject, pid).shots if s.shot_type != "end_card")


@pytest.mark.parametrize("project_status, renders, refused", [
    ("generating", ["rendering"], True),               # composing, or waiting for the render worker
    ("generating", ["completed"], True),               # a recompose waiting: it has no render row yet
    ("generating", ["generating_shots"], False),       # its shots are still being made
    ("completed", ["completed"], False),
])
def test_a_reroll_is_refused_while_the_video_is_put_together(auth_client, monkeypatch, project_status, renders,
                                                             refused):
    from app.api import generation

    queued: list = []
    pid = _planned(auth_client)
    shot = _state(pid, project_status, *renders)
    monkeypatch.setattr(generation, "enqueue", lambda f, *a, **k: queued.append(f.__name__) or "q1")
    one = auth_client.post(f"/api/projects/{pid}/shots/{shot}/regenerate")
    many = auth_client.post(f"/api/projects/{pid}/shots/regenerate-bulk", json={"shot_ids": [shot]})
    if refused:
        assert one.status_code == many.status_code == 409 and queued == []
        assert "being put together" in one.json()["detail"]
    else:
        assert one.status_code == many.status_code == 202
        assert queued == ["regenerate_shot_job", "regenerate_shots_bulk_job"]


@pytest.mark.parametrize("pending, ends", [(1, "regenerating"), (0, "completed")])
def test_a_finishing_compose_waits_for_a_reroll_only_while_its_clip_is_out(auth_client, monkeypatch, pending, ends):
    """With the re-roll's clip still being made, "regenerating" stays: it is
    what makes that clip recompose the video. With none out it is settled."""
    from app import models
    from app.db import SessionLocal
    from app.services import pipeline, video_jobs

    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    real = pipeline._compose

    def compose(db, project, render, *a, **kw):
        with SessionLocal() as other:
            other.get(models.VideoProject, pid).status = "regenerating"
            other.commit()
        return real(db, project, render, *a, **kw)

    monkeypatch.setattr(pipeline, "_compose", compose)
    monkeypatch.setattr(video_jobs, "pending_for", lambda *a, **kw: pending)
    with SessionLocal() as db:
        assert pipeline.recompose_project(db, pid).status == "completed"
    with SessionLocal() as db:
        assert db.get(models.VideoProject, pid).status == ends


# ---------- #86 follow-up ----------


def test_a_refusal_in_a_text_field_is_read():
    from app.providers import openrouter_errors as errors

    kind, msg = errors.job_failure("failed", {"message": "Video generation failed",
                                              "text": "Rejected by content moderation."})
    assert kind == "refused" and "content moderation" in msg


# ---------- a batch's render waits with its scene claimed ----------


def _batch_scene(auth_client, monkeypatch):
    """A batch scene whose render was queued but hasn't started."""
    from app import models
    from app.db import SessionLocal
    from app.workers import jobs, queue

    held: list = []
    real = queue.enqueue

    def enqueue(func, *args, **kw):
        if func is jobs.render_ambient_job:
            held.append((args, kw))
            return "render-1"
        return real(func, *args, **kw)

    monkeypatch.setattr(queue, "enqueue", enqueue)
    # (Any join will do: these tests are about the claim.)
    r = auth_client.post("/api/ambient/batch", json={
        "presets": ["waterfall"], "config": {**SHORT, "seam_mode": "blend"}, "render": True})
    assert r.status_code == 201, r.text
    sid = r.json()["scene_ids"][0]
    with SessionLocal() as db:
        p = db.get(models.VideoProject, sid)
        return sid, held, (p.status, p.queue_job_id, p.claim_token)


def test_a_waiting_batch_render_holds_its_scene(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.workers import jobs

    sid, held, (status, qid, token) = _batch_scene(auth_client, monkeypatch)
    assert held == [((sid,), {"claim_token": token})] and token.startswith("batch:")
    assert status == "generating" and qid == "render-1"
    # A second Generate can't replace the clips the render is waiting to use.
    assert auth_client.post(f"/api/ambient/{sid}/generate-loop").status_code == 409
    jobs.render_ambient_job(sid, claim_token=token)
    with SessionLocal() as db:
        assert db.get(models.VideoProject, sid).status == "completed"


def test_a_batch_render_cancelled_while_it_waits_does_nothing(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.workers import jobs

    sid, _, (_, _, token) = _batch_scene(auth_client, monkeypatch)
    with SessionLocal() as db:
        db.get(models.VideoProject, sid).status = "cancelled"
        db.commit()
    jobs.render_ambient_job(sid, claim_token=token)
    with SessionLocal() as db:
        assert db.query(models.Render).filter_by(project_id=sid).count() == 0


def test_a_batch_render_still_stops_and_asks_about_the_join(auth_client, monkeypatch):
    from app.services import ambient
    from app.workers import jobs

    sid, _, (_, _, token) = _batch_scene(auth_client, monkeypatch)
    seen: list = []
    monkeypatch.setattr(ambient, "render_scene", lambda db, pid, **kw: seen.append(kw))
    jobs.render_ambient_job(sid, claim_token=token)
    assert seen == [{"accept_seam": False, "batch": True}]


# ---------- host review: nothing stays locked ----------


@pytest.fixture
def compose_later(monkeypatch):
    """Composes wait, as on the render worker: run them with .run()."""
    from app.workers import jobs, queue

    waiting: list = []
    real = queue.enqueue

    def enqueue(func, *args, **kw):
        if func.__name__ in queue.RENDER_JOBS:
            waiting.append((func.__name__, args, kw))
            return f"render-{len(waiting)}"
        return real(func, *args, **kw)

    monkeypatch.setattr(queue, "enqueue", enqueue)

    def run():
        while waiting:
            name, args, kw = waiting.pop(0)
            getattr(jobs, name)(*args, **kw)

    return SimpleNamespace(waiting=waiting, run=run)


def _project_status(pid):
    from app import models
    from app.db import SessionLocal

    with SessionLocal() as db:
        return db.get(models.VideoProject, pid).status


@pytest.mark.parametrize("bulk", [False, True])
def test_a_reroll_that_lands_before_the_last_shot_leaves_nothing_locked(auth_client, live_video, compose_later,  # noqa: F811
                                                                        bulk):
    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    first, *rest = _jobs(project_id=pid)
    assert rest, "needs two shots"
    _hook(auth_client, first[1], first[2])
    with_clip = next(s["id"] for s in _status(auth_client, pid)["shots"] if s["status"] == "completed")
    if bulk:
        r = auth_client.post(f"/api/projects/{pid}/shots/regenerate-bulk", json={"shot_ids": [with_clip]})
    else:
        r = auth_client.post(f"/api/projects/{pid}/shots/{with_clip}/regenerate")
    assert r.status_code == 202, r.text
    assert _project_status(pid) == "regenerating"
    again = _jobs(project_id=pid)[-1]
    _hook(auth_client, again[1], again[2])  # the new clip, with an original still out
    for job in rest:
        _hook(auth_client, job[1], job[2])
    assert [n for n, *_ in compose_later.waiting] == ["compose_render_job"]
    compose_later.run()
    # That compose used the new clip: done, and not composed a second time.
    assert _project_status(pid) == "completed" and compose_later.waiting == []


def test_a_clip_that_lands_during_the_compose_is_composed_next(auth_client, monkeypatch, compose_later):
    from app import models
    from app.db import SessionLocal
    from app.services import pipeline

    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    real = pipeline._compose

    def compose(db, project, render, clips, *a, **kw):
        out = real(db, project, render, clips, *a, **kw)
        if not getattr(compose, "done", False):
            compose.done = True
            with SessionLocal() as other:  # a re-roll came and went meanwhile
                p = other.get(models.VideoProject, pid)
                shot = next(s for s in p.shots if s.id == clips[0].shot_id)
                new = Path(shot.clip_path).with_name("rerolled.mp4")
                new.write_bytes(Path(shot.clip_path).read_bytes())
                shot.clip_path, p.status = str(new), "regenerating"
                other.commit()
        return out

    monkeypatch.setattr(pipeline, "_compose", compose)
    name, args, kw = compose_later.waiting.pop(0)
    from app.workers import jobs

    getattr(jobs, name)(*args, **kw)
    assert [n for n, *_ in compose_later.waiting] == ["recompose_after_regen_job"]
    compose_later.run()
    assert _project_status(pid) == "completed"


@pytest.mark.parametrize("status, minutes, freed", [("regenerating", 5, True), ("regenerating", 0, False),
                                                    ("submitting", 5, False), ("submitting", 300, True)])
def test_the_sweeper_frees_a_stranded_reroll(auth_client, status, minutes, freed):
    from datetime import datetime, timedelta

    from app.db import SessionLocal
    from app.services import sweepers

    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    from app import models

    with SessionLocal() as db:
        db.query(models.VideoProject).filter_by(id=pid).update(
            {"status": status, "updated_at": datetime.utcnow() - timedelta(minutes=minutes)})
        db.commit()
        sweepers.sweep_renders(db)
    assert _project_status(pid) == ("completed" if freed else status)


def test_a_reroll_that_cannot_be_sent_frees_the_project(auth_client, monkeypatch):
    from app.db import SessionLocal
    from app.services import pipeline

    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    shot = next(s["id"] for s in _status(auth_client, pid)["shots"])

    def refuse(*a, **kw):
        raise RuntimeError("no")

    monkeypatch.setattr(pipeline, "_submit_regen", refuse)
    with SessionLocal() as db, pytest.raises(RuntimeError):
        pipeline.regenerate_shot(db, pid, shot)
    assert _project_status(pid) == "completed"


def test_a_cancelled_compose_leaves_a_retrys_claim_alone(auth_client, compose_later):
    pid = _planned(auth_client)
    auth_client.post(f"/api/projects/{pid}/generate-video?force=true")
    assert auth_client.post(f"/api/projects/{pid}/cancel").json()["status"] == "cancelled"
    r = auth_client.post(f"/api/projects/{pid}/retry")
    assert r.status_code == 202, r.text
    compose_later.run()  # the cancelled compose first, then the retry's own work
    assert _project_status(pid) == "completed"


# ---------- host review: leftovers and memory ----------


@pytest.mark.parametrize("cancelled", [False, True])
def test_a_stopped_ambient_render_leaves_no_partial_video(auth_client, monkeypatch, cancelled):
    from app.db import SessionLocal
    from app.services import ambient, storage
    from app.services.renderer import RenderStopped

    sid = _scene(auth_client)
    folder = storage.render_subdir(sid)

    def compose(inputs):
        for name in ("final.mp4", "final_level.mp4", "ambient_unit.mp4"):
            (inputs.out_dir / name).write_bytes(b"x" * 1000)
        raise RenderStopped("cancelled") if cancelled else RuntimeError("no")

    monkeypatch.setattr(ambient, "compose_ambient", compose)
    loop = {p.name for p in folder.iterdir()} - {"final.mp4", "final_level.mp4", "ambient_unit.mp4"}
    with SessionLocal() as db:
        if cancelled:
            ambient.render_scene(db, sid, accept_seam=True)
        else:
            with pytest.raises(RuntimeError):
                ambient.render_scene(db, sid, accept_seam=True)
    assert {p.name for p in folder.iterdir()} == loop  # the loop and its beds stay


def test_a_killed_renders_leftover_counts_as_free(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.services import ambient, storage

    sid = _scene(auth_client)
    with SessionLocal() as db:
        project = db.get(models.VideoProject, sid)
        need = max(ambient.RENDER_SPACE_FACTOR * ambient.expected_render_bytes(db, project),
                   ambient.lossless_bytes(project)) + ambient.RENDER_SPACE_SPARE
        _free(monkeypatch, need - 1_000_000)
        with pytest.raises(ambient.NoRenderSpace):
            ambient.require_render_space(db, project)
        (storage.render_subdir(sid) / "final.mp4").write_bytes(b"\0" * 2_000_000)
        ambient.require_render_space(db, project)


def test_the_lossless_copies_are_counted_and_a_timer_keeps_them(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.services import ambient
    from app.services.renderer import clip_length

    sid = _scene(auth_client)
    with SessionLocal() as db:
        project = db.get(models.VideoProject, sid)
        clip = clip_length(ambient._render_clips(project)[0])
        copies = 2 * clip.frames * ambient.LOSSLESS_PICTURE_BYTES[1080]
        assert ambient.lossless_bytes(project) == copies
        video = ambient.RENDER_SPACE_FACTOR * ambient.expected_render_bytes(db, project)
        # Gone before the video is put together: the larger of the two.
        _free(monkeypatch, max(video, copies) + ambient.RENDER_SPACE_SPARE)
        ambient.require_render_space(db, project)
        # A timer is drawn on them: both at once.
        cfg = ambient._config_of(project)
        monkeypatch.setattr(ambient, "_config_of", lambda p: cfg.model_copy(update={"timer": "countdown"}))
        with pytest.raises(ambient.NoRenderSpace):
            ambient.require_render_space(db, project)


def test_a_killed_renders_leftovers_go_before_the_next_one_starts(auth_client, monkeypatch):
    """They're counted as free space, and the next render may not use the
    same names, so they have to be gone."""
    from app.db import SessionLocal
    from app.services import ambient, storage

    sid = _scene(auth_client)
    folder = storage.render_subdir(sid)
    old = ("final.mp4", "ambient_intro.mp4", "ambient_intro_std.mp4", "ambient_trans_0_0_1_90.mp4",
           "ambient_music_unit_retry.mp3")
    for name in old:
        (folder / name).write_bytes(b"x")
    seen = []

    def compose(inputs):
        seen.extend(n for n in old if (inputs.out_dir / n).exists())
        raise RuntimeError("no")

    monkeypatch.setattr(ambient, "compose_ambient", compose)
    with SessionLocal() as db, pytest.raises(RuntimeError, match="no"):
        ambient.render_scene(db, sid, accept_seam=True)
    assert seen == []


def test_the_stored_log_keeps_the_renders_decisions(auth_client, monkeypatch):
    """The grain check's line comes first in a long log; storing only the
    log's end lost it."""
    from app.db import SessionLocal
    from app.services import ambient, renderer

    sid = _scene(auth_client)
    real = renderer._tile_and_mux
    monkeypatch.setattr(renderer, "_tile_and_mux", lambda *a, **k: real(*a, **k) + "\n" + "x" * 20000)
    with SessionLocal() as db:
        render = ambient.render_scene(db, sid, accept_seam=True)
        first, rest = render.render_log.split("\n", 1)
    assert ambient._RENDERED.search(first)
    assert "grain check" in rest


def test_an_ffmpeg_killed_by_the_system_is_said_in_plain_words(tmp_path):
    from app.services import renderer

    cmd = ["sh", "-c", "echo raw ffmpeg text >&2; kill -9 $$"]
    for kw in ({}, {"should_stop": lambda: False}):
        rc, log = renderer._run(cmd, **kw)
        assert rc == -9 and "ran out of memory" in log and "raw ffmpeg text" not in log
    # A watched run takes ffmpeg's own options after the command's name.
    script = tmp_path / "ffmpeg"
    script.write_text("#!/bin/sh\necho raw ffmpeg text >&2; kill -9 $$\n")
    script.chmod(0o755)
    rc, log = renderer._run([str(script)], stall=30.0)
    assert rc == -9 and "ran out of memory" in log
