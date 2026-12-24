"""A clip the provider finished is paid for: when it can't be downloaded or
saved it is fetched again, for hours, and nothing else is bought in its place."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.providers.base import JobStatus, SubmittedJob
from app.providers.openrouter_errors import OpenRouterError
from app.providers.sogni import SogniError


class Provider:
    """Finished at once; `downloads` and `polls` say what each try brings
    (an exception, bytes or a status); the last one repeats."""

    def __init__(self, downloads, polls=(JobStatus(state="succeeded", cost=4.5, result_url="https://x.test/v"),)):
        self.downloads, self.polls, self.fetched, self.polled = list(downloads), list(polls), 0, 0

    def _next(self, what):
        got = what.pop(0) if len(what) > 1 else what[0]
        if isinstance(got, Exception):
            raise got
        return got

    def poll(self, submitted):
        self.polled += 1
        return self._next(self.polls)

    def download(self, submitted, result_url=None):
        self.fetched += 1
        return self._next(self.downloads)


@pytest.fixture()
def world(auth_client, monkeypatch):
    """A clock, a provider to set, and what the job told its owner."""
    from app.db import SessionLocal
    from app.services import video_jobs

    class World:
        now = video_jobs._now()
        provider = Provider([b"clip"])
        told: list = []

        def job(self, **kw):
            from app import models

            values = dict(purpose="studio", ref_id=0, provider="openrouter", model="m", provider_job_id="j",
                          status="running", context_json={"duration": 5}, next_check_at=self.now,
                          deadline_at=self.now + timedelta(minutes=45), callback_token="t")
            job = models.VideoJob(**{**values, **kw})
            self.db.add(job)
            self.db.commit()
            return job

        def run(self, job, *, hours):
            """The sweeper, for `hours` or until the job is done."""
            end = self.now + timedelta(hours=hours)
            while self.now <= end and job.status not in video_jobs.TERMINAL:
                if job.next_check_at <= self.now:
                    video_jobs.check(self.db, job.id)
                    self.db.refresh(job)
                self.now += timedelta(seconds=15)
            return job.status

        def spent(self, job):
            from app import models

            return [e.cost_usd for e in self.db.query(models.SpendEntry).filter_by(ref=f"video_job:{job.id}")]

    w = World()
    w.db, w.told = SessionLocal(), []
    monkeypatch.setattr(video_jobs, "_now", lambda: w.now)
    monkeypatch.setattr(video_jobs, "provider_for", lambda job: w.provider)
    monkeypatch.setattr(video_jobs, "_submitted",
                        lambda job: SubmittedJob(provider=job.provider, model="m", job_id="j"))
    monkeypatch.setattr(video_jobs, "dispatch_completed", lambda db, job: w.told.append("ready"))
    monkeypatch.setattr(video_jobs, "dispatch_failed", lambda db, job: w.told.append("failed"))
    yield w
    w.db.close()


DROPPED = httpx.ConnectError("connection reset")


@pytest.mark.parametrize("trouble", [[DROPPED], [DROPPED] * 5, [b""], [RuntimeError("HTTP 503"), b"", DROPPED]])
def test_a_clip_that_didnt_download_arrives_later_and_is_counted_once(world, trouble):
    world.provider = Provider([*trouble, b"clip"])
    job = world.job()
    assert world.run(job, hours=2) == "completed"
    assert world.told == ["ready"], "never reported failed on the way"
    assert Path(job.result_path).read_bytes() == b"clip"
    assert world.provider.fetched == len(trouble) + 1
    assert world.spent(job) == [4.5] and job.cost_usd == 4.5


def test_the_first_new_try_is_soon_and_later_ones_are_rare(world):
    world.provider = Provider([DROPPED])
    job, gaps = world.job(), []
    for _ in range(10):
        world.now = job.next_check_at
        from app.services import video_jobs

        video_jobs.check(world.db, job.id)
        world.db.refresh(job)
        gaps.append((job.next_check_at - world.now).total_seconds())
    assert gaps[:3] == [15, 30, 60] and gaps[-1] == 900 == max(gaps)


def test_the_spend_is_recorded_at_the_first_failure_not_when_it_arrives(world):
    from app.services import video_jobs

    world.provider = Provider([DROPPED])
    job = world.job()
    assert video_jobs.check(world.db, job.id) == "fetching again"
    assert world.spent(job) == [4.5]


def test_an_interrupted_downloads_estimate_becomes_the_real_cost(world):
    """The worker died while downloading, so what it cost wasn't known yet."""
    from app import models
    from app.services import video_jobs

    job = world.job(status="completing", updated_at=world.now - timedelta(minutes=30))
    assert video_jobs.fail_stuck_completing(world.db) == 0
    entry = world.db.query(models.SpendEntry).filter_by(ref=f"video_job:{job.id}").one()
    assert entry.is_estimate is True
    world.db.refresh(job)
    assert world.run(job, hours=1) == "completed" and world.told == ["ready"]
    world.db.refresh(entry)
    assert world.spent(job) == [4.5] and entry.is_estimate is False


