"""Downloading a paid picture: a dropped connection must not cost it. (Clips
are fetched again for hours instead: services/video_jobs._fetch_again.)"""
from __future__ import annotations

import logging
import time
from typing import Callable

import httpx

log = logging.getLogger("avs.fetch")

TRIES = 4
# No new try after this long: the caller's own time limit is still to come.
STOP_AFTER_SECONDS = 90.0
_sleep = time.sleep  # tests patch this


def _worth_another_try(e: Exception) -> bool:
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        return code >= 500 or code in (404, 408, 425, 429)  # 404: a link can be ahead of its file
    return isinstance(e, httpx.TransportError)


def paid_result(download: Callable[[str], bytes], url: str) -> bytes:
    """`download(url)`, tried again a few seconds apart when the connection
    or the file server fails."""
    started = time.monotonic()
    for n in range(1, TRIES + 1):
        try:
            return download(url)
        except Exception as e:  # noqa: BLE001 — raised again below
            if n == TRIES or not _worth_another_try(e) or time.monotonic() - started > STOP_AFTER_SECONDS:
                raise
            log.warning("a paid picture didn't download (try %s of %s): %s", n, TRIES, type(e).__name__)
        _sleep(2.0 * n)
    raise AssertionError("unreachable")
