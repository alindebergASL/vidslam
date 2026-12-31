from __future__ import annotations

import logging
import shutil
import tempfile
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from .api import api_router
from .config import get_settings
from .db import SessionLocal, init_db
from .middleware import install as install_middleware

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("avs.app")

settings = get_settings()


# Refuse to boot in production-flavored deploys with the dev SESSION_SECRET or
# MVP_PASSWORD still in place. The dev defaults exist so `make dev` works out
# of the box; the moment someone points the app at a non-mock provider or a
# non-localhost public URL, we must require real secrets.
def _check_production_secrets(s) -> list[str]:
    """Pure checker — returns a list of problem messages without raising.
    Split out from the boot path so test_secret_guard.py can exercise every
    branch directly without bouncing through the pytest-skip logic."""
    looks_prod = (
        not s.mock_providers
        or (
            s.public_base_url
            and not s.public_base_url.startswith("http://localhost")
            and not s.public_base_url.startswith("http://127.")
        )
    )
    if not looks_prod:
        return []
    problems: list[str] = []
    if s.session_secret.startswith("dev-session-secret"):
        problems.append("SESSION_SECRET is still the dev default — set a random 32+ char value")
    if len(s.session_secret) < 32:
        problems.append(
            f"SESSION_SECRET is only {len(s.session_secret)} chars — needs ≥32 random bytes"
        )
    if s.mvp_password in {"changeme", "test-pw", "smoke-pw", ""}:
        problems.append(f"MVP_PASSWORD is a known-default ({s.mvp_password!r}) — set a real password")
    return problems


def _enforce_production_secrets(s) -> None:
    """Boot guard: refuse to start when config looks production-flavored but
    dev secrets are still in place. Always skipped under pytest — the
    suite has its own fixture-strength secrets, and the guard itself is
    unit-tested via _check_production_secrets() directly."""
    import os
    import sys

    if "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ:
        return
    problems = _check_production_secrets(s)
    if not problems:
        return
    if os.environ.get("ALLOW_DEV_SECRETS") == "true":
        log.warning("ALLOW_DEV_SECRETS=true — booting with dev secrets in prod-flavored mode")
        return
    msg = (
        "Refusing to boot: production-flavored config (MOCK_PROVIDERS=false or non-localhost "
        "PUBLIC_BASE_URL) detected with dev secrets still in place.\n  - "
        + "\n  - ".join(problems)
        + "\n\nFix in .env (or your secret store) then restart. To intentionally run in this "
        "mode for debugging, set ALLOW_DEV_SECRETS=true."
    )
    raise RuntimeError(msg)


_enforce_production_secrets(settings)

if settings.database_url.startswith("sqlite") and not settings.mock_providers:
    # Real providers on SQLite: works for one person, but every write is
    # serialized across web workers + the RQ worker. See docs/postgres.md.
    log.warning("DATABASE_URL is SQLite with live providers — use Postgres in production (docs/postgres.md)")


def _repair_image_types() -> None:
    """Fix asset records whose image type doesn't match the file (see
    storage.repair_image_types). Never blocks startup."""
    from .db import SessionLocal
    from .services import storage

    db = SessionLocal()
    pictures: set[int] = set()
    try:
        types_fixed, sizes_filled = storage.repair_image_types(db, pictures)
        if types_fixed:
            log.warning("corrected the image type of %d asset(s) to match their files", types_fixed)
        if sizes_filled:
            log.info("recorded the missing size of %d image asset(s)", sizes_filled)
    except Exception as e:  # noqa: BLE001
        log.warning("image type check skipped: %s", e)
    finally:
        db.close()
    if pictures:
        from .services import cast_pictures

        for avatar_id in sorted(pictures):  # now pictures on a card: a ticked character's are checked
            cast_pictures.picture_added(avatar_id)


