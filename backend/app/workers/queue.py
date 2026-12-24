from __future__ import annotations

import logging
import queue as queue_mod
import re
import threading
import time
from typing import Callable

from ..config import get_settings

log = logging.getLogger("avs.queue")

# The queues, and what runs them (docker-compose): `worker` drains default,
# director and inspect, in that order; `render-worker` runs render, one job
# at a time. QUEUE_MODE=required isn't ready until each has a worker.
DEFAULT_QUEUE = "default"
RENDER_QUEUE = "render"      # long, CPU-only compose work: never holds up the rest
DIRECTOR_QUEUE = "director"  # reserved: nothing queues here yet
LOW_QUEUE = "inspect"        # advisory side jobs: listed last, so drained last
REQUIRED_QUEUES = (DEFAULT_QUEUE, DIRECTOR_QUEUE, LOW_QUEUE, RENDER_QUEUE)

# Jobs that put a whole video together (FFmpeg only, no paid call). All of
# them share the one serial render worker, so two composes never overlap:
# not for memory, and not for one project's rows and files.
RENDER_JOBS = frozenset({
    "render_ambient_job",
    "render_story_video_job",
    "compose_render_job",
    "recompose_project_job",
    "recompose_after_regen_job",
    "compose_hook_variant_job",
})


def queue_for(func: Callable) -> str:
    """The queue a job function goes on."""
    return RENDER_QUEUE if getattr(func, "__name__", "") in RENDER_JOBS else DEFAULT_QUEUE


_settings = get_settings()
_queue_singleton = None
_redis_singleton = None


def _try_redis_queue():
    """Return an RQ Queue if Redis is reachable; otherwise None (fallback to inline execution)."""
    global _queue_singleton, _redis_singleton
    if _queue_singleton is not None:
        return _queue_singleton
    try:
        from redis import Redis
        from rq import Queue

        _redis_singleton = Redis.from_url(get_settings().redis_url, socket_connect_timeout=2)
        _redis_singleton.ping()
        _queue_singleton = Queue("default", connection=_redis_singleton)
        return _queue_singleton
    except Exception as e:  # noqa: BLE001
        log.warning("Redis unavailable (%s); jobs will run inline", e)
        return None


class QueueUnavailable(RuntimeError):
    """QUEUE_MODE=required and Redis isn't reachable."""


def queue_status() -> dict:
    """For /readyz: mode, whether Redis answers, how many RQ workers exist,
    and which of REQUIRED_QUEUES have none (`unserved`). Required mode is
    ready only when every queue has a worker: with the render worker dead,
    renders would queue for ever behind a healthy-looking default worker."""
    mode = (get_settings().queue_mode or "auto").lower()
    if mode == "inline":
        return {"mode": mode, "redis": False, "workers": 0, "unserved": [], "ok": True}
    q = _try_redis_queue()
    workers = 0
    served: set[str] = set()
    if q is not None:
        try:
            from rq import Worker

            found = Worker.all(connection=_redis_singleton)
            workers = len(found)
            served = {name for w in found for name in w.queue_names()}
        except Exception:  # noqa: BLE001
            workers, served = 0, set()
    unserved = [name for name in REQUIRED_QUEUES if name not in served]
    ok = True if mode == "auto" else (q is not None and not unserved)
    return {"mode": mode, "redis": q is not None, "workers": workers, "unserved": unserved, "ok": ok}


def enqueue(func: Callable, *args, **kwargs) -> str:
    """Enqueue a function on its RQ queue (queue_for) if Redis is available;
    otherwise run it inline (QUEUE_MODE=auto) or refuse (QUEUE_MODE=required).

    Returns a job identifier (RQ id or "inline:<func_name>").
    """
    s = get_settings()
    mode = (s.queue_mode or "auto").lower()
    q = None if mode == "inline" else _try_redis_queue()
    if q is None and mode == "required":
        # Never fall back to running an hour-long render inside a web worker.
        raise QueueUnavailable("job queue (Redis) unavailable and QUEUE_MODE=required")
    if q is None:
        try:
            func(*args, **kwargs)
        except Exception:
            log.exception("inline job failed: %s", getattr(func, "__name__", str(func)))
        return f"inline:{getattr(func, '__name__', 'job')}"
    name = queue_for(func)
    if name != DEFAULT_QUEUE:
        q = _try_low_queue(name) or q
    job = q.enqueue(func, *args, **kwargs, job_timeout=s.queue_job_timeout_seconds,
                    result_ttl=24 * 3600, failure_ttl=7 * 24 * 3600)
    return job.id