def _slow_first_download(world, monkeypatch, first, second):
    """The first download is still going after ten minutes, so the sweeper
    starts a second one, which gets `second`; then the first ends with
    `first`. Answers the job and what the first worker was told."""
    from app import models
    from app.db import SessionLocal
    from app.services import video_jobs

    job = world.job()
    job_id = job.id

    class Slow(Provider):
        def download(self, submitted, result_url=None):
            world.provider = Provider([second])
            other = SessionLocal()
            try:
                world.now += timedelta(seconds=video_jobs.COMPLETING_STALE_SECONDS + 5)
                video_jobs.fail_stuck_completing(other)
                assert other.get(models.VideoJob, job_id).status == "running"
                world.now += timedelta(seconds=20)
                video_jobs.check(other, job_id)
            finally:
                other.close()
            if isinstance(first, Exception):
                raise first
            return first

    world.provider = Slow([b""])
    said = video_jobs.check(world.db, job_id)
    world.db.refresh(job)
    return job, said


@pytest.mark.parametrize("first", [DROPPED, b"clip"])
def test_a_slow_first_download_never_finishes_the_job_a_second_time(world, monkeypatch, first):
    job, said = _slow_first_download(world, monkeypatch, first, b"clip")
    assert said == "duplicate" and job.status == "completed"
    assert world.told == ["ready"], "its handler may buy the next clip: once per job"
    assert world.spent(job) == [4.5] and Path(job.result_path).read_bytes() == b"clip"
    assert not list(Path(job.result_path).parent.glob(f"vjob_{job.id}.*part*"))


def test_a_slow_download_that_does_arrive_is_used(world, monkeypatch):
    """Else a clip that always takes over ten minutes would never arrive."""
    job, said = _slow_first_download(world, monkeypatch, b"clip", DROPPED)
    assert said == "completed" == job.status and world.told == ["ready"]
    assert Path(job.result_path).read_bytes() == b"clip" and world.spent(job) == [4.5]


def test_a_slow_download_that_fails_leaves_the_second_ones_wait_alone(world, monkeypatch):
    job, said = _slow_first_download(world, monkeypatch, DROPPED, DROPPED)
    assert said == "duplicate" and job.status == "running" and world.told == []
    assert job.context_json["fetch_again"]["tries"] == 2  # the sweeper's and the second worker's


def test_a_finished_clip_that_cant_be_moved_into_place_is_fetched_again(world, monkeypatch):
    from app.services import video_jobs

    def full(a, b):
        raise OSError(28, "No space left on device")

    job = world.job()
    with monkeypatch.context() as m:
        m.setattr(video_jobs.os, "replace", full)
        assert video_jobs.check(world.db, job.id) == "fetching again"
    world.db.refresh(job)
    assert job.status == "running" and not job.result_path and world.told == []
    assert world.run(job, hours=1) == "completed" and world.told == ["ready"]