def _adult_leftovers(db) -> tuple[list[str], list[str]]:
    """What in this database was set up for adult content and is still on:
    the Adult content switch turned on, character ticks that still hold,
    saved model picks that are adult-only, and provider content filters
    switched off. Each named, for the startup warning. Returns (found,
    parts that could not be checked); one failing part never hides the
    others."""
    from . import models
    from .services import content_mode, model_registry, provider_keys

    found: list[str] = []
    skipped: list[str] = []

    def switch() -> None:
        if get_settings().adult_mode:
            found.append("ADULT_MODE is set in the environment (ignored here)")
        row = db.get(models.AppSetting, content_mode.KEY)
        if row and isinstance(row.value, dict) and row.value.get("enabled") is True:
            found.append("the Adult content switch in Settings is on")

    def ticks() -> None:
        prefix = content_mode.ADULT_OK_PREFIX
        rows: dict[int, dict] = {}
        for r in db.query(models.AppSetting).filter(models.AppSetting.key.like(f"{prefix}%")).all():
            tail = r.key[len(prefix):]
            if tail.isdigit() and isinstance(r.value, dict) and r.value.get("enabled") is True:
                rows[int(tail)] = r.value
        held = content_mode._holding(rows)[0] if rows else {}
        if held:
            names = {a.id: a.name for a in db.query(models.Avatar).filter(models.Avatar.id.in_(list(held))).all()}
            found.extend(f"character {names.get(i) or '?'} (id {i}) is ticked for adult content"
                         for i in sorted(held))

    def picks() -> None:
        for kind in model_registry.KINDS:
            rec = db.get(models.AppSetting, f"model.{kind}")
            sel = rec.value.get("model") if rec and isinstance(rec.value, dict) else None
            if sel and model_registry.adult_only(sel, kind):
                found.append(f"the saved {kind} model {sel} is adult-only")

    def filters() -> None:
        for name, opt, label in (("runware", "check_content", "Runware content check"),
                                 ("sogni", "safe_filter", "Sogni safe filter")):
            rec = db.get(models.AppSetting, provider_keys.OPTIONS_PREFIX + name)
            if rec and isinstance(rec.value, dict) and rec.value.get(opt) is False:
                found.append(f"the {label} is saved as off")

    for label, part in (("adult switch", switch), ("character ticks", ticks),
                        ("model picks", picks), ("provider filters", filters)):
        try:
            part()
        except Exception as e:  # noqa: BLE001
            db.rollback()
            skipped.append(f"{label} ({e})")
    return found, skipped


def _warn_adult_leftovers() -> None:
    """On a clean deployment (ADULT_FEATURES=false), warn when the database
    was set up for adult content before (see _adult_leftovers): its
    pictures, videos and prompts stay visible. A clean deployment should
    start from an empty database and data folder. A warning only; never
    blocks startup."""
    try:
        if get_settings().adult_features:
            return
        db = SessionLocal()
        try:
            found, skipped = _adult_leftovers(db)
        finally:
            db.close()
        if found:
            log.warning(
                "ADULT_FEATURES=false, but this database was set up for adult content: %s. "
                "The pictures, videos and prompts made then are still shown. A clean deployment "
                "should start from an empty database and data folder, not a copy of one that "
                "allowed adult content.", "; ".join(found))
        if skipped:
            log.warning("adult content leftover check skipped: %s", "; ".join(skipped))
    except Exception as e:  # noqa: BLE001
        log.warning("adult content leftover check skipped: %s", e)


def _masked_url(url: str) -> str:
    """A database URL fit for a log: its password replaced by ***."""
    try:
        from sqlalchemy.engine import make_url

        return make_url(url).render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001
        return "(unreadable database URL)"