def queue_entry_state(job_id: str) -> str:
    """Whether a job's queue entry can still run it: "alive" (queued,
    started, deferred or scheduled in RQ), "gone" (no RQ id, ran inline,
    finished, failed or expired) or "unknown" (Redis didn't answer)."""
    job_id = (job_id or "").strip()
    if not job_id or ":" in job_id:  # "", "inline:...", "background:..."
        return "gone"
    if (get_settings().queue_mode or "auto").lower() == "inline":
        return "gone"
    if _try_redis_queue() is None:
        return "unknown"
    try:
        from rq.exceptions import NoSuchJobError
        from rq.job import Job

        try:
            job = Job.fetch(job_id, connection=_redis_singleton)
        except NoSuchJobError:
            return "gone"
        status = job.get_status(refresh=False)
    except Exception:  # noqa: BLE001
        return "unknown"
    status = getattr(status, "value", status)
    return "alive" if status in ("queued", "started", "deferred", "scheduled") else "gone"


# ---------- low-priority side jobs (advisory work off the render's path) ----------

_low_queues: dict = {}
_bg_lock = threading.Lock()
_bg_tasks: "queue_mod.Queue | None" = None
_bg_thread: "threading.Thread | None" = None


def _try_low_queue(name: str):
    """The RQ queue `name` (any but "default"), None without Redis."""
    if _try_redis_queue() is None:
        return None
    q = _low_queues.get(name)
    if q is None:
        from rq import Queue

        q = _low_queues[name] = Queue(name, connection=_redis_singleton)
    return q


def _bg_worker() -> None:
    assert _bg_tasks is not None
    while True:
        func, args, kwargs = _bg_tasks.get()
        try:
            func(*args, **kwargs)
        except Exception:  # noqa: BLE001
            log.exception("background job failed: %s", getattr(func, "__name__", str(func)))
        finally:
            _bg_tasks.task_done()


def _run_in_background(func: Callable, *args, **kwargs) -> None:
    """One daemon thread runs side jobs one after another, so the caller
    (the sweeper, a webhook on the event loop) returns at once."""
    global _bg_tasks, _bg_thread
    with _bg_lock:
        if _bg_tasks is None:
            _bg_tasks = queue_mod.Queue()
        if _bg_thread is None or not _bg_thread.is_alive():
            _bg_thread = threading.Thread(target=_bg_worker, name="avs-side-jobs", daemon=True)
            _bg_thread.start()
    _bg_tasks.put((func, args, kwargs))


def wait_background(timeout: float = 30.0) -> bool:
    """Wait until queued side jobs are done (tests, shutdown). True when idle."""
    q = _bg_tasks
    if q is None:
        return True
    deadline = time.monotonic() + timeout
    while q.unfinished_tasks:
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def enqueue_low(func: Callable, *args, queue_name: str = LOW_QUEUE, **kwargs) -> str:
    """Enqueue advisory work that must never delay or block a render: its own
    RQ queue (drained after "default"), or, without Redis, a background daemon
    thread instead of running inline in the caller. QUEUE_MODE=required with
    Redis down: skipped (logged), like any job that can't be queued."""
    s = get_settings()
    mode = (s.queue_mode or "auto").lower()
    q = None if mode == "inline" else _try_low_queue(queue_name)
    if q is None and mode == "required":
        raise QueueUnavailable("job queue (Redis) unavailable and QUEUE_MODE=required")
    if q is None:
        _run_in_background(func, *args, **kwargs)
        return f"background:{getattr(func, '__name__', 'job')}"
    job = q.enqueue(func, *args, **kwargs, job_timeout=s.queue_job_timeout_seconds,
                    result_ttl=24 * 3600, failure_ttl=7 * 24 * 3600)
    return job.id


# ---------- one waiting job per key (checks that mustn't pile up) ----------

_bg_waiting: set[str] = set()
_bg_running: dict[str, int] = {}
_bg_waiting_lock = threading.Lock()
# What RQ (3.x) takes as a custom job id; Job.fetch and enqueue raise
# ValueError for anything else.
_JOB_ID = re.compile(r"[A-Za-z0-9_-]+")


