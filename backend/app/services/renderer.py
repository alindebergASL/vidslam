from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable, Optional

from .captions import CaptionTiming, write_ass

# Defaults for 9:16 short-form output.
W, H = 1080, 1920
FPS = 30

# The frame rate of an Ambient render: the take's own (native_rate), set
# for the length of compose_ambient. Everything else renders at FPS.
_RATE: ContextVar[Fraction] = ContextVar("ambient_rate", default=Fraction(FPS))

# Rates a take is kept at; a stated rate within NATIVE_RATE_TOLERANCE of one
# of these is that rate. Anything else (unknown, variable, odd) gets FPS.
NATIVE_RATES = (Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30),
                Fraction(48), Fraction(50), Fraction(60000, 1001), Fraction(60))
NATIVE_RATE_TOLERANCE = 0.002


# D2, the Ambient audio watchdog and loudness.
# An ffmpeg step watched for progress (the final mux, the audio units) is
# killed when its output time hasn't moved for this long: a stall, on top of
# the step's total timeout.
STALL_SECONDS = 60.0
# A bed (music, nature sound) quieter than this has no real sound in it.
BED_SIGNAL_FLOOR_LUFS = -60.0
# Each bed is levelled to this before the mix, never raised by more than
# BED_MAX_GAIN_DB (a quiet bed of rare loud snaps stays quieter, not
# pumped), and limited at BED_LIMIT_DB on its own so its peaks don't drive
# the mix limiter under the other bed.
BED_TARGET_LUFS = -20.0
BED_MAX_GAIN_DB = 12.0
BED_LIMIT_DB = -6.0
# The volume settings set the balance between the beds; the mix as a whole
# is then aimed at MIX_TARGET_LUFS, raised by at most MIX_MAX_MAKEUP_DB with
# the final correction included.
MIX_MAX_MAKEUP_DB = 12.0
# The finished video's sound: integrated loudness within MIX_TOLERANCE_LU of
# MIX_TARGET_LUFS, true peak at or below MIX_MAX_TRUE_PEAK; a miss is
# corrected once with a gain (free: the picture is copied).
MIX_TARGET_LUFS = -21.5
MIX_TOLERANCE_LU = 1.5
MIX_MAX_TRUE_PEAK = -1.0
# The limiter on the final mix (sample peak, -3 dBFS): room for the true
# peak to rise after AAC encoding (about 1-2 dB on peaky beds) and still
# stay at or below MIX_MAX_TRUE_PEAK.
MIX_LIMIT_DB = -3.0
MIX_LIMIT = round(10 ** (MIX_LIMIT_DB / 20.0), 4)
# The correction pass never limits lower than this (a very peaky mix).
MIX_LIMIT_FLOOR_DB = -9.0
# The finished video fails its check with silence this long or longer
# (below SILENCE_FLOOR_DB) anywhere.
SILENCE_SECONDS = 3.0
SILENCE_FLOOR_DB = -50.0

# A Cancel check for every ffmpeg step of the current render (asked once a
# second): set for the length of compose_ambient.
_STOP: ContextVar[Optional[Callable[[], bool]]] = ContextVar("render_stop", default=None)


class RenderStalled(RuntimeError):
    """An ffmpeg step made no progress for STALL_SECONDS."""


class RenderStopped(RuntimeError):
    """The render was cancelled while an ffmpeg step ran."""


class NoAudioSignal(RuntimeError):
    """A bed with no real sound, or a finished video with a silent stretch."""


def _fps() -> float:
    """The current render's frame rate (FPS outside an Ambient render)."""
    return float(_RATE.get())


def _r() -> str:
    """The current render's frame rate for ffmpeg (-r, fps=): "24", "30000/1001"."""
    r = _RATE.get()
    return str(r.numerator) if r.denominator == 1 else f"{r.numerator}/{r.denominator}"


def native_rate(stated: float) -> Fraction:
    """The rate an Ambient take is rendered at: its own stated rate when it
    is a standard one (24, 25, 29.97, 30, 50, 60 ...), so a 24 or 25 fps take
    is never resampled to 30 (judder: every 4th or 5th frame shown twice);
    FPS otherwise."""
    if stated > 0:
        # The nearest: 24 and 23.976 are only 0.1 % apart.
        r = min(NATIVE_RATES, key=lambda r: abs(stated - float(r)))
        if abs(stated - float(r)) <= float(r) * NATIVE_RATE_TOLERANCE:
            return r
    return Fraction(FPS)


@dataclass
class RenderInputs:
    project_id: int
    out_dir: Path
    clip_paths: list[Path]
    audio_path: Optional[Path]
    caption_timings: list[CaptionTiming]
    caption_style: str
    disclosure_text: Optional[str]
    cta_text: Optional[str]
    aspect_ratio: str = "9:16"
    music_path: Optional[Path] = None
    music_volume: float = 0.25
    end_card_bg_color: str = "#0E0E12"
    end_card_text_color: str = "#FFFFFF"
    logo_path: Optional[Path] = None
    caption_color: Optional[str] = None
    # Per clip, the most it may play (its shot's length): providers round a
    # clip's length up to what the model supports, and a longer clip would
    # push every later shot out of step with the voice and captions. None
    # (or a missing entry) = play the whole clip. Shorter clips are kept.
    clip_seconds: list[Optional[float]] = field(default_factory=list)
    # Per clip, True = play it for exactly its clip_seconds: a shorter clip
    # holds its last frame to that length (a hook-lab replacement clip must
    # fill its slot, or every later clip slides against the voiceover).
    clip_exact: list[bool] = field(default_factory=list)


@dataclass
class RenderOutputs:
    final_video_path: Path
    thumbnail_path: Path
    log: str



def textfile_arg(path: Path) -> str:
    """drawtext options that read text verbatim from `path` (no %{} expansion)."""
    p = str(path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    return f"textfile='{p}':expansion=none"


def _run(cmd: list[str], timeout: Optional[float] = None,
         should_stop: Optional[Callable[[], bool]] = None, stall: Optional[float] = None) -> tuple[int, str]:
    """(exit code, output). With `timeout` (seconds) a run that takes longer
    is killed and answers (-1, "timed out ..."). With `should_stop`, it is
    asked about once a second while the command runs; when it says yes the
    command is killed and the answer is (-2, "stopped"). Inside an Ambient
    render the render's own Cancel check is used when none is given, and a
    stop raises RenderStopped.
    With `stall` (an ffmpeg command), the run is killed when ffmpeg's
    output time hasn't advanced for that many seconds: (-3, "stalled ...")."""
    if should_stop is None and _STOP.get() is not None:
        # Inside an Ambient render: its Cancel stops any step, as a cancel
        # (RenderStopped), never as that step's ffmpeg failure.
        rc, log = _run(cmd, timeout, _STOP.get(), stall)
        if rc == -2:
            raise RenderStopped("cancelled")
        return rc, log
    if stall:
        return _run_watched(cmd, timeout, should_stop, stall)
    if should_stop is None:
        rc, out, err = _run_parts(cmd, timeout)
        return rc, _killed(rc, out + err)
    deadline = None if timeout is None else time.monotonic() + timeout

    def _asked_to_stop() -> bool:
        try:
            return bool(should_stop())
        except Exception:  # a failed check never stops the work
            return False

    # Asked once before the command starts too: a stop that is already
    # requested must win even when the command would finish within the
    # first second's wait (a short join on a fast machine).
    if _asked_to_stop():
        return -2, "stopped"
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        while True:
            try:
                out, err = proc.communicate(timeout=1.0)
                return proc.returncode, _killed(proc.returncode, (out or "") + (err or ""))
            except subprocess.TimeoutExpired:
                pass
            stop = _asked_to_stop()
            if stop or (deadline is not None and time.monotonic() > deadline):
                proc.kill()
                proc.communicate()
                return (-2, "stopped") if stop else (-1, f"timed out after {timeout:.0f}s")


def _run_watched(cmd: list[str], timeout: Optional[float], should_stop: Optional[Callable[[], bool]],
                 stall: float) -> tuple[int, str]:
    """_run for an ffmpeg command, watching its progress (-progress on
    stdout): killed after `stall` seconds with no advance of out_time,
    which includes a step that never starts writing."""
    import threading

    cmd = [cmd[0], "-nostdin", "-progress", "pipe:1", "-stats_period", "1", *cmd[1:]]
    deadline = None if timeout is None else time.monotonic() + timeout
    state = {"t": None, "at": time.monotonic()}
    errs: list[str] = []

    def asked() -> bool:
        try:
            return bool(should_stop()) if should_stop is not None else False
        except Exception:  # a failed check never stops the work
            return False

    def progress(f) -> None:  # noqa: ANN001
        for line in f:
            key, _, val = line.strip().partition("=")
            if key in ("out_time_us", "out_time_ms") and val.lstrip("-").isdigit():
                v = int(val)
                if v > 0 and (state["t"] is None or v > state["t"]):
                    state["t"], state["at"] = v, time.monotonic()

    def stderr(f) -> None:  # noqa: ANN001
        for line in f:
            errs.append(line)
            if len(errs) > 400:
                del errs[:200]

    if asked():
        return -2, "stopped"
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace") as proc:
        readers = [threading.Thread(target=progress, args=(proc.stdout,), daemon=True),
                   threading.Thread(target=stderr, args=(proc.stderr,), daemon=True)]
        for r in readers:
            r.start()
        answer: Optional[tuple[int, str]] = None
        while proc.poll() is None:
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            if asked():
                answer = (-2, "stopped")
            elif deadline is not None and now > deadline:
                answer = (-1, f"timed out after {timeout:.0f}s")
            elif now - state["at"] > stall:
                answer = (-3, f"stalled: no progress for {stall:.0f}s")
            if answer is not None:
                proc.kill()
                break
        proc.wait()
        for r in readers:
            r.join(timeout=5)
    if answer is not None:
        return answer[0], answer[1] + "\n" + "".join(errs[-40:])
    return proc.returncode, _killed(proc.returncode, "".join(errs))


# The system ended FFmpeg (SIGKILL; our own stops and timeouts answer -1 to
# -3 instead): in practice, the worker's memory limit.
KILLED = ("it ran out of memory on this server. Try 1080p instead of 4K, or a shorter loop or video, "
          "or ask for more memory.")


def _killed(rc: int, log: str) -> str:
    """`log`, or plain words in its place when the system killed the command."""
    if rc != -9:
        return log
    logging.getLogger("avs.renderer").error("ffmpeg was killed by the system: %s", log[-2000:])
    return KILLED


def _run_parts(cmd: list[str], timeout: Optional[float] = None) -> tuple[int, str, str]:
    """(exit code, stdout, stderr) of a tool, as _run (past `timeout`:
    (-1, "", "timed out ...")). Output that is parsed (ffprobe's JSON) is
    read from stdout alone: the error lines a damaged or cut-off file logs
    ("partial file", "non-existing PPS") go to stderr and would make it
    unreadable."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return -1, "", f"timed out after {timeout:.0f}s"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _dims_for_aspect(aspect: str, resolution: str = "1080p") -> tuple[int, int]:
    if aspect == "16:9":
        w, h = 1920, 1080
    elif aspect == "1:1":
        w, h = 1080, 1080
    else:
        w, h = W, H
    if resolution == "4k":
        return w * 2, h * 2
    return w, h


# A clip whose shape is within this much of the frame's is cropped to fill
# it instead of padded: video models return near-16:9 sizes (Sogni's LTX-2.5
# 1280x704, MiniMax H3 1344x768), and padding drew thin black bars along the
# edges of every loop. A clearly different shape (9:16 in a 16:9 frame) is
# still padded, so nothing important is cut off.
FILL_TOLERANCE = 0.06


def _probe_size(path: Path, timeout: Optional[float] = None) -> Optional[tuple[int, int]]:
    """(width, height) of a file's first video stream as ffmpeg shows it,
    i.e. after rotation metadata (a phone's portrait clip), or None (also
    when ffprobe takes longer than `timeout` seconds)."""
    rc, log = _run(["ffprobe", "-v", "quiet", "-print_format", "json", "-select_streams", "v:0",
                    "-show_entries", "stream=width,height:stream_side_data=rotation:stream_tags=rotate", str(path)],
                   timeout=timeout)
    if rc != 0:
        return None
    try:
        st = json.loads(log)["streams"][0]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return stream_size(st)


def stream_size(st: dict) -> Optional[tuple[int, int]]:
    """(width, height) of one ffprobe video stream entry (width, height and
    its rotation side data or tag), rotation applied, or None."""
    try:
        w, h = int(st["width"]), int(st["height"])
    except (KeyError, TypeError, ValueError):
        return None
    rotation = 0.0
    try:
        for sd in st.get("side_data_list") or []:
            if "rotation" in sd:
                rotation = float(sd["rotation"])
        if not rotation and (st.get("tags") or {}).get("rotate"):
            rotation = float(st["tags"]["rotate"])
    except (TypeError, ValueError):
        rotation = 0.0
    if round(abs(rotation)) % 180 == 90:
        w, h = h, w
    return (w, h) if w > 0 and h > 0 else None


def fit_vf(width: int, height: int, size: Optional[tuple[int, int]] = None, *, flags: str = "") -> str:
    """Scale into width x height: crop to fill when `size`'s shape is within
    FILL_TOLERANCE of the frame's, else scale to fit and pad (unknown size: pad)."""
    fl = f":flags={flags}" if flags else ""
    if size and abs((size[0] / size[1]) / (width / height) - 1.0) <= FILL_TOLERANCE:
        return f"scale={width}:{height}:force_original_aspect_ratio=increase{fl},crop={width}:{height}"
    return (f"scale={width}:{height}:force_original_aspect_ratio=decrease{fl},"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black")


# Output colour tags. Every encode writes BT.709 limited range and says so:
# browsers and players assume BT.709 for untagged HD anyway, so the tags
# only make explicit what is already shown, and the sources are converted
# to match on the way in (colour_vf).
BT709_TAGS = ["-colorspace", "bt709", "-color_primaries", "bt709",
              "-color_trc", "bt709", "-color_range", "tv"]

# ffprobe color_space names → colorspace-filter matrix names (SDR, non-BT.2020).
_CS_MATRIX = {"bt709": "bt709", "smpte170m": "smpte170m", "bt470bg": "bt470bg", "fcc": "fcc",
              "smpte240m": "smpte240m"}


_RGB_PIX = ("rgb", "bgr", "gbr", "argb", "abgr", "0rgb", "0bgr", "x2rgb", "x2bgr", "pal8")


def probe_colour(path: Path, timeout: Optional[float] = None) -> tuple[str, str, str, str]:
    """(color_space, color_range, color_transfer, color_primaries) of the
    first video stream as ffprobe names them; "" for each that is untagged
    or unreadable. Feeds colour_vf (`colour_vf(*probe_colour(p))`)."""
    rc, log = _run(["ffprobe", "-v", "quiet", "-print_format", "json", "-select_streams", "v:0",
                    "-show_entries", "stream=color_space,color_range,color_transfer,color_primaries,pix_fmt",
                    str(path)], timeout=timeout)
    if rc != 0:
        return "", "", "", ""
    try:
        st = json.loads(log)["streams"][0]
    except (KeyError, IndexError, TypeError, ValueError):
        return "", "", "", ""
    space, rng, trc, prim = (str(st.get(k) or "").replace("unknown", "").replace("unspecified", "")
                             for k in ("color_space", "color_range", "color_transfer", "color_primaries"))
    if str(st.get("pix_fmt") or "").startswith(_RGB_PIX):
        space = "gbr"  # RGB-coded (FFmpeg tags most of these gbr/pc; some are untagged)
    if not rng and str(st.get("pix_fmt") or "").startswith("yuvj"):
        rng = "pc"  # JPEG-style pixel formats are full range
    return space, rng, trc, prim


# HDR (PQ/HLG) and wide-gamut sources: zimg converts gamut and transfer
# (tone-mapping HDR the way frame grabs do: TONEMAP) before the BT.709
# tags. The input is spelled out because a clip's tags can be partial.
_ZIN = {"bt2020nc": "2020_ncl", "bt2020c": "2020_cl", "bt709": "709"}


def colour_vf(space: str, rng: str, transfer: str = "", primaries: str = "") -> str:
    """Filter converting a source to BT.709 limited range, or "" when it
    already is. Untagged input is read as BT.601: video models and phones
    hand back untagged BT.601-matrix pictures, which showed with shifted
    colours once the output was played as BT.709."""
    if space == "gbr":
        # RGB pixels: one swscale RGB->YUV step with the BT.709 matrix. Fed to
        # the colorspace filter, an auto-inserted BT.601 limited conversion
        # was read as irange=pc (and as BT.709 with 709 prim/trc tags).
        return "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"
    wide = primaries == "bt2020" or space in ("bt2020nc", "bt2020c")
    if transfer in HDR_TRANSFERS or wide:
        zin = (f"zscale=pin=2020:min={_ZIN.get(space, '2020_ncl')}:rin={'full' if rng == 'pc' else 'limited'}"
               f":tin={transfer if transfer in HDR_TRANSFERS else '709'}")
        if transfer in HDR_TRANSFERS:
            return (f"{zin}:t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                    "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p")
        return f"{zin}:p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p"
    # A clip tagged BT.709 by primaries/transfer but with no matrix tag is
    # BT.709; only a fully untagged one is read as BT.601.
    matrix = _CS_MATRIX.get(space) or ("bt709" if "bt709" in (primaries, transfer) else "bt470bg")
    in_range = "pc" if rng == "pc" else "tv"
    if matrix == "bt709" and in_range == "tv":
        return ""
    # The colorspace filter converts the matrix only. swscale's YUV->YUV
    # matrix path (FFmpeg 7.1) also lowered luma by a level or two, which
    # darkened real low-saturation footage more than the matrix error it
    # fixed. Its format= output pins full-range input to limited range (a
    # later scale would otherwise keep yuvj and only relabel it). It needs
    # even frame sizes: crop drops at most a pixel and leaves values alone.
    return ("crop=trunc(iw/2)*2:trunc(ih/2)*2,"
            f"colorspace=ispace={matrix}:space=bt709:iprimaries=bt709:primaries=bt709:"
            f"itrc=bt709:trc=bt709:irange={in_range}:range=tv:format=yuv420p")


# Frame colour properties, set on every converted or passed-through source:
# newer FFmpeg writes the stream's tags from the frames, so -color_primaries
# & co. on the output alone left primaries/transfer unset.
TAG_709 = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"


def colour_chain(space: str, rng: str, transfer: str = "", primaries: str = "") -> str:
    """colour_vf plus the BT.709 frame properties: the filter text that
    makes any source BT.709 limited range and marks it so."""
    conv = colour_vf(space, rng, transfer, primaries)
    return f"{conv},{TAG_709}" if conv else TAG_709


def _with_colour(vf: str, src: Path) -> str:
    """`vf` with the source's conversion to BT.709. HDR and BT.2020 sources
    are converted after `vf` (its scale): zimg's tone-mapping and gamut
    conversion run on float RGB, about 3x slower at a 1080p source than at
    a 720p output, and 4K phone HDR worse still. Others convert first, on
    the source's own pixels."""
    space, rng, transfer, primaries = probe_colour(src)
    chain = colour_chain(space, rng, transfer, primaries)
    if transfer in HDR_TRANSFERS or primaries == "bt2020" or space in ("bt2020nc", "bt2020c"):
        return f"{vf},{chain}"
    return f"{chain},{vf}"


def _normalize_clip(src: Path, dst: Path, width: int, height: int,
                    max_seconds: Optional[float] = None, *, exact: bool = False) -> str:
    """Re-encode a clip to a uniform size/fps/codec so they can be
    concatenated, cut to `max_seconds` when it is longer (`exact`: and held
    on its last frame up to `max_seconds` when it is shorter)."""
    vf = _with_colour(f"{fit_vf(width, height, _probe_size(src))},setsar=1,fps={FPS}", src)
    if exact and max_seconds and max_seconds > 0:
        vf += f",tpad=stop_mode=clone:stop_duration={max_seconds:.3f}"
    limit = ["-t", f"{max_seconds:.3f}"] if max_seconds and max_seconds > 0 else []
    cmd = [
        "ffmpeg", "-y", "-i", str(src),
        "-vf", vf,
        *limit,
        "-an",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", *BT709_TAGS,
        "-r", str(FPS),
        str(dst),
    ]
    rc, log = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"ffmpeg normalize failed: {log[-2000:]}")
    return log


def _make_end_card(
    dst: Path,
    *,
    text: str,
    width: int,
    height: int,
    duration: float = 2.5,
    bg_color: str = "#0E0E12",
    text_color: str = "#FFFFFF",
    logo_path: Optional[Path] = None,
) -> str:
    """Generate a branded end card: solid bg, optional centered logo, centered text."""
    label = dst.parent / f".{dst.stem}_text.txt"
    label.write_text(text, encoding="utf-8")
    txt = textfile_arg(label)
    base = f"color=c={bg_color}:s={width}x{height}:d={duration},format=rgb24"
    # Drawn in RGB and converted once with the BT.709 matrix: FFmpeg's
    # colour source, drawtext and overlay otherwise code colours as BT.601.
    to709 = f"scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,{TAG_709}"

    if logo_path is not None and logo_path.exists():
        # Logo centered in the upper third, text below center.
        draw = (
            "drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
            f"{txt}:fontcolor={text_color}:fontsize=64:"
            f"x=(w-text_w)/2:y=h*0.60:line_spacing=18:box=0"
        )
        filter_complex = (
            f"[1:v]scale={int(width * 0.42)}:-1,format=rgba[lg];"
            f"[0:v][lg]overlay=(W-w)/2:H*0.22:format=rgb[bg];"
            f"[bg]{draw},{to709}[out]"
        )
        cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", base,
            "-i", str(logo_path),
            "-filter_complex", filter_complex,
            "-map", "[out]",
            "-t", str(duration),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", *BT709_TAGS,
            "-r", str(FPS),
            str(dst),
        ]
    else:
        vf = (
            f"{base},"
            f"drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
            f"{txt}:fontcolor={text_color}:fontsize=72:"
            f"x=(w-text_w)/2:y=(h-text_h)/2:line_spacing=18:box=0,{to709}"
        )
        cmd = [
            "ffmpeg", "-y", "-f", "lavfi", "-i", vf,
            "-t", str(duration),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", *BT709_TAGS,
            "-r", str(FPS),
            str(dst),
        ]
    rc, log = _run(cmd)
    label.unlink(missing_ok=True)
    if rc != 0:
        raise RuntimeError(f"ffmpeg end-card failed: {log[-2000:]}")
    return log


def _concat(clips: list[Path], out: Path) -> str:
    listfile = out.parent / "concat.txt"
    listfile.write_text(
        "\n".join(f"file '{c.as_posix()}'" for c in clips) + "\n", encoding="utf-8"
    )
    cmd = [
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
        "-c", "copy",
        str(out),
    ]
    rc, log = _run(cmd)
    if rc != 0:
        # Fallback: re-encode (clips already normalized, but copy can fail across containers).
        cmd_re = [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", *BT709_TAGS,
            "-r", str(FPS),
            str(out),
        ]
        rc2, log2 = _run(cmd_re)
        if rc2 != 0:
            raise RuntimeError(f"ffmpeg concat failed: {(log + log2)[-2000:]}")
        log += log2
    return log


def _probe_duration(path: Path, timeout: Optional[float] = None) -> float:
    """Seconds, or 0.0 when unreadable (or ffprobe outlasts `timeout`)."""
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(path),
    ]
    rc, log = _run(cmd, timeout=timeout)
    if rc != 0:
        return 0.0
    try:
        return float(json.loads(log)["format"]["duration"])
    except (KeyError, ValueError):
        return 0.0