@pytest.mark.parametrize("then", [JobStatus(state="failed", error="expired", kind="expired"), DROPPED])
def test_a_late_check_that_loses_the_clip_says_it_was_billed(world, then):
    from app.services import video_jobs

    ready = JobStatus(state="succeeded", cost=4.5, result_url="https://x.test/v")
    world.provider = Provider([DROPPED], [ready, then])
    job = world.job(status="failed", completed_at=world.now, error="timed out.",
                    context_json={"late_until": (world.now + timedelta(hours=6)).isoformat()})
    assert video_jobs.late_check(world.db, job.id) == "waiting"
    world.now += timedelta(hours=7)
    assert video_jobs.late_check(world.db, job.id) == "finished"
    world.db.refresh(job)
    assert "billed it (recorded)" in job.error and "nothing was recorded" not in job.error


def test_the_message_shows_no_link_to_the_clip(world):
    world.provider = Provider([RuntimeError("403 for url 'https://x.test/v?signature=abc'")])
    job = world.job()
    assert world.run(job, hours=8) == "failed"
    assert "signature" not in job.error and "x.test" not in job.error


def test_the_deadline_for_making_it_doesnt_end_fetching_it(world):
    """Finished just before the deadline; then the provider doesn't answer for an hour."""
    ready = JobStatus(state="succeeded", cost=4.5, result_url="https://x.test/v")
    world.provider = Provider([DROPPED, b"clip"], [ready, *[DROPPED] * 6, JobStatus(state="running"), ready])
    job = world.job(deadline_at=world.now + timedelta(seconds=1))
    assert world.run(job, hours=2) == "completed" and world.told == ["ready"]


def test_a_key_or_credit_problem_meanwhile_doesnt_lose_it(world):
    ready = JobStatus(state="succeeded", cost=4.5, result_url="https://x.test/v")
    refused = OpenRouterError("no credit", kind="credit", status_code=402)
    assert not refused.transient
    world.provider = Provider([DROPPED, b"clip"], [ready, refused, refused, ready])
    job = world.job()
    assert world.run(job, hours=2) == "completed" and world.told == ["ready"]


@pytest.mark.parametrize("gone", [JobStatus(state="failed", error="expired", kind="expired"),
                                  OpenRouterError("no such job", kind="unknown", status_code=404),
                                  SogniError("no such workflow", status=404)])
def test_a_clip_the_provider_no_longer_has_is_given_up_at_once(world, gone):
    ready = JobStatus(state="succeeded", cost=4.5, result_url="https://x.test/v")
    world.provider = Provider([DROPPED], [ready, gone])
    job, began = world.job(), world.now
    assert world.run(job, hours=2) == "failed" and world.now - began < timedelta(minutes=2)
    assert "no longer has it" in job.error and world.spent(job) == [4.5]


def test_it_is_given_up_after_six_hours_and_says_what_a_new_one_costs(world):
    world.provider = Provider([DROPPED])
    job, began = world.job(), world.now
    assert world.run(job, hours=8) == "failed"
    assert timedelta(hours=6) <= world.now - began < timedelta(hours=6, minutes=20)
    assert world.told == ["failed"] and world.spent(job) == [4.5]
    assert "paid for, but it couldn't be downloaded for 6 hours" in job.error and "paid for again" in job.error
    assert world.provider.fetched < 40


def test_a_full_disk_leaves_no_half_file(world, monkeypatch, tmp_path):
    from app.services import video_jobs

    def full(self, data):
        self.touch()
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(Path, "write_bytes", full)
        with pytest.raises(OSError):
            video_jobs._save(tmp_path / "clip.mp4", b"clip")
    assert not list(tmp_path.glob("clip*"))