def create_app() -> FastAPI:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info("initializing database at %s", _masked_url(settings.database_url))
        init_db()
        _repair_image_types()
        _warn_adult_leftovers()
        # Keep the model catalog fresh in the background (skipped under
        # pytest so tests never make network calls).
        import sys

        from .services import model_catalog, video_jobs

        under_pytest = "pytest" in sys.modules
        started = False
        if not under_pytest:
            started = model_catalog.start_poller()
            # Safety net for video jobs: polls any job whose webhook hasn't
            # arrived (and is the main path when webhooks can't reach us).
            video_jobs.start_sweeper()
        yield
        if started:
            model_catalog.stop_poller()
        if not under_pytest:
            video_jobs.stop_sweeper()

    app = FastAPI(title="AvatarVideoStudio API", version="0.1.0", lifespan=lifespan)
    # Order matters: Starlette runs middlewares in reverse-add order, so adding
    # RequestId LAST means it's the OUTERMOST wrapper — it sees every response,
    # including ones rewritten by CORS, and its access log captures the final
    # status the client actually receives.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.frontend_origin, "http://localhost:3000"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "X-Duplicate-Of", "X-Needs-Confirm", "Retry-After"],
    )
    install_middleware(app)

    @app.get("/health")
    def health() -> dict:
        # Back-compat alias for the existing /health probe used by smoke +
        # verify scripts. Equivalent to /healthz (process-alive).
        return {"status": "ok", "service": "avatarvideostudio-backend"}

    @app.get("/healthz")
    def healthz() -> dict:
        """Liveness probe: the process is up and serving HTTP. Cheap; should
        only fail if the worker is actually dead. Use this for k8s livenessProbe
        / load-balancer health checks that decide whether to restart the pod."""
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        """Readiness probe: the process is *ready to serve real traffic* — DB
        reachable, ffmpeg present, data dir writable. Returns 503 (with a
        per-check breakdown) if any of them is broken so a load balancer drops
        the pod out of rotation rather than serving 500s. Use this for k8s
        readinessProbe."""
        s = get_settings()
        checks: dict[str, dict] = {}

        # DB: a SELECT 1 round-trip. Catches both "no engine" and "DB file
        # missing / locked" without touching real tables.
        t0 = time.monotonic()
        try:
            with SessionLocal() as db:
                db.execute(text("SELECT 1"))
            checks["database"] = {
                "ok": True,
                "latency_ms": int((time.monotonic() - t0) * 1000),
            }
        except Exception as e:  # noqa: BLE001
            checks["database"] = {"ok": False, "error": str(e)[:200]}

        # ffmpeg: just needs to be on PATH. The renderer fails late and ugly
        # without it; readiness should refuse traffic up front.
        checks["ffmpeg"] = {"ok": shutil.which("ffmpeg") is not None}

        # Data dir: can we actually create a file there? Catches a misconfigured
        # bind-mount / read-only volume that would otherwise blow up at render.
        try:
            target = Path(s.data_dir)
            target.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target, prefix=".readyz-", delete=True):
                pass
            checks["data_dir_writable"] = {"ok": True, "path": str(target)}
        except OSError as e:
            checks["data_dir_writable"] = {"ok": False, "error": str(e)[:200]}

        # Job queue: with QUEUE_MODE=required, not ready unless Redis answers
        # and at least one RQ worker is registered.
        from .workers.queue import queue_status

        try:
            checks["queue"] = queue_status()
        except Exception as e:  # noqa: BLE001
            checks["queue"] = {"ok": False, "error": str(e)[:200]}

        all_ok = all(c["ok"] for c in checks.values())
        body = {"status": "ready" if all_ok else "not_ready", "checks": checks}
        return JSONResponse(body, status_code=200 if all_ok else 503)

    from .workers.queue import QueueUnavailable

    @app.exception_handler(QueueUnavailable)
    async def _queue_down(request, exc):  # noqa: ANN001
        return JSONResponse({"detail": str(exc)}, status_code=503)

    from .services.provider_keys import ProviderUnavailable

    @app.exception_handler(ProviderUnavailable)
    async def _provider_off(request, exc):  # noqa: ANN001
        # A provider switched off in Settings (or not set up): refused before
        # any provider call, so nothing was spent.
        return JSONResponse({"detail": str(exc), "code": "provider_unavailable",
                             "provider": exc.provider}, status_code=409)

    from .services.safety import UnsafeScriptError

    @app.exception_handler(UnsafeScriptError)
    async def _refused(request, exc):  # noqa: ANN001
        # A backstop: a safety refusal (or a check that couldn't run, which
        # waits) that a route didn't turn into its own reply is a 422 with
        # the check's message, never a bare 500. Raised before the provider
        # is paid.
        return JSONResponse({"detail": str(exc)}, status_code=422)

    app.include_router(api_router)
    return app


app = create_app()