def _mux_audio_captions_overlays(
    silent_in: Path,
    out: Path,
    *,
    audio_path: Optional[Path],
    music_path: Optional[Path],
    music_volume: float,
    ass_path: Optional[Path],
    disclosure_text: Optional[str],
) -> str:
    """Burn captions + disclosure overlay + mix voiceover and optional music in one pass.

    Audio mix rules:
      - voiceover only         → voiceover (apad to video duration, AAC)
      - voiceover + music      → amix; music attenuated by `music_volume` (default 0.25)
      - music only             → music, looped to video duration
      - neither                → -an
    """
    vf_chain: list[str] = []
    if ass_path is not None:
        ass_str = str(ass_path).replace(":", r"\:").replace("'", r"\'")
        vf_chain.append(f"subtitles='{ass_str}'")
    disclosure_file = None
    if disclosure_text:
        disclosure_file = silent_in.parent / f".{silent_in.stem}_disclosure.txt"
        disclosure_file.write_text(disclosure_text, encoding="utf-8")
        vf_chain.append(
            "drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf:"
            f"{textfile_arg(disclosure_file)}:fontcolor=white:fontsize=30:"
            "x=40:y=h-th-40:box=1:boxcolor=black@0.55:boxborderw=14"
        )

    has_voice = audio_path is not None and audio_path.exists()
    has_music = music_path is not None and music_path.exists()

    cmd: list[str] = ["ffmpeg", "-y", "-i", str(silent_in)]
    if has_voice:
        cmd += ["-i", str(audio_path)]
    if has_music:
        # -stream_loop -1 loops the music file so it covers the full video duration.
        cmd += ["-stream_loop", "-1", "-i", str(music_path)]

    if vf_chain:
        cmd += ["-vf", ",".join(vf_chain)]

    cmd += [
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", *BT709_TAGS,
        "-r", str(FPS),
    ]

    if has_voice and has_music:
        vol = max(0.0, min(1.0, music_volume))
        # 1:voice padded to video length; 2:music attenuated then mixed under voice.
        # amix duration=longest then -shortest on the video map gives us the right end.
        flt = (
            f"[1:a]apad[v];"
            f"[2:a]volume={vol:.3f}[m];"
            f"[v][m]amix=inputs=2:duration=longest:dropout_transition=2[a]"
        )
        cmd += [
            "-filter_complex", flt,
            "-map", "0:v:0", "-map", "[a]",
            "-c:a", "aac", "-b:a", "192k",
            "-shortest",
        ]
    elif has_voice:
        cmd += [
            "-c:a", "aac", "-b:a", "160k",
            "-af", "apad",
            "-map", "0:v:0", "-map", "1:a:0",
            "-shortest",
        ]
    elif has_music:
        cmd += [
            "-c:a", "aac", "-b:a", "192k",
            "-af", f"volume={max(0.0, min(1.0, music_volume)):.3f}",
            "-map", "0:v:0", "-map", "1:a:0",
            "-shortest",
        ]
    else:
        cmd += ["-an"]
    # The padded voice (apad) never ends, so -shortest alone decides where
    # the file stops, and newer FFmpeg releases overshoot it by up to a
    # second or two of audio buffered past the last frame. Cap the output at
    # the picture's own length so every version ends with the video.
    video_seconds = _probe_duration(silent_in)
    if video_seconds > 0:
        cmd += ["-t", f"{video_seconds:.3f}"]
    cmd += [str(out)]

    rc, log = _run(cmd)
    if disclosure_file is not None:
        disclosure_file.unlink(missing_ok=True)
    if rc != 0:
        raise RuntimeError(f"ffmpeg mux failed: {log[-2000:]}")
    return log


# ---------- one frame of a video, as a picture (services/video_ops.py) ----------
#
# The frame saved for a time t is the one a paused player shows at t: the
# last frame whose timestamp is at or before t (a player shows each frame
# until the next one starts), never the next one. ffmpeg's own -ss gives
# the first frame at or after t, so the frame is found in two steps:
#   1. ffprobe decodes the frames around t (from the keyframe before
#      t - FRAME_LOOKBACK) and lists their exact timestamps; the last one at
#      or before t is the frame (the first frame when t comes before it).
#   2. ffmpeg decodes up to that exact timestamp and keeps only that frame,
#      as an 8-bit PNG (HDR tone-mapped first).
# A seek that lands in the wrong place (a file without an index, MPEG-TS)
# is noticed (no frame at or before t, or not the exact frame) and that
# step is decoded from the start instead. When ffprobe can't list the
# frames at all (a damaged or cut-off file), ffmpeg decodes from the start
# up to t (to the end for the last frame) and the last frame it gets to is
# the one; only a file ffmpeg can't decode at all is refused. ffprobe's
# listings are read from its stdout alone (its error lines go to stderr).
# Times count from the start of the file. The frame paths read videos
# inside an API request, so all the ffprobe/ffmpeg runs for one frame share
# one time limit (FRAME_TIMEOUT, or the caller's): past it the tool is
# killed and FFmpegTimeout is raised.

FRAME_TIMEOUT = 60.0
# Step 1 decodes from this far before t (a lower frame rate or a longer gap
# between frames than this falls back to decoding from the start), and
# FRAME_LOOKAHEAD past it, or at least 16 frames' worth: frames are stored
# out of order (B-frames), so a frame at or before t can be stored after
# one past it.
FRAME_LOOKBACK = 1.0
FRAME_LOOKAHEAD = 1.0
# How close step 2's frame must be to the timestamp step 1 found (frames
# are always further apart than this).
FRAME_MATCH = 0.0005
# PQ (HDR10, Dolby Vision's base layer) and HLG (phones): tone-mapped to
# standard range, so the picture isn't washed out.
HDR_TRANSFERS = ("smpte2084", "arib-std-b67")
TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
           "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=pc")


class FFmpegTimeout(TimeoutError, RuntimeError):
    """ffprobe/ffmpeg ran past its time limit and was stopped. A
    TimeoutError (what a caller that sets a time limit catches) and a
    RuntimeError (a caller that only knows "couldn't read it" still
    refuses, never a crash)."""


class _Deadline:
    """The time left for every tool run of one frame grab."""

    def __init__(self, seconds: float) -> None:
        self.end = time.monotonic() + seconds

    def left(self) -> float:
        left = self.end - time.monotonic()
        if left <= 0:
            raise FFmpegTimeout("reading the video took too long")
        return left

    def run(self, cmd: list[str]) -> tuple[int, str]:
        """_run within the time left; FFmpegTimeout when it runs out."""
        rc, log = _run(cmd, timeout=self.left())
        if rc == -1:
            raise FFmpegTimeout(f"{Path(cmd[0]).name}: {log}")
        return rc, log

    def run_parts(self, cmd: list[str]) -> tuple[int, str, str]:
        """_run_parts within the time left; FFmpegTimeout when it runs out."""
        rc, out, err = _run_parts(cmd, timeout=self.left())
        if rc == -1:
            raise FFmpegTimeout(f"{Path(cmd[0]).name}: {err}")
        return rc, out, err


@dataclass
class _VideoInfo:
    # The video stream's length (the file's when it doesn't say); 0 = unknown.
    duration: float
    # Where 0 s is, in the file's own timestamps (its start, never below 0).
    start: Fraction
    # What ffmpeg's -ss counts from (the file's start, may be below 0).
    file_start: Fraction
    # Timestamp of the end of the picture, when the length is known.
    end: Optional[Fraction]
    fps: float  # 0 = unknown
    pix_fmt: str
    transfer: str


def _fraction(value: object) -> Optional[Fraction]:
    """"1/15360", "0.040000", 2 → a Fraction; None for "N/A", "0/0" and the like."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return Fraction(str(value).strip())
    except (ValueError, ZeroDivisionError):
        return None


def _probe_video(path: Path, deadline: Optional[_Deadline] = None) -> Optional[_VideoInfo]:
    """What a frame grab needs to know about `path`'s first video stream;
    None when ffprobe can't read it or it has no video."""
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-select_streams", "v:0",
           "-show_entries", "stream=duration,start_time,avg_frame_rate,r_frame_rate,pix_fmt,"
           "color_transfer:stream_tags=DURATION:format=start_time,duration", str(path)]
    rc, out, _err = deadline.run_parts(cmd) if deadline else _run_parts(cmd)
    if rc != 0:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    streams = data.get("streams") or []
    if not streams:
        return None
    stream, fmt = streams[0], data.get("format") or {}
    duration = 0.0
    # Audio can outlast the picture, so the file's length alone can point
    # past the final frame: the stream's own length first.
    raw = _fraction(stream.get("duration"))
    if raw is not None and raw > 0:
        duration = float(raw)
    tag = (stream.get("tags") or {}).get("DURATION")  # Matroska keeps it here
    if not duration and isinstance(tag, str):
        try:
            h, m, sec = tag.split(":")
            duration = max(int(h) * 3600 + int(m) * 60 + float(sec), 0.0)
        except ValueError:
            pass
    raw = _fraction(fmt.get("duration"))
    if not duration and raw is not None and raw > 0:
        duration = float(raw)
    file_start = _fraction(fmt.get("start_time")) or Fraction(0)
    start = max(file_start, Fraction(0))
    stream_start = _fraction(stream.get("start_time"))
    end = None
    if duration > 0:
        end = (stream_start if stream_start is not None else start) + Fraction(duration)
    rate = _fraction(stream.get("avg_frame_rate")) or _fraction(stream.get("r_frame_rate"))
    return _VideoInfo(duration=duration, start=start, file_start=file_start, end=end,
                      fps=float(rate) if rate and rate > 0 else 0.0,
                      pix_fmt=str(stream.get("pix_fmt") or ""), transfer=str(stream.get("color_transfer") or ""))


def _frame_times(src: Path, deadline: _Deadline, start: Optional[Fraction],
                 end: Optional[Fraction]) -> list[Fraction]:
    """Timestamps (in the file's own time) of the video frames decoded
    from the keyframe before `start` (None: from the beginning) to about
    `end` (None: to the end). Empty when none could be decoded there."""
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
           "stream=time_base:frame=best_effort_timestamp", "-of", "json"]
    if start is not None or end is not None:
        # Always with an end: an open "START%" can list nothing at all.
        cmd += ["-read_intervals", ("" if start is None else f"{math.floor(float(start) * 1e6) / 1e6:.6f}")
                + ("%+1000000" if end is None else f"%{math.ceil(float(end) * 1e6) / 1e6:.6f}")]
    # The frames listed before an error (a cut-off file) still count.
    _rc, out, _err = deadline.run_parts(cmd + [str(src)])
    try:
        data = json.loads(out)
    except ValueError:
        return []
    tb = _fraction(((data.get("streams") or [{}])[0]).get("time_base"))
    if not tb:
        return []
    out = []
    for frame in data.get("frames") or []:
        ts = frame.get("best_effort_timestamp")
        if isinstance(ts, int) and not isinstance(ts, bool):
            out.append(ts * tb)
    return out


def _has_alpha(pix_fmt: str) -> bool:
    return pix_fmt.startswith(("yuva", "gbrap", "ya", "rgba", "bgra", "argb", "abgr"))


