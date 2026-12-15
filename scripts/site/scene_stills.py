#!/usr/bin/env python3
"""Cut the landing's still pictures of the recorded scenes from the frames of the same capture (#173).

    python3 -I scripts/site/scene_stills.py <recordings dir>

``<recordings dir>`` is what the capture step of scripts/site/record_site.py wrote (one directory for each
scene and language, with ``timeline.json`` and the frames as PNG). A recording's own poster is its last
frame, the whole window made small: its band cannot be read on the page, and the scene whose title is the
password prompt showed the window after it. So, for each recording in ``site/assets/clips/manifest.json``:

* ``<scene>-<locale>-still.webp`` and ``-still-narrow.webp``: the frame that shows what the scene's title
  says, cut towards the top left of the window so that the band is read without help (the narrow one is a
  smaller cut for a phone). For ``protected-unlocks`` that frame is the unlock page with the password typed
  (the timeline's ``highlight``), cut around the page's card;
* ``<scene>-<locale>-detail.webp``: the band of the window the scene ends in, at the capture's own scale.

Nothing is drawn or put together: a still is one rectangle of one frame, without the cursor the videos get
afterwards. The frames are not in the repository, so ``stills.json`` names the WebM by its SHA-256 and says which frame
each still is, from which time of the encoded video it is on screen (``shown_s``: the first and the end of the
frames that show it, at the video's frame rate), and its rectangle; the script refuses frames whose timeline is
not the capture the manifest describes (its time and the recording script's blob), frame files that are not the
recorder's own (``NNNN.png``, a regular file in the scene's directory, with the SHA-256 the timeline recorded for
it), and a still the video never shows. It writes the stills and ``stills.json`` as one set
(scripts/site/publish_set.py), one run at a time.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import record_site  # the recorder's own checks of what a capture holds, and its frame rate
from clip_identity import webm_sha256
from publish_set import exclusive, publish

ROOT = Path(__file__).resolve().parents[2]
CLIPS = ROOT / "site" / "assets" / "clips"
BUDGET = 150_000  # a still is part of the page's first view of a scene
WINDOW = {"wide": (0, 0, 800, 500), "narrow": (0, 0, 448, 280)}  # x, y, w, h in CSS px of the 1280x800 window
DETAIL = (0, 0, 384, 44)  # the band, which shares its row with the start of the toolbar
DETAIL_OWN_ROW = (0, 0, 384, 27)  # where a long cue gives the band a row to itself
CUTS = {
    "profile-opens": {"frame": "poster", **WINDOW},
    "link-routed": {"frame": "poster", **WINDOW, "detail": DETAIL_OWN_ROW},
    # The unlock page's card is centred in the window: the wide cut keeps the window's title above it (the
    # page tells the reader to check it), the narrow one is the card from the profile's name to the button.
    "protected-unlocks": {"frame": "highlight", "wide": (225, 0, 800, 500), "narrow": (452, 234, 448, 272)},
}


def frame_at(timeline: dict, t: float) -> dict:
    """The frame on screen at ``t``: the last one captured at or before it."""
    return max((f for f in timeline["frames"] if f["t"] <= t), key=lambda f: f["t"])


def shown_s(timeline: dict, file: str) -> list[float]:
    """When the encoded video shows a captured frame: from its first video frame to the end of its last, in s.
    The video takes, at each of its frames, the last capture at or before that time (record_site.compose_frames),
    so a capture is on screen from the next frame on, not from the time it was taken."""
    fps = record_site.FPS
    frames = [i for i in range(record_site.frame_count(timeline)) if record_site.frame_at(timeline["frames"], i / fps) == file]
    if not frames:
        raise SystemExit(f"{file}: no frame of the encoded video shows it")
    return [round(frames[0] / fps, 3), round((frames[-1] + 1) / fps, 3)]


def cut(frame: Path, box: tuple, scale: float, lossless: bool, captured_px: list[int]) -> tuple[bytes, tuple[int, int]]:
    x, y, w, h = box
    image = Image.open(frame).convert("RGB")
    if list(image.size) != list(captured_px):  # Pillow would pad a rectangle that leaves a smaller frame
        raise SystemExit(f"{frame.name}: {image.width}x{image.height} px, not the capture's {captured_px[0]}x{captured_px[1]}")
    # The size is rounded once, not each edge, as capture_site.py does and as stills.json's `px` is checked.
    left, top = round(x * scale), round(y * scale)
    right, bottom = left + round(w * scale), top + round(h * scale)
    if left < 0 or top < 0 or right > image.width or bottom > image.height:
        raise SystemExit(f"{frame.name}: the rectangle {box} leaves the frame")
    image = image.crop((left, top, right, bottom))
    out = io.BytesIO()
    if lossless:
        image.save(out, "WEBP", lossless=True, quality=100, method=6)
    else:
        image.save(out, "WEBP", quality=84, method=6)
    return out.getvalue(), image.size


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    with exclusive(CLIPS):  # one run at a time: two would stage the same names
        return make(Path(argv[0]))


def frame_png(src: Path, frame: dict) -> Path:
    """The frame's file, as the recorder wrote it: its own name, a regular file in the scene's directory, and the
    bytes whose SHA-256 the timeline recorded (a frame of the same name and size from another run is not it)."""
    path = record_site.captured(src / frame["file"])
    if "sha256" not in frame:
        raise ValueError(f"{frame['file']}: the timeline records no SHA-256 for it (a capture from before #908): record again")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != frame.get("sha256"):
        raise ValueError(f"{frame['file']}: SHA-256 {digest} is not the one the timeline recorded ({frame['sha256']})")
    return path


def make(frames_root: Path) -> int:
    manifest = json.loads((CLIPS / "manifest.json").read_text(encoding="utf-8"))
    stills: dict[str, dict] = {}
    written: dict[str, bytes] = {}
    for key, clip in manifest["recordings"].items():
        src = frames_root / key
        try:  # the recorder's checks: its own frame names, regular files in the scene's directory, never a link
            source_sha256 = webm_sha256(CLIPS, key, clip)
            timeline = json.loads(record_site.captured(src / "timeline.json").read_text(encoding="utf-8"))
            record_site.check_timeline(timeline, clip["scene"], clip["locale"])
        except ValueError as e:
            raise SystemExit(f"{key}: {e}") from None
        same = (timeline["captured"], timeline["script_blob"]) == (clip["capture"]["utc"], clip["capture"]["script_blob"])
        if not same or timeline["buildid"] != clip["capture"]["buildid"]:
            raise SystemExit(f"{key}: these frames are not the capture the manifest describes")
        spec = CUTS[clip["scene"]]
        last = next(f for f in timeline["frames"] if f["file"] == timeline["poster"])
        shown = last if spec["frame"] == "poster" else frame_at(timeline, timeline[spec["frame"]])
        for suffix, frame, box, lossless in (
            ("still", shown, spec["wide"], False),
            ("still-narrow", shown, spec["narrow"], False),
            ("detail", last, spec.get("detail", DETAIL), True),
        ):
            name = f"{key}-{suffix}.webp"
            try:
                path = frame_png(src, frame)
            except ValueError as e:
                raise SystemExit(f"{key}: {e}") from None
            data, size = cut(path, box, timeline["scale"], lossless, clip["captured_px"])
            if len(data) >= BUDGET:  # under it, as the site's test requires of a served still
                raise SystemExit(f"{name}: {len(data)} bytes, not under the budget of {BUDGET}")
            written[name] = data
            stills[name] = {
                "recording": key,
                "source_webm_sha256": source_sha256,
                "frame": frame["file"],
                "t": frame["t"],
                "shown_s": shown_s(timeline, frame["file"]),
                "crop_css": dict(zip("xywh", box, strict=True)),
                "scale": timeline["scale"],
                "px": list(size),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
    record = {
        "schema": 1,
        "script": "scripts/site/scene_stills.py",
        "source": "frames of the captures that manifest.json describes (same capture time, build and recording script),"
        " as captured: before the cursor and the click ripples are drawn",
        "edits": ["one rectangle of one frame; nothing drawn, nothing put together"],
        "encoders": {"still": "Pillow WebP q84", "detail": "Pillow WebP lossless"},
        "budget_bytes_per_file": BUDGET,
        "stills": stills,
    }
    text = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
    publish({**{CLIPS / name: data for name, data in written.items()}, CLIPS / "stills.json": text.encode("utf-8")})
    print(f"{len(written)} stills, {sum(map(len, written.values())) // 1024} KiB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
