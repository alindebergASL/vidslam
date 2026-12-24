"""The picture side of a story video (services/story_video.py): still
pictures that change with the chapters, under the story's finished sound.

Each picture is held perfectly still and dissolves into the next one. A
picture is encoded once, as a short piece, and that piece is repeated by
copying; only the dissolves are encoded on top. So a 90-minute video takes
seconds of work, not the length of the video. The sound is the story's own
master, copied as it is: its loudness was set for the style (a sleep story
is quiet on purpose) and is never raised here.
"""
from __future__ import annotations

import io
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import renderer, storage, video_check

WIDTH, HEIGHT = 1920, 1080
# A held picture's repeated piece.
UNIT_SECONDS = 8
UNIT = UNIT_SECONDS * renderer.FPS  # in pictures
DISSOLVE_SECONDS = 2.5
FADE_IN_SECONDS = 1.5
FADE_OUT_SECONDS = 3.0
# "Pictures, then dark": how slowly the last picture goes.
DARK_SECONDS = 30.0
BLACK = "black"
# A picture much narrower than the video is shown whole over a dim, blurred
# copy of itself: cropping a portrait to fill would cut off its subject.
FILL_FROM_RATIO = 1.25
MIN_SIDE = 256
# A faint fixed grain, so a smooth dark sky doesn't turn into bands.
GRAIN = 5.0
# No piece is shorter than this many pictures: one of only two or three gets
# another header and timing, and doesn't join the others.
SHORTEST = renderer.FPS


class PictureProblem(ValueError):
    """A picture that can't be used; the message is for the person."""


@dataclass(frozen=True)
class State:
    """From picture `at`, the video goes to `image` over `dissolve` pictures
    and holds it until the next state."""

    at: int
    image: str
    dissolve: int


def frames_of(seconds: float) -> int:
    return int(round(seconds * renderer.FPS))