def _write_frame(src: Path, dst: Path, info: _VideoInfo, at: Fraction, deadline: _Deadline) -> bool:
    """Write the frame with timestamp `at` (as _frame_times lists it) to
    `dst` as an 8-bit PNG (RGBA when the video has transparency). False
    when it couldn't be written."""
    out_fmt = "rgba" if _has_alpha(info.pix_fmt) else "rgb24"
    pick = f"select=between(t\\,{float(at) - FRAME_MATCH:.6f}\\,{float(at) + FRAME_MATCH:.6f})"
    chains = [f"{pick},{TONEMAP},format={out_fmt}"] if info.transfer in HDR_TRANSFERS else []
    chains.append(f"{pick},format={out_fmt}")  # also when the tone-mapping filters are missing
    # -ss counts from the file's start; seek a little before the frame
    # (a keyframe before it), else decode from the beginning.
    seek = float(at - info.file_start) - 0.5
    seeks = ([seek] if seek > 0 else []) + [None]
    for chain in chains:
        for ss in seeks:
            dst.unlink(missing_ok=True)
            cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-copyts"]
            if ss is not None:
                cmd += ["-ss", f"{ss:.6f}", "-t", "1.5"]
            else:
                cmd += ["-t", f"{max(float(at - info.file_start), 0.0) + 1.0:.6f}"]
            rc, _log = deadline.run(cmd + ["-i", str(src), "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", chain,
                                           "-frames:v", "1", "-update", "1", str(dst)])
            if rc == 0 and dst.exists() and dst.stat().st_size > 0:
                return True
            if rc != 0:
                break  # ffmpeg itself failed (e.g. no zscale): the next way of converting
    dst.unlink(missing_ok=True)
    return False


def _target(info: _VideoInfo, t: float) -> Fraction:
    """`t` seconds in, in the file's own time: to the microsecond, rounded
    down (never past the frame on screen)."""
    return info.start + Fraction(math.floor(t * 1_000_000 + 1e-6), 1_000_000)


_SHOWINFO_TB = re.compile(r"config in time_base:\s*(\d+)/(\d+)")
_SHOWINFO_PTS = re.compile(r"\bn:\s*\d+\s+pts:\s*(-?\d+)")


def _last_decoded(src: Path, info: _VideoInfo, until: Optional[Fraction], deadline: _Deadline) -> Optional[Fraction]:
    """Timestamp (in the file's own time, as _frame_times) of the last
    video frame ffmpeg itself decodes, from the start, at or before
    `until` (None: to the end). The last resort when ffprobe couldn't list
    the frames (a damaged or cut-off file: an interrupted recording or
    copy stops before its stated length, and ffmpeg still decodes it up to
    the cut). Decoded to ffmpeg's null output, so no picture is made per
    frame; _write_frame then writes the one found. None when no frame came
    out."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-v", "info", "-copyts"]
    vf = "showinfo"
    if until is not None:
        cmd += ["-t", f"{max(float(until - info.file_start), 0.0) + 1.0:.6f}"]
        vf = f"select=lte(t\\,{float(until):.6f}),showinfo"
    _rc, _out, err = deadline.run_parts(cmd + ["-i", str(src), "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
                                               "-f", "null", "-"])
    tb: Optional[Fraction] = None
    last: Optional[Fraction] = None
    for line in err.splitlines():
        if m := _SHOWINFO_TB.search(line):
            tb = Fraction(int(m[1]), int(m[2])) if int(m[2]) else None
        elif tb and (m := _SHOWINFO_PTS.search(line)):
            ts = int(m[1]) * tb
            last = ts if last is None else max(last, ts)
    return last


def _find_frame(src: Path, info: _VideoInfo, t: float, deadline: _Deadline) -> Optional[Fraction]:
    """Timestamp of the frame shown at `t` seconds (math.inf: the last
    frame): the last one at or before it, the first one when `t` is before
    it. None when no frame could be found."""
    if not math.isfinite(t):
        tries = ([info.end - Fraction(FRAME_LOOKBACK)] if info.end is not None else []) + [None]
        for start in tries:
            times = _frame_times(src, deadline, start if start is not None and start > info.start else None, None)
            if times:
                return max(times)
        return None
    target = _target(info, t)
    if info.end is not None:
        target = min(target, info.end)
    ahead = max(FRAME_LOOKAHEAD, 16 / info.fps) if info.fps else 2 * FRAME_LOOKAHEAD
    end = target + Fraction(ahead)
    start = target - Fraction(FRAME_LOOKBACK)
    for begin in ([start] if start > info.start else []) + [None]:
        times = _frame_times(src, deadline, begin, end)
        if not times:
            continue
        before = [x for x in times if x <= target]
        if before:
            return max(before)
        if begin is None:
            return min(times)  # before the first frame: the first frame
    return None


def extract_frame_at(src: Path, dst: Path, t: float, *, timeout: Optional[float] = None) -> float:
    """Write the frame of the video `src` that a paused player shows `t`
    seconds in (math.inf, or past the end: the last frame) to `dst`, an
    8-bit PNG at the video's own size, rotation applied, HDR tone-mapped.
    Returns that frame's time. Raises RuntimeError when the file isn't a
    video ffmpeg can decode, FFmpegTimeout (a TimeoutError and a
    RuntimeError) past `timeout` seconds for all its ffprobe/ffmpeg runs
    together (FRAME_TIMEOUT when not given)."""
    deadline = _Deadline(FRAME_TIMEOUT if timeout is None else timeout)
    info = _probe_video(src, deadline)
    if info is None:
        raise RuntimeError("couldn't read that video")
    t = max(float(t), 0.0) if not math.isnan(t) else 0.0
    at = _find_frame(src, info, t, deadline)
    if at is not None and _write_frame(src, dst, info, at, deadline):
        return max(round(float(at - info.start), 3), 0.0)
    # ffprobe couldn't list the frames there: ffmpeg decodes from the start
    # up to the time (to the end for the last frame, or for a time past
    # where a cut-off file stops) and the last frame that came out is it.
    found = _last_decoded(src, info, _target(info, t) if math.isfinite(t) else None, deadline)
    if found is not None and found != at and _write_frame(src, dst, info, found, deadline):
        return max(round(float(found - info.start), 3), 0.0)
    # No frame at or before the time (it comes before the first one) or no
    # timestamps to go by: ffmpeg's own seek (the frame at or after the
    # time), as close to the end as it gets for the last frame.
    fmt = "rgba" if _has_alpha(info.pix_fmt) else "rgb24"
    log = ""
    if math.isfinite(t) or info.duration > 0:
        near = min(t, info.duration - 0.05) if info.duration > 0 else t
        for ss in dict.fromkeys(x for x in (max(near, 0.0), near - 0.25) if x >= 0.0):
            dst.unlink(missing_ok=True)
            rc, log = deadline.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{ss:.3f}", "-i", str(src),
                                    "-map", "0:v:0", "-an", "-vf", f"format={fmt}", "-frames:v", "1", "-update", "1",
                                    str(dst)])
            if rc == 0 and dst.exists() and dst.stat().st_size > 0:
                return round(ss, 3)
    dst.unlink(missing_ok=True)
    raise RuntimeError(f"ffmpeg frame grab failed: {log[-2000:]}")


def _make_thumbnail(src: Path, dst: Path) -> str:
    rc, log = _jpeg_frame(src, dst, ["-i", str(src), "-ss", "1.0"])
    if rc != 0:
        raise RuntimeError(f"ffmpeg thumbnail failed: {log[-2000:]}")
    return log


def _jpeg_frame(src: Path, dst: Path, source: list[str], vf: str = "null") -> tuple[int, str]:
    """One frame of `src` (`source`: its input arguments, with the seek) as
    a JPEG in its true colours, through RGB: FFmpeg's own JPEGs keep the
    video's BT.709 numbers, which every JPEG reader takes for BT.601."""
    from PIL import Image

    png = dst.with_name(f".{dst.stem}_frame.png")
    try:
        rc, log = _run(["ffmpeg", "-y", *source, "-frames:v", "1", "-vf",
                        f"{_with_colour(vf, src)},format=rgb24", "-update", "1", str(png)])
        if rc == 0 and png.is_file():
            with Image.open(png) as im:
                im.convert("RGB").save(dst, "JPEG", quality=92)
        return rc, log
    finally:
        png.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Ambient loop compositing
#
# Goal: an hour of "barely moving" scenery from one short clip, with no
# visible seam and no hour-long encode. Three ideas make that work:
#
#   1. Seamless loop unit. Crossfade the clip's tail into its own head
#      (xfade of the clip against a copy of itself at offset L-cf), then trim
#      [cf, L). The unit now *ends* on the same blended frame it *starts* on,
#      so unit→unit joins are invisible. Cost: one short encode.
#   2. Stream-copy tiling. Repeat the unit N = ceil(T / U) times with the
#      concat demuxer and `-c:v copy`. Identical encoder params on every
#      piece make this a byte-level splice — an hour tiles in seconds.
#   3. Fades live in the first/last piece only. Head = unit with a fade-in,
#      tail = unit with a fade-out; the middle pieces are untouched copies.
#      No full-length re-encode is ever needed.
#
# Audio gets the same treatment: the music bed is crossfaded against itself
# into a seamless audio unit, `-stream_loop -1`'d under the video, then faded
# at the ends and cut at T. AAC for an hour is ~15s of CPU.
# ---------------------------------------------------------------------------


# Crossfade where a music bed joins itself (the bed's own loop point, and
# where parts of a long bed are joined): long and gentle, so the join is a
# swell rather than a cut. Capped at a third of the bed for short beds.
MUSIC_JOIN_CROSSFADE = 6.0


@dataclass
class AmbientRenderInputs:
    project_id: int
    out_dir: Path
    clip_path: Path
    total_seconds: float
    aspect_ratio: str = "16:9"
    crossfade_seconds: float = 2.0
    slow_factor: float = 1.0
    fade_seconds: float = 4.0
    music_path: Optional[Path] = None
    # The music bed's own loop point (not tied to the video seam's blend).
    music_crossfade: float = MUSIC_JOIN_CROSSFADE
    music_volume: float = 0.7
    # Nature-sound bed (rain, waves…), looped and mixed with the music.
    sound_path: Optional[Path] = None
    sound_volume: float = 0.6
    # When the clip is already periodic (image_drift), skip the video
    # crossfade: it would only soften a seam that doesn't exist.
    clip_is_periodic: bool = False
    resolution: str = "1080p"
    # Less repetition: more loop clips of the same scene, played after the
    # first one. "takes" cycles A, B, C, A, B, C…; "day_night" plays each
    # for an equal share of the total (dawn → … → night). Each change is a
    # dissolve of `transition_seconds`.
    extra_clips: list[Path] = field(default_factory=list)
    variety: str = "none"
    transition_seconds: float = 2.0
    # Overlays (see AmbientConfig). Title and watermark ride on pieces that
    # are encoded anyway; a timer re-encodes the final video once.
    overlay_title: str = ""
    title_seconds: float = 8.0
    watermark: str = ""
    watermark_position: str = "bottom_right"
    watermark_opacity: float = 0.6
    timer: str = "none"
    timer_position: str = "top_right"
    # Asked about once a second while each ffmpeg step runs: yes stops the
    # render (RenderStopped), e.g. the scene's Cancel.
    should_stop: Optional[Callable[[], bool]] = None
    # A found loop stretch of the clip (services.loop_point), in the clip's
    # own seconds: the unit loops [loop_in, loop_out) with the dissolve
    # centred on the join. `intro`: the video opens on the clip's own start
    # (clip[0 : unit start]) before the first unit. Single-clip renders
    # only: with extra_clips they are ignored.
    loop_in: Optional[float] = None
    loop_out: Optional[float] = None
    intro: bool = False
    # The last clip second a loop stretch may use, its dissolve included:
    # a take that snaps to its last frame keeps its snapping tail out of the
    # unit and the blend (None: the whole clip).
    loop_usable_end: Optional[float] = None


@dataclass
class AmbientRenderOutputs:
    final_video_path: Path
    thumbnail_path: Path
    unit_path: Path
    unit_seconds: float
    repeats: int
    log: str
    # The finished video's sound (check_final_audio): lufs, true_peak, lra,
    # corrected_db; empty with no sound.
    audio: dict = field(default_factory=dict)


# Shared x264 settings so every tiled piece is bit-compatible for `-c copy`.
_X264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "20", *BT709_TAGS]


_FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _corner_xy(position: str, margin: int) -> str:
    x = f"w-tw-{margin}" if position.endswith("right") else str(margin)
    y = f"h-th-{margin}" if position.startswith("bottom") else str(margin)
    return f"x={x}:y={y}"


def _text_file(out: Path, name: str, text: str) -> Path:
    path = out / name
    path.write_text(text, encoding="utf-8")
    return path


def _text_width(text: str, font: str, size: int) -> float:
    from PIL import ImageFont

    return ImageFont.truetype(font, size).getlength(text)


def fit_lines(text: str, *, font: str, size: int, max_width: float, max_lines: int,
              min_size: int = 12) -> tuple[list[str], int]:
    """Wrap `text` on words into at most `max_lines` lines no wider than
    `max_width`, shrinking the font from `size` until it fits (drawtext
    neither wraps nor fits on its own, so long text would run off the
    frame). A single word too long for a line is kept whole at min_size."""
    words = text.split()
    while True:
        lines: list[str] = []
        for word in words:
            if lines and _text_width(f"{lines[-1]} {word}", font, size) <= max_width:
                lines[-1] = f"{lines[-1]} {word}"
            else:
                lines.append(word)
        fits = len(lines) <= max_lines and all(_text_width(ln, font, size) <= max_width for ln in lines)
        if fits or size <= min_size:
            return lines[:max_lines] if fits else [" ".join(words)], size
        size = max(min_size, int(size * 0.9))


def watermark_filter(out: Path, text: str, *, height: int, position: str, opacity: float,
                     width: Optional[int] = None) -> str:
    """drawtext for a small corner watermark ("" when there's none), shrunk
    to fit one line within the frame."""
    if not text:
        return ""
    width = width or height * 16 // 9
    m = int(height * 0.035)
    lines, size = fit_lines(text, font=_FONT, size=max(12, int(height * 0.032)),
                            max_width=width - 2 * m, max_lines=1, min_size=10)
    tf = _text_file(out, "overlay_watermark.txt", lines[0])
    return (f"drawtext=fontfile={_FONT}:{textfile_arg(tf)}:fontsize={size}:"
            f"fontcolor=white@{opacity:.2f}:shadowcolor=black@{opacity * 0.6:.2f}:shadowx=2:shadowy=2:"
            f"{_corner_xy(position, m)}")


def title_filter(out: Path, text: str, *, height: int, seconds: float,
                 width: Optional[int] = None) -> str:
    """drawtext for a centered title over the first `seconds`, fading in and
    out: wrapped onto up to 3 lines (each centered) and shrunk to fit."""
    if not text or seconds <= 0:
        return ""
    width = width or height * 16 // 9
    lines, size = fit_lines(text, font=_FONT_BOLD, size=max(18, int(height * 0.075)),
                            max_width=width * 0.88, max_lines=3)
    f = min(1.0, seconds / 4)
    alpha = f"if(lt(t,{f:.2f}),t/{f:.2f},if(lt(t,{seconds - f:.2f}),1,max(0,({seconds:.2f}-t)/{f:.2f})))"
    gap = int(size * 1.25)
    top = f"(h-{gap * len(lines)})/2"
    parts = []
    for i, line in enumerate(lines):
        tf = _text_file(out, f"overlay_title_{i}.txt", line)
        parts.append(f"drawtext=fontfile={_FONT_BOLD}:{textfile_arg(tf)}:fontsize={size}:fontcolor=white:"
                     f"shadowcolor=black@0.6:shadowx=3:shadowy=3:x=(w-tw)/2:y={top}+{i * gap}:"
                     f"alpha='{alpha}':enable='lt(t,{seconds:.2f})'")
    return ",".join(parts)


def timer_filter(out: Path, mode: str, *, total: float, height: int, position: str) -> str:
    """drawtext for a countdown / elapsed clock, mm:ss (h:mm:ss from an hour)."""
    if mode not in ("countdown", "elapsed"):
        return ""
    r = f"max(0,{total:.3f}-t)" if mode == "countdown" else "t"
    if total >= 3600:
        expr = (f"%{{eif:trunc({r}/3600):d:1}}:%{{eif:mod(trunc({r}/60),60):d:2}}:"
                f"%{{eif:mod(trunc({r}),60):d:2}}")
    else:
        expr = f"%{{eif:trunc({r}/60):d:2}}:%{{eif:mod(trunc({r}),60):d:2}}"
    tf = _text_file(out, "overlay_timer.txt", expr)
    size, m = max(16, int(height * 0.06)), int(height * 0.04)
    arg = textfile_arg(tf).replace("expansion=none", "expansion=normal")
    return (f"drawtext=fontfile={_FONT_BOLD}:{arg}:fontsize={size}:fontcolor=white@0.9:"
            f"shadowcolor=black@0.6:shadowx=2:shadowy=2:{_corner_xy(position, m)}")


def _encode_normalized(
    src: Path, dst: Path, *, width: int, height: int, slow_factor: float, extra_vf: str = "",
    x264: Optional[list[str]] = None,
) -> str:
    vf = _with_colour(f"{fit_vf(width, height, _probe_size(src), flags='lanczos')},setsar=1", src)
    if slow_factor and abs(slow_factor - 1.0) > 1e-3:
        # Slow the clip down; fps= re-samples so the output stays constant-rate.
        vf += f",setpts={slow_factor:.4f}*PTS"
    vf += f",fps={_r()}"
    if extra_vf:
        vf += "," + extra_vf
    cmd = ["ffmpeg", "-y", "-i", str(src), "-vf", vf, "-an", *(x264 or _X264), "-r", _r(), str(dst)]
    rc, log = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"ffmpeg ambient normalize failed: {log[-2000:]}")
    return log


