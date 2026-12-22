"""Free disk space before long local work (Sound Studio and Ambient renders):
one way to measure it, one wording when there isn't enough."""
from __future__ import annotations

import shutil
from pathlib import Path


def free_bytes(path: Path) -> int:
    """Free space where `path` is, or will be (it need not exist yet)."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return int(shutil.disk_usage(path).free)


def message(need: int, free: int, advice: str) -> str:
    return (f"Not enough disk space to render: about {need / 1e9:.1f} GB is needed and {free / 1e9:.1f} GB is "
            f"free. {advice}")