def test_a_late_check_fetches_again_too(world):
    from app.services import video_jobs

    world.provider = Provider([DROPPED, b"clip"])
    job = world.job(status="failed", completed_at=world.now, error="timed out.",
                    context_json={"late_until": (world.now + timedelta(hours=6)).isoformat()})
    assert video_jobs.late_check(world.db, job.id) == "waiting"
    world.db.refresh(job)
    assert job.next_check_at > world.now and not job.result_path
    world.now = job.next_check_at
    assert video_jobs.late_check(world.db, job.id) == "finished"
    assert Path(job.result_path).read_bytes() == b"clip" and world.spent(job) == [4.5]


def test_the_studio_says_so_while_it_waits_and_not_afterwards(world):
    from app import models
    from app.services import video_jobs

    tile = models.AssetGenerationJob(owner_kind="none", owner_id=0, status="polling", output_kind="video_clip", prompt="x")
    world.db.add(tile)
    world.db.commit()
    world.provider = Provider([DROPPED, b"clip"])
    job = world.job(ref_id=tile.id)
    video_jobs.check(world.db, job.id)
    world.db.refresh(tile)
    assert tile.status == "polling" and tile.error == video_jobs.FETCHING_AGAIN
    world.run(job, hours=1)
    world.db.refresh(tile)
    assert tile.error == ""


def test_a_lip_sync_that_couldnt_be_downloaded_isnt_replaced_by_a_bought_clip(world, monkeypatch):
    from app import models
    from app.services import pipeline, video_jobs

    project = models.VideoProject(title="t", status="generating")
    world.db.add(project)
    world.db.flush()
    shot = models.VideoShot(project_id=project.id, shot_order=1, shot_type="talking_head", status="polling")
    world.db.add(shot)
    world.db.commit()
    bought = []
    monkeypatch.setattr(pipeline, "submit_shot_clip", lambda *a, **k: bought.append(a))
    monkeypatch.setattr(pipeline, "_after_shot", lambda db, job: None)
    monkeypatch.setattr(video_jobs, "dispatch_failed", pipeline.on_shot_clip_failed)
    world.provider = Provider([DROPPED])
    job = world.job(purpose="avatar", ref_id=shot.id, project_id=project.id)
    assert world.run(job, hours=8) == "failed" and not bought
    world.db.refresh(shot)
    assert shot.status == "failed" and "paid for again" in shot.error


def test_the_monthly_cap_doesnt_count_it_twice(world, monkeypatch):
    from app.providers import runware
    from app.services import spend

    monkeypatch.setattr(spend, "get_budget", lambda db: {"hard_stop": True, "monthly_usd": 1.0})
    monkeypatch.setattr(runware, "get_settings", lambda: type("S", (), {"mock_providers": False})())
    monkeypatch.setattr(runware, "video_cost_usd", lambda *a, **k: 0.6)
    monkeypatch.setattr(spend, "month_total", lambda db: 0.6)
    job = world.job(provider="runware")
    assert runware._over_with_in_flight(world.db)
    job.context_json = {**job.context_json, "fetch_again": {"since": world.now.isoformat(), "tries": 1}}
    world.db.commit()
    assert runware._over_with_in_flight(world.db) is None


# ---------- pictures ----------


def _status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://x.test/p")
    return httpx.HTTPStatusError(str(code), request=request, response=httpx.Response(code, request=request))


def test_a_paid_picture_is_tried_again_a_few_times(monkeypatch):
    from app.providers import fetch

    waits: list = []
    monkeypatch.setattr(fetch, "_sleep", waits.append)
    results = [DROPPED, _status_error(503), b"picture"]

    def download(url):
        got = results.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    assert fetch.paid_result(download, "https://x.test/p") == b"picture" and waits == [2.0, 4.0]


@pytest.mark.parametrize("error, tries", [(DROPPED, 4), (_status_error(403), 1), (ValueError("bad"), 1)])
def test_a_picture_that_cant_come_is_given_up(monkeypatch, error, tries):
    from app.providers import fetch

    monkeypatch.setattr(fetch, "_sleep", lambda s: None)
    asked = []

    def download(url):
        asked.append(url)
        raise error

    with pytest.raises(type(error)):
        fetch.paid_result(download, "https://x.test/p")
    assert len(asked) == tries