def _dissolve_expr(cf: float, fps: Optional[float] = None) -> str:
    """`blend` expression for a linear A→B dissolve over `cf` seconds.

    - Weight hits exactly 1 on the *last* dissolve frame (divide by
      cf − 1 frame), so what follows the dissolve continues B with no
      residue of A. Dividing by cf left ~2% of A on the final frame — a
      visible tick at the loop wrap.
    - +0.5 rounds: blend stores float results by truncation, which made
      every mixed frame ~0.5 luma darker than the pure frames around it.
    """
    frame = 1.0 / (fps or _fps())
    span = max(frame, cf - frame)
    w = f"min(T/{span:.5f}\\,1)"
    return f"A*(1-{w})+B*{w}+0.5"


def seamless_unit_graph(*, length: float, crossfade: float, src: str = "0:v", out: str = "v") -> str:
    """filter_complex text for the seamless loop unit (see _make_seamless_unit).
    Separate from the encode so tests can verify the dissolve on decoded
    frames, without encoder keyframes muddying the measurement."""
    cf = crossfade
    return (
        f"[{src}]split=3[a][b][c];"
        f"[a]trim=start={cf:.4f}:end={length - cf:.4f},setpts=PTS-STARTPTS[mid];"
        f"[b]trim=start={length - cf:.4f}:end={length:.4f},setpts=PTS-STARTPTS[tl];"
        f"[c]trim=start=0:end={cf:.4f},setpts=PTS-STARTPTS[hd];"
        f"[tl][hd]blend=all_expr='{_dissolve_expr(cf)}':shortest=1[x];"
        f"[mid][x]concat=n=2:v=1:a=0,format=yuv420p[{out}]"
    )


def loop_unit_graph(*, start_frame: int, end_frame: int, half: int, src: str = "0:v", out: str = "v",
                    fps: Optional[float] = None) -> str:
    """filter_complex text for a loop unit cut from frames [start, end) of a
    longer clip, the dissolve centred on the join (`half` frames each side):

    unit = clip[s+h, e-h)  ++  blend(clip[e-h, e+h) → clip[s-h, s+h))

    The dissolve's midpoint mixes clip[e] with clip[s] (the matched pair),
    the unit is exactly e − s frames, and it wraps onto clip[s+h], where it
    starts. Frame-indexed trims, so nothing rounds onto a neighbouring
    frame. Needs s ≥ h and e + h ≤ the clip's frame count."""
    a, b, h = int(start_frame), int(end_frame), max(0, int(half))
    fps = fps or _fps()
    if h == 0:
        return f"[{src}]trim=start_frame={a}:end_frame={b},setpts=PTS-STARTPTS,format=yuv420p[{out}]"
    cf = 2 * h / fps
    return (
        f"[{src}]split=3[a][b][c];"
        f"[a]trim=start_frame={a + h}:end_frame={b - h},setpts=PTS-STARTPTS[mid];"
        f"[b]trim=start_frame={b - h}:end_frame={b + h},setpts=PTS-STARTPTS[tl];"
        f"[c]trim=start_frame={a - h}:end_frame={a + h},setpts=PTS-STARTPTS[hd];"
        f"[tl][hd]blend=all_expr='{_dissolve_expr(cf, fps)}':shortest=1[x];"
        f"[mid][x]concat=n=2:v=1:a=0,format=yuv420p[{out}]"
    )


def loop_frames(length: float, loop_in: float, loop_out: float, crossfade: float, *,
                fps: Optional[float] = None, usable_end: Optional[float] = None) -> Optional[tuple[int, int, int]]:
    """(start, end, half) frames of a loop stretch in a clip of `length`
    seconds at `fps`, with the dissolve shrunk to the room there is either
    side (and to a quarter of the stretch); None when the stretch is
    unusable (under a second, or outside the clip). `usable_end`: no frame
    from there on is used, the dissolve's far side included (a snapping
    tail)."""
    fps = fps or _fps()
    n = int(math.floor(length * fps + 1e-6))
    if usable_end is not None:
        n = min(n, int(math.floor(max(0.0, usable_end) * fps + 1e-6)))
    a, b = int(round(loop_in * fps)), min(int(round(loop_out * fps)), n)
    if a < 0 or b - a < fps:
        return None
    h = min(int(round(max(0.0, crossfade) * fps / 2.0)), a, n - b, (b - a) // 4)
    return a, b, max(0, h)


def _cut_piece(norm: Path, dst: Path, graph: str, x264: Optional[list[str]] = None) -> str:
    cmd = ["ffmpeg", "-y", "-i", str(norm), "-filter_complex", graph, "-map", "[v]", "-an",
           *(x264 or _X264), "-r", _r(), str(dst)]
    rc, log = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"ffmpeg loop-point piece failed: {log[-2000:]}")
    return log


def _make_seamless_unit(norm: Path, unit: Path, *, length: float, crossfade: float,
                        x264: Optional[list[str]] = None) -> str:
    """Make `norm` loop without a visible cut. Output length = length - crossfade.

    unit = clip[cf, L-cf)  ++  blend(clip[L-cf, L) → clip[0, cf))
    The tail is cross-dissolved into the head with an explicit per-frame
    weight, so the unit ends on (almost exactly) clip[cf) — the frame it
    starts on — and wraps continuously. Uses trims + `blend` with explicit
    rounding rather than `xfade`, whose fade truncates mixed pixels and left
    a one-frame brightness step at the start of every dissolve (measured:
    0.85 vs ~0.03 typical frame-to-frame luma delta)."""
    flt = seamless_unit_graph(length=length, crossfade=crossfade)
    cmd = [
        "ffmpeg", "-y", "-i", str(norm),
        "-filter_complex", flt, "-map", "[v]", "-an",
        *(x264 or _X264), "-r", _r(), str(unit),
    ]
    rc, log = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"ffmpeg loop-unit failed: {log[-2000:]}")
    return log


def _faded_copy(unit: Path, dst: Path, *, unit_len: float, fade_in: float, fade_out: float,
                extra_vf: str = "") -> str:
    parts: list[str] = [extra_vf] if extra_vf else []
    if fade_in > 0:
        parts.append(f"fade=t=in:st=0:d={fade_in:.3f}")
    if fade_out > 0:
        parts.append(f"fade=t=out:st={max(0.0, unit_len - fade_out):.3f}:d={fade_out:.3f}")
    cmd = ["ffmpeg", "-y", "-i", str(unit)]
    if parts:
        cmd += ["-vf", ",".join(parts)]
    cmd += ["-an", *_X264, "-r", _r(), str(dst)]
    rc, log = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"ffmpeg fade piece failed: {log[-2000:]}")
    return log


def _frame_count(path: Path) -> int:
    """How many pictures a video holds, counted, not worked out from its length."""
    rc, said = _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                     "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)])
    text = said.strip().split("\n")[0].strip().rstrip(",") if said.strip() else ""
    if rc != 0 or not text.isdigit() or int(text) < 1:
        raise RuntimeError(f"{path.name} holds no readable picture: {said[-500:]}")
    return int(text)


def _end_piece(unit: Path, dst: Path, *, unit_frames: int, frames: int,
               fade_in: float, fade_out: float, extra_vf: str = "") -> str:
    """The last `frames` of the tiled video, i.e. the unit (twice over if
    needed) cut to that, with the fade-out ending exactly at its end."""
    return _end_piece_from([unit] * (1 if frames <= unit_frames else 2), dst, frames=frames,
                           fade_in=fade_in, fade_out=fade_out, extra_vf=extra_vf)


# Equal-power (quarter-sine) curves for every audio crossfade. The two sides
# of a seam are different stretches of sound (the bed's tail vs its head, or
# two separately generated parts), i.e. uncorrelated, so a linear ("tri")
# fade sums to half power mid-overlap: a ~3 dB dip you can hear on steady
# beds like rain or a waterfall, once per loop for the whole video.
AUDIO_XFADE_CURVES = "c1=qsin:c2=qsin"

# Loop units are written as uncompressed PCM (.wav), not AAC: an AAC file
# carries encoder padding at its edges, and `-stream_loop` replays it on
# every pass, so an AAC unit drops out for ~10–30 ms at each loop point.
# PCM loops sample-exactly. Float, because an equal-power seam can peak up
# to ~3 dB above the source on a brickwalled master and 16-bit would clip it
# (volume is applied later, in _tile_and_mux). Render scratch, deleted after.
AUDIO_UNIT_CODEC = ("-c:a", "pcm_f32le")


class EmptyAudioUnit(RuntimeError):
    """The audio unit came out shorter than it must be (a header with no
    samples, say). Looping it would never reach the video's length."""


# A unit must hold at least this share of what it was asked for.
AUDIO_UNIT_MIN_SHARE = 0.98
# A bed shorter than this is treated as empty and never looped.
AUDIO_UNIT_EMPTY_SECONDS = 0.05


def _audio_unit_ok(dst: Path, expected: float) -> float:
    """dst's decoded length when it holds at least AUDIO_UNIT_MIN_SHARE of
    `expected` seconds and is not empty, else 0."""
    if not dst.exists():
        return 0.0
    got = _probe_duration(dst)
    if got < AUDIO_UNIT_EMPTY_SECONDS or got < expected * AUDIO_UNIT_MIN_SHARE:
        return 0.0
    return got


def _watched_failure(rc: int, log: str, what: str) -> None:
    """Raise for a watched run that stalled (RenderStalled) or was cancelled
    (RenderStopped); other failures are left to the caller."""
    if rc == -3:
        raise RenderStalled(f"{what} stalled: ffmpeg made no progress for {STALL_SECONDS:.0f} s")
    if rc == -2:
        raise RenderStopped("cancelled")


def _audio_transcode(src: Path, dst: Path, *, fade: float = 0.0, length: float = 0.0) -> str:
    """src as a PCM unit, with an optional fade at both ends."""
    cmd = ["ffmpeg", "-y", "-i", str(src), "-vn"]
    if fade > 0 and length > 2 * fade:
        cmd += ["-af", f"afade=t=in:st=0:d={fade:.3f},afade=t=out:st={length - fade:.3f}:d={fade:.3f}"]
    cmd += [*AUDIO_UNIT_CODEC, str(dst)]
    rc, log = _run(cmd, stall=STALL_SECONDS)
    _watched_failure(rc, log, f"the audio unit from {src.name}")
    if rc != 0:
        raise RuntimeError(f"ffmpeg audio unit failed: {log[-2000:]}")
    return log


def _crossfade_unit(src: Path, dst: Path, cf: float) -> str:
    flt = (
        f"[0:a]asetpts=PTS-STARTPTS,atrim=start={cf:.3f},asetpts=PTS-STARTPTS[body];"
        f"[1:a]asetpts=PTS-STARTPTS,atrim=end={cf:.3f},asetpts=PTS-STARTPTS[head];"
        f"[body][head]acrossfade=d={cf:.3f}:{AUDIO_XFADE_CURVES}[a]"
    )
    cmd = [
        "ffmpeg", "-y", "-i", str(src), "-i", str(src),
        "-filter_complex", flt, "-map", "[a]",
        *AUDIO_UNIT_CODEC, str(dst),
    ]
    rc, log = _run(cmd, stall=STALL_SECONDS)
    _watched_failure(rc, log, f"the audio unit from {src.name}")
    if rc != 0:
        raise RuntimeError(f"ffmpeg audio unit failed: {log[-2000:]}")
    return log


def _make_seamless_audio_unit(music: Path, dst: Path, *, crossfade: float,
                              loops: bool = True) -> tuple[str, float]:
    """Same trick for audio: crossfade the bed's tail into its own head so the
    file loops cleanly. `dst` should be a .wav (see AUDIO_UNIT_CODEC).
    Returns (log, unit_seconds).

    The unit is source[cf:] with its last `cf` seconds crossfaded into
    source[:cf], so it ends on the sample just before the one it starts on.
    Both cuts are at the same time `cf` in the decoded audio. The container's
    reported duration is never used as a cut point: for MP3/AAC it counts
    encoder delay and padding the decoder drops (ElevenLabs' 30 s MP3 probes
    as 30.04 s), and cutting there replayed or skipped 10–50 ms at every loop
    point — a click on tonal music.

    With `loops=False` (a bed at least as long as the video, so it is never
    replayed) the bed is only transcoded.

    The unit's length is always checked. Some ffmpeg builds make an empty
    file (a WAV header, no samples) from the crossfade graph on certain
    PCM/FLAC beds while still exiting 0; looping that forever would hang the
    mux. Then the crossfade is retried from an MP3 copy of the bed, then the
    bed is used with a short fade at both ends, and if the unit is still
    short EmptyAudioUnit is raised."""
    length = _probe_duration(music)
    if length <= 0:
        raise RuntimeError("music bed has no readable duration")
    cf = min(crossfade, max(0.0, length / 3.0))
    logs: list[str] = []
    if not loops or cf < 0.05:
        # Never replayed, or too short to crossfade meaningfully: transcode as-is.
        logs.append(_audio_transcode(music, dst))
        got = _audio_unit_ok(dst, length)
        if got:
            return "\n".join(logs), got
    else:
        try:
            logs.append(_crossfade_unit(music, dst, cf))
            got = _audio_unit_ok(dst, length - cf)
        except RenderStalled as e:
            # The watchdog's one retry: the crossfade again, from an MP3 copy.
            logs.append(f"audio watchdog: {e}; retrying from an MP3 copy of the bed")
            got = 0.0
        if got:
            return "\n".join(logs), got
        # Retry the crossfade from an MP3 copy of the bed.
        mp3 = dst.with_name(dst.stem + "_src.mp3")
        try:
            rc, log = _run(["ffmpeg", "-y", "-i", str(music), "-vn", "-c:a", "libmp3lame",
                            "-q:a", "2", str(mp3)], stall=STALL_SECONDS)
            _watched_failure(rc, log, f"the MP3 copy of {music.name}")
            logs.append(log)
            if rc == 0:
                mlen = _probe_duration(mp3)
                mcf = min(crossfade, max(0.0, mlen / 3.0))
                if mlen > 0 and mcf >= 0.05:
                    logs.append(_crossfade_unit(mp3, dst, mcf))
                    got = _audio_unit_ok(dst, mlen - mcf)
                    if got:
                        return "\n".join(logs), got
        finally:
            mp3.unlink(missing_ok=True)
    # Last resort: the bed itself, faded in and out so its loop point is
    # a soft dip rather than a click.
    fade = min(1.0, length / 4.0) if loops else 0.0
    logs.append(_audio_transcode(music, dst, fade=fade, length=length))
    got = _audio_unit_ok(dst, length)
    if got:
        return "\n".join(logs), got
    raise EmptyAudioUnit(
        f"audio unit from {music.name} is empty or short "
        f"({_probe_duration(dst) if dst.exists() else 0:.2f}s of {length:.2f}s)"
    )


def _mux_timeout(total: float) -> float:
    """How long the final mux may take: 3× the video plus 10 minutes."""
    return 3.0 * max(0.0, total) + 600.0


def _tile_and_mux(
    pieces: list[Path],
    out: Path,
    *,
    total: float,
    music_unit: Optional[Path],
    music_volume: float,
    fade: float,
    sound_unit: Optional[Path] = None,
    sound_volume: float = 0.6,
    video_vf: str = "",
    music_gain_db: float = 0.0,
    sound_gain_db: float = 0.0,
    mix_gain_db: float = 0.0,
) -> str:
    """The tiled video with its beds: each bed looped, levelled
    (`*_gain_db`, from level_beds), limited on its own (BED_LIMIT_DB), at
    its volume and the mix's make-up gain (`mix_gain_db`, from aim_mix),
    mixed, limited (MIX_LIMIT) and faded. Watched for stalls
    (RenderStalled) and Cancel."""
    # A timer changes every frame, so the tiled video is re-encoded once;
    # otherwise it is stream-copied.
    vcodec = ["-vf", video_vf, *_X264, "-r", _r()] if video_vf else ["-c:v", "copy"]
    listfile = out.parent / "ambient_concat.txt"
    listfile.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in pieces) + "\n", encoding="utf-8"
    )
    cmd: list[str] = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile)]
    # Each audio bed (music, nature sound) loops forever at its own volume;
    # with both, they're mixed. Fades apply to the mix.
    beds = [(p, g, v * 10 ** (mix_gain_db / 20.0))
            for p, v, g in ((music_unit, max(0.0, min(1.0, music_volume)), music_gain_db),
                            (sound_unit, max(0.0, min(1.0, sound_volume)), sound_gain_db))
            if p is not None]
    bed_limit = 10 ** (BED_LIMIT_DB / 20.0)
    for bed, _, _ in beds:
        # -stream_loop -1 on an empty input never reaches -t: refuse it.
        if not bed.exists() or _probe_duration(bed) < AUDIO_UNIT_EMPTY_SECONDS:
            raise EmptyAudioUnit(f"audio bed {bed.name} is empty; refusing to loop it")
    if beds:
        chains: list[str] = []
        for i, (bed, gain, vol) in enumerate(beds, start=1):
            cmd += ["-stream_loop", "-1", "-i", str(bed)]
            chains.append(f"[{i}:a]volume={gain:.2f}dB,alimiter=limit={bed_limit:.4f}:level=false,"
                          f"volume={max(0.0, vol):.4f}[b{i}]")
        fades = []
        if fade > 0:
            fades = [f"afade=t=in:st=0:d={fade:.3f}",
                     f"afade=t=out:st={max(0.0, total - fade):.3f}:d={fade:.3f}"]
        post = ",".join([f"alimiter=limit={MIX_LIMIT}:level=false", *fades])
        if len(beds) == 1:
            graph = ";".join(chains) + f";[b1]{post}[a]"
        else:
            # normalize=0: keep each bed at the volume the user set.
            graph = ";".join(chains) + f";[b1][b2]amix=inputs=2:duration=longest:normalize=0,{post}[a]"
        cmd += [
            "-filter_complex", graph,
            "-map", "0:v:0", "-map", "[a]",
            *vcodec, "-c:a", "aac", "-b:a", "192k",
        ]
    else:
        cmd += ["-map", "0:v:0", *vcodec, "-an"]
    cmd += ["-t", f"{total:.3f}", "-movflags", "+faststart", str(out)]
    rc, log = _run(cmd, timeout=_mux_timeout(total), stall=STALL_SECONDS)
    _watched_failure(rc, log, "the final mix")
    if rc != 0:
        raise RuntimeError(f"ffmpeg ambient mux failed: {log[-2000:]}")
    return log


