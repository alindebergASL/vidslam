"""Serving a stored picture as it is, or converted ("Download as")."""
from __future__ import annotations

import io
import threading
from pathlib import Path
from typing import Literal, Optional

from fastapi import HTTPException, Response
from fastapi.responses import FileResponse
from PIL import Image, ImageOps

from .storage import UnsupportedUpload, UploadError, open_image

# One picture at a time: a 100-megapixel one takes about 1 GB while it converts.
_one_at_a_time = threading.Lock()


def converted_image(path: Path, ext: Literal["jpg", "png"]) -> tuple[bytes, str]:
    """(bytes, mime type) of the picture at `path` as a JPEG or PNG, at its
    full size ("Download as"). What is see-through becomes white in a JPEG."""
    with _one_at_a_time:
        return _convert(path, ext)


def _convert(path: Path, ext: Literal["jpg", "png"]) -> tuple[bytes, str]:
    img = open_image(path.read_bytes())
    try:
        try:
            img.load()
        except (Image.DecompressionBombError, OSError, ValueError, SyntaxError) as e:
            raise UnsupportedUpload("That picture can't be converted") from e
        # The colours of a wide-gamut picture only look right with its profile.
        profile = img.info.get("icc_profile") if img.mode in ("RGB", "RGBA") else None
        img = ImageOps.exif_transpose(img)
        see_through = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
        img = img.convert("RGBA" if see_through else "RGB")
        buf = io.BytesIO()
        if ext == "png":
            img.save(buf, format="PNG", icc_profile=profile, compress_level=4)
            return buf.getvalue(), "image/png"
        if see_through:
            white = Image.new("RGBA", img.size, "white")
            white.alpha_composite(img)
            img = white.convert("RGB")
        img.save(buf, format="JPEG", quality=95, subsampling=0, icc_profile=profile)
        return buf.getvalue(), "image/jpeg"
    finally:
        img.close()


def picture_response(path: Path, mime: str, ext: Optional[Literal["jpg", "png"]]) -> Response:
    """The stored file, or (with `ext`) the picture converted to that type
    unless it already is one."""
    if ext is None or mime == ("image/png" if ext == "png" else "image/jpeg"):
        return FileResponse(path, media_type=mime)
    try:
        data, mime = converted_image(path, ext)
    except UploadError as e:
        raise HTTPException(e.status_code, str(e)) from e
    return Response(data, media_type=mime)