def keyed_job_ids(key: str) -> tuple[str, str]:
    """The RQ job ids enqueue_once uses for `key`: the one that waits, and
    the one that can wait behind it while it runs. Raises ValueError for a
    key RQ wouldn't take."""
    ids = (key, f"{key}-next")
    for job_id in ids:
        if not _JOB_ID.fullmatch(job_id):
            raise ValueError(f"not a job id RQ takes: {job_id!r}")
    return ids


def _run_keyed(key: str, func: Callable, args: tuple, kwargs: dict) -> None:
    with _bg_waiting_lock:
        _bg_waiting.discard(key)  # started: a change from now on needs a run of its own
        _bg_running[key] = _bg_running.get(key, 0) + 1
    try:
        func(*args, **kwargs)
    finally:
        with _bg_waiting_lock:
            left = _bg_running.get(key, 1) - 1
            if left > 0:
                _bg_running[key] = left
            else:
                _bg_running.pop(key, None)


def _keyed_status(job_id: str) -> "str | None":
    """The RQ status of a job id ("queued", "started", "finished", …), None
    when there's no such job."""
    from rq.exceptions import NoSuchJobError
    from rq.job import Job

    try:
        job = Job.fetch(job_id, connection=_redis_singleton)
    except NoSuchJobError:
        return None
    status = job.get_status(refresh=False)
    return str(getattr(status, "value", status) or "")


def _drop_keyed(job_id: str) -> None:
    """Forget a finished (or failed, stopped, cancelled) job so its id can be used again."""
    from rq.exceptions import NoSuchJobError
    from rq.job import Job

    try:
        Job.fetch(job_id, connection=_redis_singleton).delete()
    except NoSuchJobError:
        pass


def enqueue_once(func: Callable, *args, key: str, at_front: bool = False, **kwargs) -> str:
    """Queue `func` on the default queue unless a job for `key` is already
    waiting there: that one runs later and sees whatever the caller just
    committed. A job for `key` that has started may have missed it, so one
    more can wait behind it (ids keyed_job_ids(key): `key` and `key-next`).
    `at_front`: ahead of the jobs already waiting (a short check that
    shouldn't wait behind renders). Never runs in the caller: without Redis
    (QUEUE_MODE=auto, or inline) it runs on the side-job thread, with the
    same rule. QUEUE_MODE=required with Redis down: not queued, ""
    returned (logged). Returns the job id."""
    ids = keyed_job_ids(key)
    s = get_settings()
    mode = (s.queue_mode or "auto").lower()
    q = None if mode == "inline" else _try_redis_queue()
    if q is None:
        if mode == "required":
            log.warning("job queue (Redis) unavailable: %s not queued", key)
            return ""
        with _bg_waiting_lock:
            if key in _bg_waiting:
                return f"background:{key}"
            _bg_waiting.add(key)
        _run_in_background(_run_keyed, key, func, args, kwargs)
        return f"background:{key}"
    for job_id in ids:
        status = _keyed_status(job_id)
        if status in ("queued", "deferred", "scheduled"):
            return job_id  # waiting: it will see this change
        if status == "started":
            continue  # running: it may have read what it checks before this change
        if status is not None:
            _drop_keyed(job_id)
        job = q.enqueue(func, *args, **kwargs, job_id=job_id, job_timeout=s.queue_job_timeout_seconds,
                        result_ttl=3600, failure_ttl=7 * 24 * 3600, at_front=at_front)
        return job.id
    log.info("%s: two runs already under way; not queued again", key)
    return key


def keyed_state(key: str) -> str:
    """Whether a run for `key` (enqueue_once) is waiting or under way:
    "alive", "gone", or "unknown" (Redis didn't answer). Without Redis, the
    side-job thread of this process is asked."""
    mode = (get_settings().queue_mode or "auto").lower()
    if mode == "inline" or _try_redis_queue() is None:
        with _bg_waiting_lock:
            return "alive" if key in _bg_waiting or key in _bg_running else "gone"
    states = [queue_entry_state(job_id) for job_id in keyed_job_ids(key)]
    return "alive" if "alive" in states else ("unknown" if "unknown" in states else "gone")