def _loudness(src: Path, *, silence: bool = False, timeout: Optional[float] = None,
              pre: str = "") -> dict:
    """EBU R128 of a file's sound: I (LUFS), LRA (LU), TP (dBFS true peak),
    None where it can't be measured. With `silence`, also "silences": the
    (start, length) of each stretch of SILENCE_SECONDS or more below
    SILENCE_FLOOR_DB. `pre` is a filter chain applied before measuring (the
    sound as it would be after a correction)."""
    from .audio_mix import parse_ebur128

    af = (f"{pre}," if pre else "") + "ebur128=peak=true:framelog=quiet"
    if silence:
        af += f",silencedetect=noise={SILENCE_FLOOR_DB:g}dB:d={SILENCE_SECONDS:g}"
    rc, log = _run(["ffmpeg", "-nostats", "-i", str(src), "-vn", "-af", af, "-f", "null", "-"],
                   timeout=timeout, stall=STALL_SECONDS)
    _watched_failure(rc, log, f"measuring {src.name}")
    out = parse_ebur128(log) if rc == 0 else {"I": None, "LRA": None, "TP": None}
    if silence:
        starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[\d.]+)", log)]
        lengths = [float(x) for x in re.findall(r"silence_duration:\s*([\d.]+)", log)]
        # A stretch still silent at the end has a start and no duration.
        out["silences"] = [(st, lengths[i] if i < len(lengths) else None) for i, st in enumerate(starts)]
    return out


def level_beds(beds: list[tuple[str, Optional[Path]]]) -> tuple[list[float], list[Optional[float]], list[str]]:
    """The gain (dB) that brings each bed's unit to BED_TARGET_LUFS (raised
    by at most BED_MAX_GAIN_DB), each bed's level after it (None for a bed
    not given), and log lines. A bed quieter than BED_SIGNAL_FLOOR_LUFS (or
    unmeasurable) has no real sound: NoAudioSignal, before anything is
    mixed."""
    gains: list[float] = []
    levels: list[Optional[float]] = []
    logs: list[str] = []
    for name, unit in beds:
        if unit is None:
            gains.append(0.0)
            levels.append(None)
            continue
        m = _loudness(unit)
        level = m.get("I")
        if level is None or level < BED_SIGNAL_FLOOR_LUFS:
            heard = "no measurable sound" if level is None else f"{level:.1f} LUFS"
            raise NoAudioSignal(f"The {name} has no real sound in it ({heard}, below "
                                f"{BED_SIGNAL_FLOOR_LUFS:g} LUFS); make it again or choose another. "
                                "Nothing was rendered.")
        gain = min(BED_TARGET_LUFS - level, BED_MAX_GAIN_DB)
        # Its own limiter takes off loudness too (most of it, on a quiet bed
        # whose loudness is in its snaps): measured after it, and made up
        # once within the cap.
        after = _limited_level(unit, gain)
        if after is not None and after < BED_TARGET_LUFS - 0.5 and gain < BED_MAX_GAIN_DB:
            gain = min(gain + BED_TARGET_LUFS - after, BED_MAX_GAIN_DB)
            after = _limited_level(unit, gain)
        after = level + gain if after is None else after
        gains.append(gain)
        levels.append(after)
        capped = f", capped at +{BED_MAX_GAIN_DB:g} dB" if gain >= BED_MAX_GAIN_DB and after < BED_TARGET_LUFS - 0.5 else ""
        logs.append(f"loudness: {name} bed {level:.1f} LUFS -> {after:.1f} LUFS ({gain:+.1f} dB, "
                    f"limited at {BED_LIMIT_DB:g} dBFS{capped})")
    return gains, levels, logs


def _limited_level(unit: Path, gain: float) -> Optional[float]:
    """A bed's loudness at `gain` after its own limiter (BED_LIMIT_DB), as
    _tile_and_mux plays it."""
    limit = 10 ** (BED_LIMIT_DB / 20.0)
    return _loudness(unit, pre=f"volume={gain:.2f}dB,alimiter=limit={limit:.4f}:level=false").get("I")


def aim_mix(beds: list[tuple[Optional[float], float]]) -> tuple[float, Optional[str]]:
    """The make-up gain (dB, at most MIX_MAX_MAKEUP_DB) that brings the mix
    of the levelled beds, each (level after levelling, volume setting), to
    MIX_TARGET_LUFS: the volume settings set the balance, not the loudness.
    The beds are taken as unrelated sounds (their powers add). 0 with no
    bed heard."""
    power = sum(10 ** ((level + 20 * math.log10(vol)) / 10.0)
                for level, vol in beds if level is not None and vol > 0)
    if power <= 0:
        return 0.0, None
    expected = 10 * math.log10(power)
    gain = min(MIX_TARGET_LUFS - expected, MIX_MAX_MAKEUP_DB)
    return gain, f"loudness: the beds at their volumes mix to about {expected:.1f} LUFS; {gain:+.1f} dB to the target"


def _silence_message(what: str, silences: list, outcome: str) -> str:
    start, length = silences[0]
    at = f"{int(start // 60)}:{int(start % 60):02d}"
    took = f"{length:.1f} s" if length is not None else "to the end"
    return (f"{what} goes silent for {took} at {at} ({len(silences)} silent stretch(es) of "
            f"{SILENCE_SECONDS:g} s or more). {outcome}")


def check_bed_gaps(name: str, unit: Path, gain_db: float) -> None:
    """A bed heard on its own, at `gain_db` (its levelling, volume and the
    mix's make-up together): a silent stretch in it is one in the finished
    video, so it fails here (NoAudioSignal), before the long final mix."""
    m = _loudness(unit, silence=True, pre=f"volume={gain_db:.2f}dB")
    silences = m.get("silences") or []
    if silences:
        raise NoAudioSignal(_silence_message(f"The {name} bed", silences,
                                             "Make it again or choose another. Nothing was rendered."))


def _mix_ok(m: dict) -> bool:
    level, peak = m.get("I"), m.get("TP")
    return (level is not None and abs(level - MIX_TARGET_LUFS) <= MIX_TOLERANCE_LU
            and (peak is None or peak <= MIX_MAX_TRUE_PEAK))


def _correction(m: dict) -> tuple[float, float]:
    """The correction for a mix outside the target: a gain (to the loudness
    target, only when the loudness is off) and the limiter ceiling in dBFS.

    The ceiling is MIX_LIMIT_DB, lowered on a true-peak miss by how far the
    encoded peak overshot it, plus half a dB, so that the re-encoded peak
    lands at or below MIX_MAX_TRUE_PEAK. A gain alone can't fix a peak miss:
    raising a mix that is quiet and peaky only raises the peak."""
    level, peak = float(m["I"]), m.get("TP")
    gain = 0.0 if abs(level - MIX_TARGET_LUFS) <= MIX_TOLERANCE_LU else MIX_TARGET_LUFS - level
    ceiling = MIX_LIMIT_DB
    if peak is not None and float(peak) > MIX_MAX_TRUE_PEAK:
        overshoot = max(0.0, float(peak) - MIX_LIMIT_DB)
        ceiling = max(MIX_LIMIT_FLOOR_DB, min(MIX_LIMIT_DB, MIX_MAX_TRUE_PEAK - overshoot - 0.5))
    return gain, ceiling


def check_final_audio(final: Path, total: float, *, raised_db: float = 0.0) -> tuple[dict, list[str]]:
    """The finished video's sound: no silence of SILENCE_SECONDS or more
    (NoAudioSignal), loudness within MIX_TOLERANCE_LU of MIX_TARGET_LUFS
    and true peak at or below MIX_MAX_TRUE_PEAK, corrected in place (the
    picture is copied) when not.

    The correction is a gain and a limiter. The mix was already raised by
    `raised_db` (aim_mix's make-up); the two together raise it by at most
    MIX_MAX_MAKEUP_DB, so a quiet, snappy bed keeps its snaps and ends under
    the target. When the encoded peak still misses, the correction is tried
    again (from the mix, at most CORRECTION_RETRIES more times) with the
    limiter lowered by the measured overshoot, and then turned down until
    the peak is in range (at most TURN_DOWN_TRIES times; still over, the
    render fails): a peak over is never kept. A render left quieter
    than the window gets "warning" in the report. Returns the report (I,
    TP, LRA, corrected_db, warning) and log lines."""
    logs: list[str] = []
    timeout = _mux_timeout(total)
    m = _loudness(final, silence=True, timeout=timeout)
    silences = m.pop("silences", [])
    if silences:
        raise NoAudioSignal(_silence_message("The finished video's sound", silences, "The render was not kept."))
    report = {"lufs": m.get("I"), "true_peak": m.get("TP"), "lra": m.get("LRA"), "corrected_db": 0.0,
              "warning": None}
    if m.get("I") is None:
        logs.append("loudness: the final mix could not be measured; left as mixed")
        return report, logs
    room = max(0.0, MIX_MAX_MAKEUP_DB - max(0.0, raised_db))
    if not _mix_ok(m):
        gain, ceiling = _correction(m)
        gain = min(gain, room)
        if gain != 0.0 or ceiling != MIX_LIMIT_DB or (m.get("TP") or -99.0) > MIX_MAX_TRUE_PEAK:
            m = _correct(final, total, m, gain, ceiling, room, logs, report)
    level = report["lufs"]
    if level is not None and level < MIX_TARGET_LUFS - MIX_TOLERANCE_LU:
        report["warning"] = "quiet"
        raised = max(0.0, raised_db) + max(0.0, report["corrected_db"])
        logs.append(f"loudness: left at {level} LUFS, under the target: the mix raised by {raised:+.1f} dB "
                    f"(at most +{MIX_MAX_MAKEUP_DB:g}) to keep the beds' character")
    elif not _mix_ok(m):
        report["warning"] = "peak" if (m.get("TP") or -99.0) > MIX_MAX_TRUE_PEAK else "loud"
    logs.append(f"loudness: final mix {report['lufs']} LUFS (target {MIX_TARGET_LUFS:g} "
                f"+/-{MIX_TOLERANCE_LU:g}), true peak {report['true_peak']} dBTP, LRA {report['lra']} LU")
    return report, logs


# The correction is tried this many more times when its encoded peak still
# misses, each with the limiter lowered by the overshoot; then turned down
# by the remaining overshoot, at most TURN_DOWN_TRIES times. A peak still
# over after that fails the render: it is never kept.
CORRECTION_RETRIES = 2
TURN_DOWN_TRIES = 3


def _correct(final: Path, total: float, m: dict, gain: float, ceiling: float, room: float,
             logs: list[str], report: dict) -> dict:
    """check_final_audio's correction of `final` in place; returns the
    corrected file's measurement and fills `report`."""
    timeout = _mux_timeout(total)
    fixed = final.with_name(final.stem + "_level" + final.suffix)
    before = m
    cut = 0.0  # the last resort: turned down by the remaining overshoot
    last = CORRECTION_RETRIES + TURN_DOWN_TRIES
    for attempt in range(last + 1):
        limit = 10 ** (ceiling / 20.0)
        chain = f"volume={gain:.2f}dB,alimiter=limit={limit:.4f}:level=false"
        if cut == 0.0:
            # The limiter also takes off loudness (all of it, on a quiet mix
            # whose loudness is in its snaps): measure the limited sound and
            # make that up in the gain, within the room left.
            probe = _loudness(final, timeout=timeout, pre=chain)
            if probe.get("I") is not None and (
                    gain != 0.0 or abs(probe["I"] - MIX_TARGET_LUFS) > MIX_TOLERANCE_LU):
                gain = min(gain + MIX_TARGET_LUFS - float(probe["I"]), room)
        applied = gain - cut
        rc, log = _run(["ffmpeg", "-y", "-i", str(final), "-map", "0", "-c:v", "copy",
                        "-af", f"volume={applied:.2f}dB,alimiter=limit={limit:.4f}:level=false",
                        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(fixed)],
                       timeout=timeout, stall=STALL_SECONDS)
        _watched_failure(rc, log, "the loudness correction")
        if rc != 0:
            raise RuntimeError(f"ffmpeg loudness correction failed: {log[-2000:]}")
        m = _loudness(fixed, timeout=timeout)
        logs.append(f"loudness: final mix {before['I']:.1f} LUFS, peak {before.get('TP')} dBTP; "
                    f"{'corrected' if attempt == 0 else 'tried again'} by {applied:+.1f} dB, "
                    f"limited at {ceiling:.1f} dBFS -> {m.get('I')} LUFS, peak {m.get('TP')} dBTP")
        peak = m.get("TP")
        if peak is None or float(peak) <= MIX_MAX_TRUE_PEAK:
            break
        if attempt == last:
            fixed.unlink(missing_ok=True)
            raise RuntimeError(f"The finished sound still peaks at {peak} dBTP, over {MIX_MAX_TRUE_PEAK:g} "
                               f"dBTP, after {last + 1} loudness corrections. The render was not kept.")
        overshoot = float(peak) - ceiling
        if attempt < CORRECTION_RETRIES and ceiling > MIX_LIMIT_FLOOR_DB:
            ceiling = max(MIX_LIMIT_FLOOR_DB, MIX_MAX_TRUE_PEAK - overshoot - 0.5)
        else:
            cut += float(peak) - MIX_MAX_TRUE_PEAK + 0.5
    os.replace(fixed, final)
    report.update(lufs=m.get("I"), true_peak=m.get("TP"), lra=m.get("LRA"), corrected_db=round(applied, 2))
    if not _mix_ok(m):
        logs.append(f"loudness: still outside the target after the correction ({m.get('I')} LUFS, "
                    f"peak {m.get('TP')} dBTP)")
    return m


def _transition_piece(a: Path, b: Path, dst: Path, *, b_frames: int, dissolve: float,
                      a_offset: int = 0) -> str:
    """`b` played from its start for `b_frames` frames, starting as `a` (from
    frame `a_offset`, where the previous piece left a) and dissolving into
    `b` over `dissolve` seconds.

    It starts exactly where the previous piece left off and, when that is
    b's full length, ends on b's last frame, where the next play of b
    starts, so it drops into the stream-copied tiling with no cut on either
    side."""
    flt = (
        f"[0:v]trim=start_frame={a_offset}:end_frame={a_offset + b_frames},setpts=PTS-STARTPTS[a];"
        f"[1:v]trim=end_frame={b_frames},setpts=PTS-STARTPTS[b];"
        f"[a][b]blend=all_expr='{_dissolve_expr(dissolve)}':shortest=1,format=yuv420p[v]"
    )
    cmd = ["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(a), "-i", str(b),
           "-filter_complex", flt, "-map", "[v]", "-an", *_X264, "-r", _r(), str(dst)]
    rc, log = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"ffmpeg ambient transition failed: {log[-2000:]}")
    return log


def _end_piece_from(sources: list[Path], dst: Path, *, frames: int,
                    fade_in: float, fade_out: float, extra_vf: str = "") -> str:
    """`sources` played back to back, cut to `frames`, with the fades."""
    n, length = len(sources), frames / _fps()
    flt = "".join(f"[{i}:v]" for i in range(n)) + (f"concat=n={n}:v=1:a=0," if n > 1 else "")
    # By frame count: a duration rounded to the millisecond (6.4667 s → 6.467)
    # let one more frame through, the faded-to-black one after the fade-out.
    flt += f"trim=end_frame={max(1, frames)},setpts=PTS-STARTPTS"
    if extra_vf:
        flt += "," + extra_vf
    if fade_in > 0:
        flt += f",fade=t=in:st=0:d={fade_in:.3f}"
    if fade_out > 0:
        flt += f",fade=t=out:st={max(0.0, length - fade_out):.3f}:d={fade_out:.3f}"
    cmd = ["ffmpeg", "-y"]
    for src in sources:
        cmd += ["-i", str(src)]
    cmd += ["-filter_complex", flt + "[v]", "-map", "[v]", "-an", *_X264, "-r", _r(), str(dst)]
    rc, log = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"ffmpeg end piece failed: {log[-2000:]}")
    return log


def variety_slots(lengths: list[int], total: int) -> list[int]:
    """Mix of takes: which unit plays in each slot, A, B, C, A, B, C… until
    `total` is covered (the pattern repeats every sum(lengths))."""
    slots: list[int] = []
    covered, v = 0, 0
    while covered < total:
        slots.append(v)
        covered += lengths[v]
        v = (v + 1) % len(lengths)
    return slots


# A piece of the tiling: ("unit", v, len) a full play of unit v ·
# ("part", v, len) unit v from its start, cut short · ("trans", p, o, v, len)
# unit v from its start, dissolving in from unit p played from frame o.
# Every length is in frames, so the pieces add up to the video exactly.
Piece = tuple