def plan_states(total: float, chapters: list[tuple[float, str]], *, dark_after: Optional[float] = None) -> list[State]:
    """What is on screen when: `chapters` is (start in seconds, picture) in
    order; a chapter with the picture already showing changes nothing. The
    video opens from black and ends in it; with `dark_after` (seconds) the
    pictures fade out then, and it stays dark under the rest of the story."""
    end = math.ceil(total * renderer.FPS)
    fade_out = min(frames_of(FADE_OUT_SECONDS), end // 3)
    close = end - fade_out
    dark = None
    if dark_after is not None and frames_of(dark_after) < close:
        dark = frames_of(dark_after)
        close = dark
        fade_out = min(frames_of(DARK_SECONDS), end - dark)
    marks: list[tuple[int, str]] = []
    half = frames_of(DISSOLVE_SECONDS) // 2
    for i, (start, image) in enumerate(chapters):
        at = 0 if i == 0 else max(0, frames_of(start) - half)
        if at + (frames_of(DISSOLVE_SECONDS) if i else 1) > close:
            break  # no time to appear before the pictures fade out
        if marks and marks[-1][1] == image:
            continue
        if marks and at - marks[-1][0] < SHORTEST:
            # The one before is over at once: this one is shown instead.
            at = marks.pop()[0]
            if marks and marks[-1][1] == image:
                continue
        marks.append((at, image))
    states: list[State] = []
    for i, (at, image) in enumerate(marks):
        until = marks[i + 1][0] if i + 1 < len(marks) else close
        want = frames_of(FADE_IN_SECONDS if i == 0 else DISSOLVE_SECONDS)
        states.append(State(at, image, max(1, min(want, until - at))))
    if end > close:
        states.append(State(close, BLACK, max(1, fade_out)))
    return states


def fit_picture(raw: bytes) -> bytes:
    """`raw` as a 1920x1080 PNG: cropped to fill, or, for an upright or
    square picture, whole over a dim blurred copy of itself."""
    from PIL import Image, ImageChops, ImageEnhance, ImageFilter, ImageOps, UnidentifiedImageError

    try:
        img = storage.open_image(raw)
        img = ImageOps.exif_transpose(img).convert("RGB")
    except (storage.UploadError, UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise PictureProblem("A picture couldn't be read. Choose another one.") from e
    if min(img.size) < MIN_SIDE:
        raise PictureProblem(f"A picture is too small ({img.size[0]}×{img.size[1]}). Choose one that is at least "
                             f"{MIN_SIDE} pixels on its short side.")
    size = (WIDTH, HEIGHT)
    if img.width / img.height >= FILL_FROM_RATIO:
        out = ImageOps.fit(img, size, Image.LANCZOS)
    else:
        # Blurred small and scaled up: the same look, a fraction of the time.
        back = ImageOps.fit(img, (WIDTH // 8, HEIGHT // 8), Image.LANCZOS).filter(ImageFilter.GaussianBlur(6))
        out = ImageEnhance.Brightness(back.resize(size, Image.BICUBIC)).enhance(0.45)
        whole = ImageOps.contain(img, size, Image.LANCZOS)
        out.paste(whole, ((WIDTH - whole.width) // 2, (HEIGHT - whole.height) // 2))
    grain = Image.effect_noise(size, GRAIN)
    out = ImageChops.add(out, Image.merge("RGB", (grain, grain, grain)), scale=1, offset=-128)
    buf = io.BytesIO()
    out.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def thumbnail(picture: Path, out: Path) -> Path:
    from PIL import Image

    with Image.open(picture) as img:
        img.convert("RGB").resize((1280, 720), Image.LANCZOS).save(out, format="JPEG", quality=90)
    return out


_TO_YUV = f"scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1,{renderer.TAG_709}"


# One picture read and converted once, then shown again and again.
_HELD = f"{_TO_YUV},loop=loop=-1:size=1:start=0,setpts=N/{renderer.FPS}/TB,fps={renderer.FPS}"


def _source(image: str, pictures: dict[str, Path]) -> list[str]:
    if image == BLACK:
        return ["-f", "lavfi", "-i", f"color=black:s={WIDTH}x{HEIGHT}:r={renderer.FPS}:d={1 / renderer.FPS:.6f}"]
    return ["-framerate", str(renderer.FPS), "-i", str(pictures[image])]


class _Pieces:
    """The encoded pieces of one video, each made once, with one keyframe."""

    def __init__(self, scratch: Path, pictures: dict[str, Path]):
        self.scratch, self.pictures, self.made = scratch, pictures, {}

    def _encode(self, key: tuple, inputs: list[str], graph: str, frames: int) -> Path:
        if key in self.made:
            return self.made[key]
        out = self.scratch / f"piece_{len(self.made):04d}.mp4"
        rc, log = renderer._run(["ffmpeg", "-nostdin", "-y", *inputs, "-filter_complex", graph, "-map", "[v]", "-an",
                                 *renderer._video_args(HEIGHT, grain=False, gop=frames),
                                 "-frames:v", str(frames), "-r", str(renderer.FPS), str(out)], timeout=900)
        if rc != 0:
            raise RuntimeError(f"ffmpeg story picture failed: {log[-1500:]}")
        self.made[key] = out
        return out

    def hold(self, image: str, frames: int) -> list[Path]:
        """`frames` pictures of a held `image`. The part that isn't whole
        units goes into the first piece, so that every piece but a very short
        hold's is at least a unit long: the encoder then draws them all the
        same, and the picture's texture doesn't change where they meet."""
        def piece(n: int) -> Path:
            return self._encode((image, n), _source(image, self.pictures), f"[0:v]{_HELD}[v]", n)

        units, rest = divmod(frames, UNIT)
        if not rest:
            return [piece(UNIT)] * units
        return [piece(UNIT + rest), *[piece(UNIT)] * (units - 1)] if units else [piece(rest)]

    def dissolve(self, a: str, b: str, frames: int, after: int = 0) -> Path:
        """`a` becoming `b` in `frames` pictures, and `after` more of `b`."""
        return self._encode((a, b, frames, after), [*_source(a, self.pictures), *_source(b, self.pictures)],
                            f"[0:v]{_HELD}[a];[1:v]{_HELD}[b];"
                            f"[a][b]xfade=transition=fade:duration={frames / renderer.FPS:.4f}:offset=0[v]", frames + after)


def compose(*, audio: Path, total: float, states: list[State], pictures: dict[str, Path], scratch: Path,
            should_stop: Optional[Callable[[], bool]] = None) -> tuple[Path, list[str]]:
    """The finished video in `scratch` and its log lines. `total` is the
    sound's length; `pictures` are fit_picture files by the names `states`
    use. Cancel (`should_stop`) stops any step (renderer.RenderStopped)."""
    end = math.ceil(total * renderer.FPS)
    scratch = scratch.resolve()  # the list of pieces is read from its own folder
    stop = renderer._STOP.set(should_stop)
    try:
        made = _Pieces(scratch, pictures)
        pieces: list[Path] = []
        showing = BLACK
        for i, s in enumerate(states):
            until = states[i + 1].at if i + 1 < len(states) else end
            held = until - s.at - s.dissolve
            short = held if held < SHORTEST else 0
            pieces.append(made.dissolve(showing, s.image, s.dissolve, short))
            pieces += made.hold(s.image, held - short)
            showing = s.image
        video_check.same_headers(pieces)
        listing = scratch / "pieces.txt"
        listing.write_text("".join(f"file '{p.as_posix()}'\n" for p in pieces), encoding="utf-8")
        final = scratch / "final.mp4"
        rc, log = renderer._run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-i", str(audio),
             "-map", "0:v:0", "-map", "1:a:0", "-map_chapters", "1", "-c", "copy", "-movflags", "+faststart",
             str(final)], timeout=renderer._mux_timeout(total), stall=renderer.STALL_SECONDS)
        renderer._watched_failure(rc, log, "putting the video together")
        if rc != 0:
            raise RuntimeError(f"ffmpeg story video failed: {log[-1500:]}")
        said = video_check.check_delivered(final, pieces, frames=end, fps=renderer.FPS, copied=True)
        sound = audio_seconds(final)
        if abs(sound - total) > 0.25:
            raise video_check.VideoCheckFailed(f"the sound in the video is {sound:.2f} s long, not {total:.2f} s")
        return final, [f"story video: {len(states)} changes, {len(made.made)} pieces made, {len(pieces)} joined", *said]
    finally:
        renderer._STOP.reset(stop)


def audio_seconds(path: Path) -> float:
    rc, said = renderer._run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=duration",
                              "-of", "csv=p=0", str(path)])
    try:
        return float(said.strip().split(",")[0]) if rc == 0 else 0.0
    except ValueError:
        return 0.0