def variety_plan(variety: str, lengths: list[int], total: int) -> list[Piece]:
    """The pieces that cover `total` for a multi-variant scene, in frames.

    Day to night gives each variation total/K, to the frame: its block is whole
    plays of its unit, the last one cut at the boundary, and the next
    variation dissolves in from where that cut left off. So every time of
    day appears, even when total is shorter than all the loops together."""
    pieces: list[Piece] = []
    if variety != "day_night":
        prev: Optional[int] = None
        for v in variety_slots(lengths, total):
            pieces.append(("unit", v, lengths[v]) if prev is None else ("trans", prev, 0, v, lengths[v]))
            prev = v
        return pieces
    k = len(lengths)
    t, prev, phase = 0, None, 0
    for v in range(k):
        end = round(Fraction(total * (v + 1), k))
        first = True
        while t < end:
            length = min(lengths[v], end - t)
            full = length == lengths[v]
            if first and prev is not None:
                pieces.append(("trans", prev, phase, v, length))
            else:
                pieces.append(("unit", v, lengths[v]) if full else ("part", v, length))
            t += length
            phase = 0 if full else length
            first = False
        prev = v
    return pieces


def _variety_pieces(units: list[Path], lengths: list[int], out: Path, *, variety: str,
                    total: int, fade: float, dissolve: float, title_vf: str = "",
                    title_seconds: float = 0.0) -> tuple[list[Path], list[str]]:
    """Files that cover exactly `total` frames for a multi-variant scene
    (see variety_plan; `lengths` in frames too). Transitions and cut-short plays are encoded once each;
    whole plays of a unit are stream-copied."""
    logs: list[str] = []
    made: dict[tuple, Path] = {}
    pieces: list[Path] = []
    plens: list[int] = []
    for spec in variety_plan(variety, lengths, total):
        length = spec[-1]
        if spec[0] == "unit":
            path = units[spec[1]]
        else:
            if spec not in made:
                dst = out / f"ambient_{'_'.join(str(x) for x in spec)}.mp4"
                if spec[0] == "part":
                    logs.append(_end_piece_from([units[spec[1]]], dst, frames=length, fade_in=0.0, fade_out=0.0))
                else:
                    _, p, o, v, _ = spec
                    cf = max(0.1, min(dissolve, length / _fps() / 2))
                    logs.append(_transition_piece(units[p], units[v], dst, b_frames=length, dissolve=cf,
                                                  a_offset=o))
                made[spec] = dst
            path = made[spec]
        pieces.append(path)
        plens.append(length)

    # The end piece: the last piece cut to what's left (with the fade-out
    # ending at `total`), absorbing the piece before it if too little is left.
    remainder = total - sum(plens[:-1])
    tail_from = len(pieces) - 1
    if tail_from >= 1 and remainder < _full_fade(fade):
        tail_from -= 1
        remainder += plens[tail_from]
    # The title can outlast the first piece: the opening spans as many
    # pieces as it needs; if that reaches the end piece, it is all one piece.
    n_head = 1
    if title_vf:
        while n_head < len(plens) and sum(plens[:n_head]) < _at_least(title_seconds):
            n_head += 1
        if n_head > tail_from:
            tail_from, remainder = 0, total
    head_in_tail = tail_from == 0
    end = out / "ambient_tail.mp4"
    logs.append(_end_piece_from(pieces[tail_from:], end, frames=remainder,
                                fade_in=fade if head_in_tail else 0.0, fade_out=fade,
                                extra_vf=title_vf if head_in_tail else ""))
    body = pieces[:tail_from]
    if body and (fade > 0 or title_vf):
        head = out / "ambient_head.mp4"
        logs.append(_end_piece_from(body[:n_head], head, frames=sum(plens[:n_head]), fade_in=fade,
                                    fade_out=0.0, extra_vf=title_vf))
        body = [head, *body[n_head:]]
    return [*body, end], logs


def _at_least(seconds: float) -> int:
    """The fewest whole frames that last `seconds`."""
    return max(0, math.ceil(seconds * _fps() - 1e-6))


def _full_fade(fade: float) -> int:
    """The fewest frames an end piece needs to hold its fade-out."""
    return _at_least(fade + 0.5)


def _single_unit_pieces(unit: Path, unit_frames: int, out: Path, *, total: int,
                        fade_seconds: float, logs: list[str], title_vf: str = "",
                        title_seconds: float = 0.0, intro: Optional[Path] = None,
                        intro_frames: int = 0) -> tuple[list[Path], int, float]:
    """Pieces covering exactly `total` frames for one loop unit (after
    `intro`, when given: the clip's own opening, which leads straight into
    the unit)."""
    if intro is not None and intro_frames > 0:
        return _intro_unit_pieces(unit, unit_frames, out, total=total, fade_seconds=fade_seconds, logs=logs,
                                  title_vf=title_vf, title_seconds=title_seconds, intro=intro,
                                  intro_frames=intro_frames)
    # Tile plan. The pieces cover exactly `total`: head (fade-in), plain
    #    units, and an end piece cut to the remaining time whose fade-out
    #    ends at `total`. (Fading the last full unit instead got cut off
    #    whenever repeats × unit overshot total.)
    fade = max(0.0, min(fade_seconds, unit_frames / _fps() / 2.5, total / _fps() / 2.5))
    full, remainder = divmod(total, unit_frames)
    if remainder == 0:  # lands on a unit boundary
        full, remainder = full - 1, unit_frames
    if full >= 1 and remainder < _full_fade(fade):
        # Too little left for a full fade: the end piece absorbs one unit.
        full, remainder = full - 1, remainder + unit_frames
    repeats = full + 1
    if full == 0:
        single = out / "ambient_single.mp4"
        logs.append(_end_piece(unit, single, unit_frames=unit_frames, frames=remainder, fade_in=fade, fade_out=fade,
                               extra_vf=title_vf))
        pieces = [single]
    else:
        end = out / "ambient_tail.mp4"
        logs.append(_end_piece(unit, end, unit_frames=unit_frames, frames=remainder, fade_in=0.0, fade_out=fade))
        # The title can outlast one unit: the opening piece is then that
        # many units, encoded once.
        n = max(1, math.ceil(_at_least(title_seconds) / unit_frames)) if title_vf else 1
        if n > full:
            # The title runs into the end piece (a short video): one piece.
            single = out / "ambient_single.mp4"
            logs.append(_end_piece_from([unit] * math.ceil(total / unit_frames), single, frames=total,
                                        fade_in=fade, fade_out=fade, extra_vf=title_vf))
            pieces = [single]
        elif fade > 0 or title_vf:
            head = out / "ambient_head.mp4"
            logs.append(_end_piece_from([unit] * n, head, frames=n * unit_frames, fade_in=fade,
                                        fade_out=0.0, extra_vf=title_vf))
            pieces = [head, *([unit] * (full - n)), end]
        else:
            pieces = [*([unit] * full), end]
    return pieces, repeats, fade


# Grain pulse. At _X264 (veryfast, crf 20) a still, grainy picture keeps
# its grain on the keyframe each tiled unit starts with and smooths it away
# in the frames after, so the loop "breathes" at every repeat (measured on a
# real rain take: 16-18x a normal frame step at each join; moving scenes
# ~1.2x). A unit whose own wrap (last frame → first) steps more than
# GRAIN_PULSE_RATIO times its median step is rebuilt from the source with
# grain kept (_X264_GRAIN: 3.4-4.4x on the rain take, at ~3.7x the bytes),
# so most scenes keep today's size.
GRAIN_PULSE_RATIO = 3.0
_X264_GRAIN = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "21",
               "-tune", "grain", *BT709_TAGS]
_STEP_FLOOR = 0.02  # grey levels: a frozen picture's median step is ~0


def unit_wrap_ratio(unit: Path, *, width: int = 320, height: int = 180) -> float:
    """Step across the unit's own wrap (its last frame → its first, what
    every tiled repeat shows) over its median frame-to-frame step, on grey
    frames. 0.0 when it can't be decoded."""
    rc, raw = _run_bytes(["ffmpeg", "-v", "error", "-i", str(unit), "-vf",
                          f"scale={width}:{height},format=gray", "-f", "rawvideo", "-"])
    n = width * height
    if rc != 0 or len(raw) < 3 * n:
        return 0.0
    frames = [raw[i:i + n] for i in range(0, len(raw) - n + 1, n)]

    def step(a: bytes, b: bytes) -> float:
        return sum(abs(x - y) for x, y in zip(a[::7], b[::7], strict=True)) / len(a[::7])

    steps = sorted(step(a, b) for a, b in zip(frames, frames[1:], strict=False))
    med = max(steps[len(steps) // 2], _STEP_FLOOR)
    return step(frames[-1], frames[0]) / med


def _run_bytes(cmd: list[str]) -> tuple[int, bytes]:
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return -1, b""
    return p.returncode, p.stdout


def _build_unit(clip: Path, norm: Path, unit: Path, *, width: int, height: int, slow_factor: float,
                extra_vf: str, crossfade: float, logs: list[str], label: str = "",
                stretch: Optional[dict] = None) -> float:
    """Normalize `clip` and make its seamless unit; rebuilt with grain kept
    when the unit pulses at its wrap (see GRAIN_PULSE_RATIO). Returns the
    normalized length.

    `stretch`: a found loop stretch ({"in", "out"} clip seconds, optional
    "usable_end" and "intro": a path for the clip's opening). The unit is
    cut from it (loop_unit_graph) with the same encode, grain check and
    colour as a whole-clip unit; on success "frames" (start, end, half) and
    "intro_len" are filled in. A stretch that doesn't fit leaves "frames"
    None and the whole clip is looped."""
    slow = slow_factor if slow_factor and abs(slow_factor - 1.0) > 1e-3 else 1.0

    def make(x264: list[str]) -> float:
        logs.append(_encode_normalized(clip, norm, width=width, height=height, slow_factor=slow_factor,
                                       extra_vf=extra_vf, x264=x264))
        length = _probe_duration(norm)
        if length <= 0.5:
            raise RuntimeError(f"normalized loop clip{label} is empty or unreadable")
        frames = None
        if stretch is not None:
            end = stretch.get("usable_end")
            frames = loop_frames(length, float(stretch["in"]) * slow, float(stretch["out"]) * slow, crossfade,
                                 usable_end=None if end is None else float(end) * slow)
            stretch["frames"], stretch["intro_len"] = frames, 0.0
            if frames is None:
                logs.append(f"loop point {stretch['in']}-{stretch['out']}s unusable; looping the whole clip")
        if frames is not None:
            a, b, h = frames
            logs.append(_cut_piece(norm, unit, loop_unit_graph(start_frame=a, end_frame=b, half=h), x264))
            intro = stretch.get("intro")
            if intro is not None and a + h > 0:
                # The clip's own opening (the picture it starts on), straight
                # into the unit's first frame.
                logs.append(_cut_piece(norm, intro, f"[0:v]trim=end_frame={a + h},setpts=PTS-STARTPTS,"
                                                    "format=yuv420p[v]", x264))
                stretch["intro_len"] = (a + h) / _fps()
        elif crossfade > 0 and length > (2 * crossfade + 0.5):
            logs.append(_make_seamless_unit(norm, unit, length=length, crossfade=crossfade, x264=x264))
        else:
            shutil.copyfile(norm, unit)
        return length

    length = make(_X264)
    ratio = unit_wrap_ratio(unit)
    if ratio <= GRAIN_PULSE_RATIO:
        logs.append(f"grain check{label}: wrap {ratio:.2f}x median step, kept standard encode")
        return length
    keep = unit.with_name(unit.stem + "_std" + unit.suffix)
    keep_norm = norm.with_name(norm.stem + "_std" + norm.suffix)
    shutil.copyfile(unit, keep)
    shutil.copyfile(norm, keep_norm)
    # A found stretch's intro is encoded with its unit: kept and put back with it.
    intro = stretch.get("intro") if stretch is not None else None
    std_frames = stretch.get("frames") if stretch is not None else None
    std_intro_len = stretch.get("intro_len") if stretch is not None else None
    keep_intro = None
    if intro is not None and Path(intro).exists():
        keep_intro = Path(intro).with_name(Path(intro).stem + "_std" + Path(intro).suffix)
        shutil.copyfile(intro, keep_intro)
    grain_len = make(_X264_GRAIN)
    grain = unit_wrap_ratio(unit)
    if grain and grain < ratio * 0.8:
        logs.append(f"grain check{label}: wrap {ratio:.2f}x median step -> {grain:.2f}x with grain kept "
                    "(crf 21, tune grain)")
        keep.unlink(missing_ok=True)
        keep_norm.unlink(missing_ok=True)
        if keep_intro is not None:
            keep_intro.unlink(missing_ok=True)
        return grain_len
    # Not the encoder (e.g. the clip's own seam): the smaller file wins.
    os.replace(keep, unit)
    os.replace(keep_norm, norm)
    if keep_intro is not None:
        os.replace(keep_intro, intro)
    if stretch is not None:
        stretch["frames"], stretch["intro_len"] = std_frames, std_intro_len
    logs.append(f"grain check{label}: wrap {ratio:.2f}x, grain encode {grain:.2f}x did not help; "
                "kept standard encode")
    return length


def _render_log(logs: list[str], limit: int = 8000) -> str:
    """The stored render log: decisions worth keeping (the grain check,
    loudness and audio watchdog lines) first, then the tail of the ffmpeg output, so a long tile/mux
    log can't push them out."""
    summary = [line for line in logs if line.startswith(("grain check", "loudness:", "audio watchdog:"))]
    tail = "\n".join(logs)[-limit:]
    return "\n".join(summary) + "\n...\n" + tail if summary else tail


def _intro_unit_pieces(unit: Path, unit_frames: int, out: Path, *, total: int, fade_seconds: float,
                       logs: list[str], title_vf: str, title_seconds: float, intro: Path,
                       intro_frames: int) -> tuple[list[Path], int, float]:
    """The intro, then units, then an end piece, covering exactly `total` frames.
    The opening piece (intro, plus as many units as the title or the
    fade-in needs) carries the fade-in and the title; plain units are
    stream-copied after it."""
    fade = max(0.0, min(fade_seconds, unit_frames / _fps() / 2.5, total / _fps() / 2.5))
    need = _at_least(max(title_seconds if title_vf else 0.0, fade))
    n = max(0, math.ceil((need - intro_frames) / unit_frames))
    head_frames = intro_frames + n * unit_frames
    rest = total - head_frames
    if rest < _full_fade(fade):
        # A short video: one piece, intro then as many units as it takes.
        k = max(0, math.ceil((total - intro_frames) / unit_frames))
        single = out / "ambient_single.mp4"
        logs.append(_end_piece_from([intro, *([unit] * k)], single, frames=total,
                                    fade_in=fade, fade_out=fade, extra_vf=title_vf))
        return [single], 1, fade
    full, remainder = divmod(rest, unit_frames)
    if remainder == 0:  # lands on a unit boundary
        full, remainder = full - 1, unit_frames
    if full >= 1 and remainder < _full_fade(fade):
        full, remainder = full - 1, remainder + unit_frames
    full = max(0, full)
    end = out / "ambient_tail.mp4"
    logs.append(_end_piece(unit, end, unit_frames=unit_frames, frames=remainder, fade_in=0.0, fade_out=fade))
    if fade > 0 or title_vf:
        head = out / "ambient_head.mp4"
        logs.append(_end_piece_from([intro, *([unit] * n)], head, frames=head_frames, fade_in=fade,
                                    fade_out=0.0, extra_vf=title_vf))
        opening = [head]
    else:
        opening = [intro, *([unit] * n)]
    return [*opening, *([unit] * full), end], n + full + 1, fade


def compose_ambient(inputs: AmbientRenderInputs) -> AmbientRenderOutputs:
    """Render an Ambient video at its take's own frame rate (native_rate):
    every piece, the tiling and the final encode. Extra takes (variety) are
    resampled to the first take's rate."""
    info = _probe_video(inputs.clip_path) if inputs.clip_path.exists() else None
    rate = native_rate(float(info.fps) if info is not None else 0.0)
    token = _RATE.set(rate)
    stop = _STOP.set(inputs.should_stop)
    try:
        out = _compose_ambient(inputs)
    finally:
        _STOP.reset(stop)
        _RATE.reset(token)
    stated = f"{float(info.fps):.3f}" if info is not None and info.fps else "unknown"
    out.log = f"frame rate: {_rate_text(rate)} fps (take: {stated})\n{out.log}"
    return out


def _rate_text(r: Fraction) -> str:
    return str(r.numerator) if r.denominator == 1 else f"{float(r):.3f}"


def _compose_ambient(inputs: AmbientRenderInputs) -> AmbientRenderOutputs:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg binary not found on PATH")
    if inputs.total_seconds <= 0:
        raise ValueError("total_seconds must be positive")

    width, height = _dims_for_aspect(inputs.aspect_ratio, inputs.resolution)
    out = inputs.out_dir
    out.mkdir(parents=True, exist_ok=True)
    logs: list[str] = []

    # Overlays. The watermark is drawn on each normalized clip, so every
    # tiled copy carries it for free.
    wm_vf = watermark_filter(out, inputs.watermark.strip(), height=height, width=width,
                             position=inputs.watermark_position, opacity=inputs.watermark_opacity)

    # 1-2. Normalize (size/fps/codec, optional slow-down), then the
    #      seamless unit (needs room for the overlap on both sides of the
    #      trim), grain-checked at its wrap.
    cf = 0.0 if inputs.clip_is_periodic else max(0.0, inputs.crossfade_seconds)
    norm = out / "ambient_norm.mp4"
    unit = out / "ambient_unit.mp4"
    stretch: Optional[dict] = None
    if (inputs.loop_in is not None and inputs.loop_out is not None and not inputs.extra_clips
            and not inputs.clip_is_periodic):
        # A found loop stretch: times are the clip's own (the normalized clip
        # may be slowed down; _build_unit scales them).
        stretch = {"in": inputs.loop_in, "out": inputs.loop_out, "usable_end": inputs.loop_usable_end,
                   "intro": (out / "ambient_intro.mp4") if inputs.intro else None}
    _build_unit(inputs.clip_path, norm, unit, width=width, height=height,
                slow_factor=inputs.slow_factor, extra_vf=wm_vf, crossfade=cf, logs=logs,
                stretch=stretch)
    intro: Optional[Path] = None
    if stretch is not None and stretch.get("frames") is not None and stretch.get("intro_len"):
        intro = stretch["intro"]
    unit_frames = _frame_count(unit)
    unit_len = unit_frames / _fps()

    # Everything below is planned in whole frames, so the pieces add up to
    # the video's length exactly at any rate (29.97 fps included).
    total = float(inputs.total_seconds)
    total_frames = max(1, round(Fraction(inputs.total_seconds) * (_RATE.get() or FPS)))
    pieces: list[Path]
    if inputs.extra_clips:
        # 2b. Less repetition: a seamless unit per extra clip, then a slot
        #     plan that moves between them (see _variety_pieces).
        units, lengths = [unit], [unit_frames]
        for i, clip in enumerate(inputs.extra_clips, start=1):
            n_i = out / f"ambient_norm_{i}.mp4"
            u_i = out / f"ambient_unit_{i}.mp4"
            _build_unit(clip, n_i, u_i, width=width, height=height, slow_factor=inputs.slow_factor,
                        extra_vf=wm_vf, crossfade=cf, logs=logs, label=f" {i + 1}")
            units.append(u_i)
            lengths.append(_frame_count(u_i))
        fade = max(0.0, min(inputs.fade_seconds, min(lengths) / _fps() / 2.5, total / 2.5))
        # The title is drawn on the opening piece (a unit, or the whole
        # video when it is shorter than one).
        title_secs = min(inputs.title_seconds, max(1.0, total - 0.3))
        title_vf = title_filter(out, inputs.overlay_title.strip(), height=height, width=width,
                                seconds=title_secs)
        pieces, plogs = _variety_pieces(units, lengths, out, variety=inputs.variety, total=total_frames,
                                        fade=fade, dissolve=inputs.transition_seconds, title_vf=title_vf,
                                        title_seconds=title_secs)
        logs.extend(plogs)
        repeats = len(pieces)
    else:
        title_secs = min(inputs.title_seconds, max(1.0, total - 0.3))
        title_vf = title_filter(out, inputs.overlay_title.strip(), height=height, width=width,
                                seconds=title_secs)
        pieces, repeats, fade = _single_unit_pieces(unit, unit_frames, out, total=total_frames,
                                                    fade_seconds=inputs.fade_seconds, logs=logs,
                                                    title_vf=title_vf, title_seconds=title_secs,
                                                    intro=intro,
                                                    intro_frames=_frame_count(intro) if intro else 0)

    # 4. Music unit (optional).
    music_unit: Optional[Path] = None
    if inputs.music_path is not None and inputs.music_path.exists():
        music_unit = out / "ambient_music_unit.wav"
        mlog, _ = _make_seamless_audio_unit(
            inputs.music_path, music_unit, crossfade=inputs.music_crossfade,
            loops=_probe_duration(inputs.music_path) < total,
        )
        logs.append(mlog)

    # 4b. Nature-sound unit (optional), seam-crossfaded like the music.
    sound_unit: Optional[Path] = None
    if inputs.sound_path is not None and inputs.sound_path.exists():
        sound_unit = out / "ambient_sound_unit.wav"
        slog, _ = _make_seamless_audio_unit(inputs.sound_path, sound_unit, crossfade=1.5,
                                            loops=_probe_duration(inputs.sound_path) < total)
        logs.append(slog)

    # 4c. Each bed levelled to BED_TARGET_LUFS; a bed with no real sound
    #     stops the render here (NoAudioSignal).
    #     A muted bed (volume 0) is neither checked nor levelled.
    #     The volume settings then set the balance; the mix is aimed at
    #     MIX_TARGET_LUFS as a whole.
    (music_gain, sound_gain), (music_level, sound_level), llogs = level_beds([
        ("music", music_unit if inputs.music_volume > 0 else None),
        ("nature sound", sound_unit if inputs.sound_volume > 0 else None)])
    logs.extend(llogs)
    mix_gain, mlog = aim_mix([(music_level, inputs.music_volume), (sound_level, inputs.sound_volume)])
    if mlog:
        logs.append(mlog)
    # A bed heard on its own: a gap in it fails now, not after the mix.
    #  (With two, the other bed may fill it; the finished sound is checked.)
    alone = [(n, u, g, v) for n, u, g, v in (("music", music_unit, music_gain, inputs.music_volume),
                                             ("nature sound", sound_unit, sound_gain, inputs.sound_volume))
             if u is not None and v > 0]
    if len(alone) == 1:
        n, u, g, v = alone[0]
        check_bed_gaps(n, u, g + 20 * math.log10(min(1.0, v)) + mix_gain)

    # 5. Tile + mux. The tail piece's fade-out lands at the end of the last
    #    repeat; -t trims any overshoot past `total` (stream-copy cuts land
    #    on packet boundaries, so expect ≤1 frame of slack). A mix that
    #    stalls is tried once more with MP3 copies of the beds.
    final = out / "final.mp4"
    video_vf = timer_filter(out, inputs.timer, total=total, height=height, position=inputs.timer_position)

    def mux(music: Optional[Path], sound: Optional[Path]) -> str:
        return _tile_and_mux(pieces, final, total=total, music_unit=music, music_volume=inputs.music_volume,
                             fade=fade, sound_unit=sound, sound_volume=inputs.sound_volume, video_vf=video_vf,
                             music_gain_db=music_gain, sound_gain_db=sound_gain, mix_gain_db=mix_gain)

    try:
        logs.append(mux(music_unit, sound_unit))
    except RenderStalled as e:
        logs.append(f"audio watchdog: {e}; retrying with MP3 copies of the beds")
        try:
            logs.append(mux(_mp3_bed(music_unit), _mp3_bed(sound_unit)))
        except RenderStalled:
            raise RenderStalled(f"The final mix stalled twice (no progress for {STALL_SECONDS:.0f} s), the "
                                "second time with MP3 copies of the beds. Nothing was rendered.") from None

    # 5b. The finished sound: no silent stretch, loudness on target.
    audio: dict = {}
    heard = [v for p, v in ((music_unit, inputs.music_volume), (sound_unit, inputs.sound_volume)) if p is not None]
    if any(v > 0.0 for v in heard):
        audio, alogs = check_final_audio(final, total, raised_db=mix_gain)
        logs.extend(alogs)

    # 6. Thumbnail — sample past the fade-in so it isn't a black frame.
    thumb = out / "thumb.jpg"
    rc, tlog = _jpeg_frame(final, thumb, ["-ss", f"{min(fade + 1.0, max(0.0, total - 0.5)):.2f}",
                                          "-i", str(final)])
    if rc != 0:
        raise RuntimeError(f"ffmpeg thumbnail failed: {tlog[-2000:]}")
    logs.append(tlog)

    return AmbientRenderOutputs(
        final_video_path=final,
        thumbnail_path=thumb,
        unit_path=unit,
        unit_seconds=unit_len,
        repeats=repeats,
        log=_render_log(logs),
        audio=audio,
    )


def _mp3_bed(unit: Optional[Path]) -> Optional[Path]:
    """An MP3 copy of a bed unit (the watchdog's one retry of a stalled mix)."""
    if unit is None:
        return None
    mp3 = unit.with_name(unit.stem + "_retry.mp3")
    rc, log = _run(["ffmpeg", "-y", "-i", str(unit), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(mp3)],
                   stall=STALL_SECONDS)
    _watched_failure(rc, log, f"the MP3 copy of {unit.name}")
    if rc != 0:
        raise RuntimeError(f"ffmpeg MP3 copy of {unit.name} failed: {log[-2000:]}")
    return mp3


def extract_frame(src: Path, dst: Path, *, last: bool) -> Path:
    """Write the first or last decoded frame of `src` as a PNG. The last frame
    is what the next chained segment starts from: the last video frame by its
    own timestamp (extract_frame_at), never a seek back from the container's
    length, which counts a sound track that outlasts the picture (Wan's AAC
    runs 31-80 ms past its video, even with generate_audio off). A leftover
    `dst` (an earlier chain's frame) is never mistaken for this one."""
    if last:
        extract_frame_at(src, dst, math.inf)
        return dst
    dst.unlink(missing_ok=True)
    cmd = ["ffmpeg", "-y", "-i", str(src), "-frames:v", "1", "-update", "1", str(dst)]
    rc, log = _run(cmd)
    if rc != 0 or not dst.exists():
        raise RuntimeError(f"ffmpeg frame extract failed: {log[-1500:]}")
    return dst


def _frame_at(seconds: float) -> int:
    """The first output frame (at the render's rate) whose time is not before `seconds`:
    trimming by frame number, so a time on the frame grid (written with a
    few decimals) never keeps or drops a frame by rounding."""
    return max(0, math.ceil(seconds * _fps() - 1e-6))


def on_frame_grid(seconds: float) -> float:
    """`seconds` rounded to whole output frames (at least one)."""
    return max(1, round(seconds * _fps())) / _fps()


def join_graph(lengths: list[float], *, crossfade: float, width: int, height: int,
               sizes: Optional[list[Optional[tuple[int, int]]]] = None,
               colours: Optional[list[str]] = None,
               first_frame: int = 0, last_frame: Optional[int] = None) -> str:
    """filter_complex text joining len(lengths) inputs with rounded linear
    dissolves of `crossfade` seconds; output label [out]. `sizes` (each
    input's width x height, if known) lets near-frame shapes fill (fit_vf);
    `colours` (each input's colour_chain) converts it to BT.709 first.
    Trims are by output frame: a length on the frame grid gives exactly
    that many frames. `first_frame` / `last_frame`: start the first input,
    and end the last one, at this frame of theirs instead of its ends (a
    part of a longer join)."""
    cf = crossfade

    def trim(start: float, end: float) -> str:
        return f"trim=start_frame={_frame_at(start)}:end_frame={_frame_at(end)}"

    def body(i: int, start: float, end: float) -> str:
        a = first_frame if i == 0 and first_frame else _frame_at(start)
        b = last_frame if i == n - 1 and last_frame is not None else _frame_at(end)
        return f"trim=start_frame={a}:end_frame={b}"

    n = len(lengths)
    sizes = list(sizes or []) + [None] * (n - len(sizes or []))
    colours = list(colours or []) + [""] * (n - len(colours or []))
    parts: list[str] = []
    order: list[str] = []
    for i in range(n):
        L = lengths[i]
        head_in = cf if (i > 0 and cf > 0) else 0.0  # covered by the previous dissolve
        tail_out = cf if (i < n - 1 and cf > 0) else 0.0  # dissolved into the next
        outs = ["b"] + (["h"] if head_in else []) + (["t"] if tail_out else [])
        labels = "".join(f"[{o}{i}]" for o in outs)
        # Timestamps from 0 first, so fps's rounding starts on the grid; one
        # cloned frame at the end, so the trim below always finds every
        # frame of L (its sound is cut to exactly L).
        conv = f"{colours[i]}," if colours[i] else ""
        norm = (f"setpts=PTS-STARTPTS,{conv}{fit_vf(width, height, sizes[i])},setsar=1,fps={_r()},"
                f"tpad=stop_mode=clone:stop=1,format=yuv420p")
        parts.append(f"[{i}:v]{norm},split={len(outs)}{labels}" if len(outs) > 1 else f"[{i}:v]{norm}[b{i}]")
        parts[-1] = parts[-1].replace(f"[b{i}]", f"[bb{i}]")
        parts.append(f"[bb{i}]{body(i, head_in, L - tail_out)},setpts=PTS-STARTPTS[body{i}]")
        if head_in:
            parts.append(f"[h{i}]{trim(0.0, cf)},setpts=PTS-STARTPTS[head{i}]")
        if tail_out:
            parts.append(f"[t{i}]{trim(L - cf, L)},setpts=PTS-STARTPTS[tail{i}]")
    for i in range(n):
        order.append(f"[body{i}]")
        if i < n - 1 and cf > 0:
            # Same rounded linear dissolve as _make_seamless_unit (see there).
            parts.append(
                f"[tail{i}][head{i + 1}]blend=all_expr='{_dissolve_expr(cf)}'"
                f":shortest=1[x{i}]"
            )
            order.append(f"[x{i}]")
    parts.append(f"{''.join(order)}concat=n={len(order)}:v=1:a=0,format=yuv420p[out]")
    return ";".join(parts)


# FFmpeg opens every input of a join at once and keeps decoded frames of each,
# so its memory grows with the number of clips: over 3 GB for twelve at 4K. A
# longer join is made in parts of this many.
JOIN_GROUP = 3


def join_groups(n: int) -> list[tuple[int, int]]:
    """The parts of a join of n clips, as (first, last) clip numbers. A clip
    where one part ends begins the next: the cut falls in its middle, never
    in a dissolve."""
    if n <= JOIN_GROUP:
        return [(0, n - 1)]
    return [(i, min(i + JOIN_GROUP - 1, n - 1)) for i in range(0, n - 1, JOIN_GROUP - 1)]


def join_segments(
    segments: list[Path],
    dst: Path,
    *,
    aspect_ratio: str,
    crossfade: float = 0.5,
    resolution: str = "1080p",
) -> tuple[Path, float]:
    """Join chained clips into one loop clip with short crossfades.

    Each segment already *starts* on the previous one's last frame, so the
    joins are near-continuous; the brief xfade only absorbs the small colour
    / motion jump image-to-video models introduce on their first frames.
    Segments are normalized inside the graph (size/fps/SAR/pix_fmt) because
    xfade requires identical streams. Returns (path, duration).

    At the first segment's own frame rate (native_rate), as compose_ambient
    renders: a chain of 24 fps takes is never resampled to 30."""
    if not segments:
        raise ValueError("no segments to join")
    info = _probe_video(segments[0]) if segments[0].exists() else None
    token = _RATE.set(native_rate(float(info.fps) if info is not None else 0.0))
    try:
        return _join_segments(segments, dst, aspect_ratio=aspect_ratio, crossfade=crossfade,
                              resolution=resolution)
    finally:
        _RATE.reset(token)


def _join_segments(segments: list[Path], dst: Path, *, aspect_ratio: str, crossfade: float,
                   resolution: str) -> tuple[Path, float]:
    # At the scene's output size: a 4K scene keeps a 2K source's detail.
    width, height = _dims_for_aspect(aspect_ratio, resolution)
    if len(segments) == 1:
        _encode_normalized(segments[0], dst, width=width, height=height, slow_factor=1.0)
        return dst, _probe_duration(dst)
    # The picture's own length: a sound track past it (Wan's) would push the
    # trims past the last frame and cut the dissolve short.
    lengths = [_probe_clip(p)[0] or _probe_duration(p) for p in segments]
    cf = max(0.0, min(crossfade, min(lengths) / 3.0))
    sizes = [_probe_size(p) for p in segments]
    colours = [colour_chain(*probe_colour(p)) for p in segments]

    def make(first: int, last: int, out: Path) -> None:
        """Clips first..last as one file; from and to the middle of the ones
        shared with the parts before and after."""
        some = slice(first, last + 1)
        graph = join_graph(lengths[some], crossfade=cf, width=width, height=height, sizes=sizes[some],
                           colours=colours[some],
                           first_frame=_frame_at(lengths[first] / 2) if first > 0 else 0,
                           last_frame=_frame_at(lengths[last] / 2) if last < len(segments) - 1 else None)
        cmd = ["ffmpeg", "-y"]
        for p in segments[some]:
            cmd += ["-i", str(p)]
        rc, log = _run([*cmd, "-filter_complex", graph, "-map", "[out]", "-an", *_X264, "-r", _r(), str(out)])
        if rc != 0:
            raise RuntimeError(f"ffmpeg segment join failed: {log[-2000:]}")

    groups = join_groups(len(segments))
    if len(groups) == 1:
        make(0, len(segments) - 1, dst)
        return dst, _probe_duration(dst)
    for old in dst.parent.glob("*_join[0-9]*.mp4"):
        old.unlink(missing_ok=True)  # left by a worker killed in the middle of a join
    parts = [dst.with_name(f"{dst.stem}_join{i}.mp4") for i in range(len(groups))]
    listfile = dst.with_name(f"{dst.stem}_join.txt")
    try:
        for (first, last), part in zip(groups, parts, strict=True):
            make(first, last, part)
        # One encoder and one set of settings: the parts splice as they are.
        listfile.write_text("".join(f"file '{p.resolve().as_posix()}'\n" for p in parts), encoding="utf-8")
        rc, log = _run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile), "-c", "copy", str(dst)])
        if rc != 0:
            raise RuntimeError(f"ffmpeg segment join failed: {log[-2000:]}")
    finally:
        for p in (*parts, listfile):
            p.unlink(missing_ok=True)
    return dst, _probe_duration(dst)


def _probe_clip(path: Path) -> tuple[float, bool, float]:
    """(video length in seconds, whether the file has an audio stream,
    when the picture starts in the file). The length is the video stream's
    own when ffprobe knows it (a sound track a little longer than the
    picture would otherwise stretch it), else the container's; 0.0 when
    the file can't be read. The picture's start is its stream start_time
    measured from the file's own start (the earliest stream's, which is
    where ffmpeg puts 0 when it reads the file), at least 0: a picture
    starting after its sound (start_time > 0, or a sound starting before 0
    with AAC priming) has its sound laid on the picture's own timeline
    (join_audio_graph)."""
    rc, log = _run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_entries",
                    "stream=codec_type,duration,start_time:format=duration,start_time", str(path)])
    if rc != 0:
        return 0.0, False, 0.0
    try:
        info = json.loads(log)
    except ValueError:
        return 0.0, False, 0.0
    streams = info.get("streams") or []
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    length = start = 0.0
    for s in streams:
        if s.get("codec_type") == "video":
            try:
                length = float(s.get("duration") or 0.0)
            except (TypeError, ValueError):
                length = 0.0
            try:
                start = float(s.get("start_time") or 0.0)
            except (TypeError, ValueError):
                start = 0.0
            break
    else:
        return 0.0, has_audio, 0.0  # no picture: not a clip
    try:
        start -= float((info.get("format") or {}).get("start_time") or 0.0)
    except (TypeError, ValueError):
        pass
    start = max(start, 0.0) if math.isfinite(start) else 0.0
    if length <= 0:
        # No stream duration (Matroska/WebM): measure the picture itself,
        # from its first packet to the end of its last. The container's
        # length would include a sound track that outlasts the picture.
        length = _video_packets_span(path)
    if length <= 0:
        try:
            length = float((info.get("format") or {}).get("duration") or 0.0) - start
        except (TypeError, ValueError):
            length = 0.0
    return max(length, 0.0), has_audio, start


def _video_packets_span(path: Path) -> float:
    """Seconds from the first video packet's start to the last one's end,
    or 0.0 when they can't be read."""
    rc, log = _run(["ffprobe", "-v", "quiet", "-select_streams", "v:0", "-show_entries",
                    "packet=pts_time,duration_time", "-of", "csv=p=0", str(path)])
    if rc != 0:
        return 0.0
    first = last_end = None
    for line in log.splitlines():
        bits = line.strip().split(",")
        try:
            pts = float(bits[0])
        except (IndexError, ValueError):
            continue
        try:
            dur = float(bits[1]) if len(bits) > 1 else 0.0
        except ValueError:
            dur = 0.0
        first = pts if first is None else min(first, pts)
        last_end = pts + dur if last_end is None else max(last_end, pts + dur)
    if first is None or last_end is None:
        return 0.0
    return max(last_end - first, 0.0)


# Below this a dissolve is too short to see (and leaves no whole frame to
# blend): it is a cut.
MIN_DISSOLVE = 0.1
JOIN_AUDIO_RATE = 48000


# The joined clip is at most 1080p (long side 1920, short side 1080): a 4K
# first clip is scaled down so one join can't write a 10-minute 4K file.
JOIN_MAX_LONG, JOIN_MAX_SHORT = 1920, 1080


def join_size(size: tuple[int, int]) -> tuple[int, int]:
    """The joined clip's size: the first clip's, scaled down (keeping its
    shape) to fit 1080p, with even sides (x264 with 4:2:0 needs them)."""
    w, h = size
    long_max, short_max = (JOIN_MAX_LONG, JOIN_MAX_SHORT) if w >= h else (JOIN_MAX_SHORT, JOIN_MAX_LONG)
    scale = min(1.0, long_max / max(w, 1), short_max / max(h, 1))
    w, h = int(w * scale), int(h * scale)
    return max(2, w - w % 2), max(2, h - h % 2)


def join_timeout(total_seconds: float) -> float:
    """How long the join's ffmpeg may run before it is killed: a few times
    the clips' total length, and at least two minutes."""
    return max(120.0, 6.0 * total_seconds)


def join_crossfade(lengths: list[float], transition: str, crossfade: float) -> float:
    """The dissolve actually used: 0 for a cut; else `crossfade` kept to a
    third of the shortest clip, and 0 when that is too short to see."""
    if transition != "dissolve" or len(lengths) < 2:
        return 0.0
    cf = max(0.0, min(float(crossfade), min(lengths) / 3.0))
    return round(cf, 3) if cf >= MIN_DISSOLVE else 0.0


def join_audio_graph(lengths: list[float], has_audio: list[bool], *, crossfade: float,
                     video_starts: Optional[list[float]] = None) -> str:
    """filter_complex text for the joined sound (output label [aout]): each
    clip's own, or silence for a clip without any, fitted to exactly that
    clip's picture length, then joined back to back (`crossfade` > 0: each
    join crossfades over the same span as the picture's dissolve).
    `video_starts`: when each clip's picture starts in its file (>= 0);
    its sound is taken from that moment on, so it plays on the picture's
    own timeline."""
    fmt = "aformat=sample_fmts=fltp:channel_layouts=stereo"
    starts = video_starts if video_starts is not None else [0.0] * len(lengths)
    parts: list[str] = []
    for i, (L, audio, vs) in enumerate(zip(lengths, has_audio, starts, strict=True)):
        if audio:
            # On the file's timeline from 0: a sound starting after 0 gets
            # that gap filled with silence (async/first_pts=0), and one
            # starting a little before it (AAC priming) loses that part.
            # Then the part before the picture starts is cut off, so the
            # sound lines up with the picture's first frame.
            # Padded before the cut, so a sound that ends before the
            # picture starts still gives L seconds (of silence).
            vs = max(vs, 0.0)
            parts.append(f"[{i}:a]aresample={JOIN_AUDIO_RATE}:async=1:first_pts=0,{fmt},apad,"
                         f"atrim=start={vs:.4f}:end={vs + L:.4f},asetpts=PTS-STARTPTS[a{i}]")
        else:
            parts.append(f"anullsrc=r={JOIN_AUDIO_RATE}:cl=stereo,{fmt},"
                         f"atrim=end={L:.4f},asetpts=PTS-STARTPTS[a{i}]")
    n = len(lengths)
    if crossfade > 0 and n > 1:
        prev = "a0"
        for i in range(1, n):
            out = "aout" if i == n - 1 else f"ax{i}"
            parts.append(f"[{prev}][a{i}]acrossfade=d={crossfade:.4f}:{AUDIO_XFADE_CURVES}[{out}]")
            prev = out
    else:
        parts.append(f"{''.join(f'[a{i}]' for i in range(n))}concat=n={n}:v=0:a=1[aout]")
    return ";".join(parts)


class JoinStopped(RuntimeError):
    """The join's FFmpeg was killed because the job was cancelled or deleted."""


def join_clips_with_audio(
    clips: list[Path],
    dst: Path,
    *,
    transition: str = "cut",
    crossfade: float = 0.5,
    should_stop: Optional[Callable[[], bool]] = None,
    silent: Optional[list[bool]] = None,
) -> tuple[Path, float, bool]:
    """Play `clips` back to back as one clip (Studio's "Join clips").
    `should_stop`: asked about once a second while FFmpeg runs; yes kills it
    (JoinStopped). `silent`: per clip, whether to leave its own sound out
    (a Studio clip made with sound off): it gets silence, as a clip without
    any does.

    The picture is the first clip's size; the others are fitted into it
    (scaled and padded, or cropped when their shape is nearly the same:
    fit_vf), at FPS with square pixels, as join_segments does. Sound: each
    clip's own, silence for a clip without any so the track stays
    continuous, and no sound track at all when no clip has sound.
    `transition` "dissolve" crossfades picture and sound over `crossfade`
    seconds (see join_crossfade); "cut" plays them straight on. Returns
    (path, length, has sound). RuntimeError when a clip can't be read or
    ffmpeg fails."""
    if len(clips) < 2:
        raise ValueError("join needs at least two clips")
    probed = [_probe_clip(p) for p in clips]
    lengths = [length for length, _, _ in probed]
    quiet = (list(silent or []) + [False] * len(clips))[:len(clips)]
    has_audio = [audio and not mute for (_, audio, _), mute in zip(probed, quiet, strict=True)]
    video_starts = [start for _, _, start in probed]
    if any(length <= 0 for length in lengths):
        raise RuntimeError("a clip to join can't be read")
    size = _probe_size(clips[0])
    if size is None:
        raise RuntimeError("the first clip's size can't be read")
    width, height = join_size(size)
    # Each clip laid on the output frame grid once: picture, sound and the
    # dissolve all use these lengths, so the sound can't drift from the
    # picture by a part-frame per clip.
    lengths = [on_frame_grid(length) for length in lengths]
    cf = join_crossfade(lengths, transition, crossfade)
    cf = on_frame_grid(cf) if cf > 0 else 0.0
    graph = join_graph(lengths, crossfade=cf, width=width, height=height,
                       sizes=[_probe_size(p) for p in clips],
                       colours=[colour_chain(*probe_colour(p)) for p in clips])
    audio = any(has_audio)
    if audio:
        graph += ";" + join_audio_graph(lengths, has_audio, crossfade=cf, video_starts=video_starts)
    cmd = ["ffmpeg", "-y"]
    for p in clips:
        cmd += ["-i", str(p)]
    cmd += ["-filter_complex", graph, "-map", "[out]"]
    cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k"] if audio else ["-an"]
    cmd += [*_X264, "-r", str(FPS), "-movflags", "+faststart", str(dst)]
    if should_stop is None:
        rc, log = _run(cmd, timeout=join_timeout(sum(lengths)))
    else:
        rc, log = _run(cmd, timeout=join_timeout(sum(lengths)), should_stop=should_stop)
    if rc == -2:
        dst.unlink(missing_ok=True)
        raise JoinStopped("the join was cancelled or deleted")
    if rc != 0 or not dst.exists():
        raise RuntimeError(f"ffmpeg clip join failed: {log[-2000:]}")
    return dst, _probe_duration(dst), audio


def slice_audio(src: Path, dst: Path, *, start: float, duration: float) -> Path:
    """Cut [start, start+duration) out of an audio file (AAC)."""
    rc, log = _run(["ffmpeg", "-y", "-ss", f"{max(0.0, start):.3f}", "-t", f"{duration:.3f}", "-i", str(src),
                    "-vn", "-c:a", "aac", "-b:a", "160k", str(dst)])
    if rc != 0:
        raise RuntimeError(f"ffmpeg audio slice failed: {log[-1000:]}")
    return dst


def trim_clip(src: Path, dst: Path, *, duration: float) -> Path:
    """Re-encode the first `duration` seconds of a clip (frame-accurate)."""
    conv = colour_chain(*probe_colour(src))  # the output is tagged BT.709 (_X264)
    rc, log = _run(["ffmpeg", "-y", "-i", str(src), "-t", f"{duration:.3f}", "-an",
                    "-vf", conv, *_X264,
                    "-r", str(FPS), str(dst)])
    if rc != 0:
        raise RuntimeError(f"ffmpeg trim failed: {log[-1000:]}")
    return dst


def join_audio(parts: list[Path], dst: Path, *, crossfade: float = 6.0) -> tuple[Path, float]:
    """Crossfade several music parts into one bed (AAC)."""
    if len(parts) == 1:
        cmd = ["ffmpeg", "-y", "-i", str(parts[0]), "-vn", "-c:a", "aac", "-b:a", "192k", str(dst)]
    else:
        flt, prev = [], "0:a"
        for i in range(1, len(parts)):
            out = f"a{i}"
            flt.append(f"[{prev}][{i}:a]acrossfade=d={crossfade:.2f}:{AUDIO_XFADE_CURVES}[{out}]")
            prev = out
        cmd = ["ffmpeg", "-y"]
        for p in parts:
            cmd += ["-i", str(p)]
        cmd += ["-filter_complex", ";".join(flt), "-map", f"[{prev}]", "-c:a", "aac", "-b:a", "192k", str(dst)]
    rc, log = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"ffmpeg audio join failed: {log[-1500:]}")
    return dst, _probe_duration(dst)


def best_frame(src: Path, dst: Path, *, width: int, height: int, samples: int = 12) -> Path:
    """Pick the most thumbnail-worthy frame of `src`: sharp (edge energy),
    well exposed (mean luma near mid-grey) and colourful. Saved as a JPEG
    at width×height (1280×720 for 16:9 — YouTube's recommended size)."""
    import tempfile

    from PIL import Image, ImageFilter, ImageStat

    dur = max(0.5, _probe_duration(src))
    best, best_score = None, -1.0
    with tempfile.TemporaryDirectory() as td:
        for i in range(samples):
            t = dur * (i + 0.5) / samples
            f = Path(td) / f"f{i}.png"
            rc, _ = _run(["ffmpeg", "-y", "-ss", f"{t:.3f}", "-i", str(src), "-frames:v", "1",
                          "-vf", "scale=320:-2", str(f)])
            if rc != 0 or not f.exists():
                continue
            with Image.open(f) as im:
                rgb = im.convert("RGB")
                grey = rgb.convert("L")
                sharp = ImageStat.Stat(grey.filter(ImageFilter.FIND_EDGES)).var[0] ** 0.5
                mean = ImageStat.Stat(grey).mean[0]
                exposure = 1.0 - abs(mean - 118) / 118
                sat = ImageStat.Stat(rgb.convert("HSV")).mean[1] / 255
                score = sharp * (0.5 + exposure) * (0.6 + sat)
            if score > best_score:
                best, best_score = t, score
    if best is None:
        raise RuntimeError("no frame could be decoded for the thumbnail")
    vf = (f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
          f"crop={width}:{height}")
    rc, log = _jpeg_frame(src, dst, ["-ss", f"{best:.3f}", "-i", str(src)], vf)
    if rc != 0:
        raise RuntimeError(f"ffmpeg thumbnail failed: {log[-1000:]}")
    return dst


def render_image_drift_clip(
    image: Path,
    dst: Path,
    *,
    seconds: float,
    width: int,
    height: int,
    zoom_amount: float = 0.06,
) -> str:
    """Turn a still into a slow, *periodic* push-in/pull-out. The zoom follows
    1 + a·(1-cos(2πt/T))/2, which returns exactly to its start at t=T, so the
    clip loops with zero seam and needs no crossfade. A faint horizontal drift
    rides on the same period so the motion isn't a pure zoom."""
    frames = max(2, int(round(seconds * FPS)))
    # Upscale first so zoompan has sub-pixel headroom (avoids jitter).
    big_w, big_h = width * 2, height * 2
    z = f"1+{zoom_amount:.4f}*(1-cos(2*PI*on/{frames}))/2"
    x = f"iw/2-(iw/zoom/2)+(iw*0.01)*sin(2*PI*on/{frames})"
    y = "ih/2-(ih/zoom/2)"
    vf = (
        # RGB/JPEG → YUV in BT.709 limited range, to match the output tags.
        f"format=rgb24,scale={big_w}:{big_h}:force_original_aspect_ratio=increase:"
        "out_color_matrix=bt709:out_range=tv,format=yuv420p,"
        f"crop={big_w}:{big_h},"
        f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={width}x{height}:fps={FPS},"
        # After zoompan, which drops frame colour properties.
        f"setsar=1,{TAG_709}"
    )
    cmd = [
        "ffmpeg", "-y", "-loop", "1", "-i", str(image),
        "-vf", vf, "-frames:v", str(frames), "-an",
        *_X264, "-r", str(FPS), str(dst),
    ]
    rc, log = _run(cmd)
    if rc != 0:
        raise RuntimeError(f"ffmpeg image-drift failed: {log[-2000:]}")
    return log


def compose(inputs: RenderInputs) -> RenderOutputs:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg binary not found on PATH")

    width, height = _dims_for_aspect(inputs.aspect_ratio)
    inputs.out_dir.mkdir(parents=True, exist_ok=True)
    log_parts: list[str] = []

    # 1. Normalize each clip to a uniform size/fps/codec.
    normalized: list[Path] = []
    for i, clip in enumerate(inputs.clip_paths):
        norm = inputs.out_dir / f"norm_{i:02d}.mp4"
        limit = inputs.clip_seconds[i] if i < len(inputs.clip_seconds) else None
        exact = bool(inputs.clip_exact[i]) if i < len(inputs.clip_exact) else False
        log_parts.append(_normalize_clip(clip, norm, width, height, limit, exact=exact))
        normalized.append(norm)

    # 2. Optional end card.
    if inputs.cta_text:
        ec = inputs.out_dir / "endcard.mp4"
        log_parts.append(
            _make_end_card(
                ec,
                text=inputs.cta_text,
                width=width,
                height=height,
                bg_color=inputs.end_card_bg_color,
                text_color=inputs.end_card_text_color,
                logo_path=inputs.logo_path,
            )
        )
        normalized.append(ec)

    # 3. Concat into a silent base video.
    silent = inputs.out_dir / "silent.mp4"
    log_parts.append(_concat(normalized, silent))

    # 4. Write ASS subtitle file (if any captions).
    ass_path: Optional[Path] = None
    if inputs.caption_timings:
        ass_path = inputs.out_dir / "captions.ass"
        write_ass(
            ass_path,
            timed=inputs.caption_timings,
            style_name=inputs.caption_style,
            width=width,
            height=height,
            primary_color=inputs.caption_color,
        )

    # 5. Burn captions + disclosure + mix audio (voiceover + optional music).
    final = inputs.out_dir / "final.mp4"
    log_parts.append(
        _mux_audio_captions_overlays(
            silent,
            final,
            audio_path=inputs.audio_path,
            music_path=inputs.music_path,
            music_volume=inputs.music_volume,
            ass_path=ass_path,
            disclosure_text=inputs.disclosure_text,
        )
    )

    # 6. Thumbnail.
    thumb = inputs.out_dir / "thumb.jpg"
    log_parts.append(_make_thumbnail(final, thumb))

    return RenderOutputs(
        final_video_path=final,
        thumbnail_path=thumb,
        log="\n".join(log_parts)[-8000:],
    )
