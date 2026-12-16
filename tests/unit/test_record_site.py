"""The site's recording pipeline (scripts/site/record_site.py, #173): its timeline arithmetic, the checks compose
makes before it publishes, that the committed samples are what the media policy says, and that the capture step
stays out of the integration suite. The capture itself needs the build and runs through the integration runner;
drawing and encoding need Pillow and ffmpeg and are checked by running them (docs/design/site-redesign.md)."""

from __future__ import annotations

import base64
import contextlib
import fnmatch
import hashlib
import io
import json
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import typing
import unittest
import unittest.mock
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "site"))

import record_site  # noqa: E402


def png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = b"".join(b"\0" + b"\0\0\0" * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def webp(loops: int, durations: list[int]) -> bytes:
    """The container of an animated WebP, with no image data: enough for what record_site reads from it."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return kind + struct.pack("<I", len(data)) + data + b"\0" * (len(data) & 1)

    frames = b"".join(chunk(b"ANMF", bytes(12) + ms.to_bytes(3, "little") + b"\0" + b"x") for ms in durations)
    body = b"WEBP" + chunk(b"VP8X", bytes(10)) + chunk(b"ANIM", bytes(4) + struct.pack("<H", loops)) + frames
    return b"RIFF" + struct.pack("<I", len(body)) + body


class EaseTest(unittest.TestCase):
    def test_starts_and_ends_still_and_never_overshoots(self):
        self.assertEqual(record_site.ease(0), 0)
        self.assertEqual(record_site.ease(1), 1)
        self.assertAlmostEqual(record_site.ease(0.5), 0.5)
        values = [record_site.ease(i / 100) for i in range(101)]
        self.assertEqual(values, sorted(values))
        self.assertTrue(all(0 <= v <= 1 for v in values))
        self.assertLess(record_site.ease(0.05), 0.05)  # slow start
        self.assertGreater(record_site.ease(0.95), 0.95)  # slow stop
        self.assertEqual((record_site.ease(-1), record_site.ease(2)), (0, 1))


class CursorTest(unittest.TestCase):
    KEYS: typing.ClassVar = [
        {"t": 1.0, "xy": [0, 0]},
        {"t": 2.0, "xy": [100, 50]},
        {"t": 3.0, "xy": None},
        {"t": 4.0, "xy": [10, 10]},
    ]

    def test_hidden_before_the_first_key_and_after_a_hide(self):
        self.assertIsNone(record_site.cursor_at(self.KEYS, 0.5))
        self.assertIsNone(record_site.cursor_at(self.KEYS, 3.5))
        self.assertIsNone(record_site.cursor_at([], 1))

    def test_eased_between_keys_and_still_on_a_key(self):
        self.assertEqual(record_site.cursor_at(self.KEYS, 1.0), (0, 0))
        self.assertEqual(record_site.cursor_at(self.KEYS, 1.5), (50, 25))
        x, _ = record_site.cursor_at(self.KEYS, 1.25)
        self.assertLess(x, 25)  # eased, not linear
        self.assertEqual(record_site.cursor_at(self.KEYS, 2.5), (100, 50))  # the next key hides it: stays put till then
        self.assertEqual(record_site.cursor_at(self.KEYS, 9), (10, 10))

    def test_moves_of_the_recorder_hold_still_between_moves(self):
        rec = record_site.Recorder.__new__(record_site.Recorder)
        rec.t, rec.keys, rec.xy, rec.scale, rec.clicks = 0.0, [], None, 1.5, []
        rec.move((300, 300), 0.5)
        rec.hold(2.0)
        rec.move((600, 300), 0.5)
        rec.click()
        self.assertEqual(record_site.cursor_at(rec.keys, 1.5), (300, 300))
        self.assertEqual(record_site.cursor_at(rec.keys, 3.0), (600, 300))
        self.assertEqual(rec.clicks, [{"t": 3.0, "xy": [600, 300]}])
        self.assertLess(rec.keys[0]["xy"][0], 300)  # the first move comes in from somewhere, not out of nowhere


class FramesTest(unittest.TestCase):
    def test_the_last_frame_taken_at_or_before_the_time_is_shown(self):
        frames = [{"t": 0.0, "file": "a"}, {"t": 1.0, "file": "b"}, {"t": 1.5, "file": "c"}]
        self.assertEqual([record_site.frame_at(frames, t) for t in (0, 0.99, 1.0, 1.4, 7)], ["a", "a", "b", "b", "c"])

    def test_ripples_run_for_their_length_only(self):
        clicks = [{"t": 1.0, "xy": [5, 6]}]
        self.assertEqual(record_site.ripples_at(clicks, 0.9), [])
        self.assertEqual(record_site.ripples_at(clicks, 1.0), [(5, 6, 0.0)])
        self.assertEqual(record_site.ripples_at(clicks, 1.01 + record_site.CLICK_LENGTH), [])

    def test_duration_holds_the_last_frame(self):
        timeline = {"frames": [{"t": 0, "file": "a"}, {"t": 4.0, "file": "b"}], "cursor": [{"t": 4.5, "xy": None}]}
        self.assertEqual(record_site.duration_of(timeline), 4.5 + record_site.TAIL)
        # A hold after the last frame (the result left on screen) counts.
        self.assertEqual(record_site.duration_of({**timeline, "end": 7.0}), 7.0 + record_site.TAIL)

    def test_the_short_loop_lasts_five_seconds_at_most_from_the_highlight(self):
        self.assertEqual(record_site.loop_window({"highlight": 2.0}, 12.0), (2.0, 2.0 + record_site.LOOP_MAX))
        self.assertEqual(record_site.loop_window({"highlight": 9.0}, 12.0), (9.0, 12.0))
        self.assertEqual(record_site.loop_window({"highlight": None}, 12.0), (12.0 - record_site.LOOP_MAX, 12.0))
        self.assertEqual(record_site.loop_window({}, 3.0), (0.0, 3.0))
        self.assertLessEqual(record_site.LOOP_MAX, 5.0)  # WCAG 2.2.2: what moves by itself stops within 5 s

    def test_the_short_loop_shows_the_window_the_scene_cuts_to_however_late_it_opened(self):
        """An unlock may take up to 25 s on a slow host: the loop then starts later, so the window still gets its part."""
        shows, longest = record_site.LOOP_SHOWS, record_site.LOOP_MAX
        cut = {"highlight": 6.0, "cuts": [{"t": 9.0}]}
        self.assertEqual(record_site.loop_window(cut, 13.0), (6.0, 11.0))  # the cut is early enough: from the highlight
        late = {"highlight": 6.0, "cuts": [{"t": 2.0}, {"t": 24.0}]}  # the last cut is the one that counts
        start, stop = record_site.loop_window(late, 28.0)
        self.assertEqual((start, stop), (24.0 + shows - longest, 24.0 + shows))
        self.assertTrue(start <= 24.0 <= stop - shows)
        self.assertGreaterEqual(shows, 1.0)

    def test_the_video_is_never_shorter_than_the_scene_and_its_length_is_a_whole_number_of_frames(self):
        timeline = {"frames": [{"t": 0, "file": "0000.png"}], "cursor": [], "end": 9.719}  # 10.319 s with the tail
        self.assertEqual(record_site.frame_count(timeline), 310)  # 10.333 s: what the manifest and the captions say
        self.assertEqual(record_site.frame_count({**timeline, "end": 9.4}), 300)  # exactly 10 s stays 10 s

    def test_the_short_loop_is_ten_frames_a_second_inside_its_window(self):
        self.assertEqual((record_site.FPS, record_site.LOOP_STEP, record_site.LOOP_MS), (30, 3, 100))  # 10 a second at most
        self.assertEqual(record_site.loop_frames((2.0, 7.0)), list(range(60, 210, 3)))  # 50 frames of 100 ms: 5 s
        self.assertEqual(record_site.loop_frames((9.0, 10.0)), [270, 273, 276, 279, 282, 285, 288, 291, 294, 297])
        # A window that starts between two frames starts at the next one (frame 92 is at 3.067 s, before the highlight),
        # and ends before the first frame at or after its end.
        self.assertEqual(record_site.loop_frames((3.07, 8.07)), list(range(93, 243, 3)))
        self.assertEqual(record_site.loop_frames((3.07, 3.5)), [93, 96, 99, 102])
        self.assertEqual(len(record_site.loop_frames((0.0, 60.0))), 50)  # never more than 5 s

    def test_a_loop_is_read_back_from_its_file(self):
        self.assertEqual(record_site.webp_animation(webp(1, [100, 2400, 2500])), (1, 5000))
        self.assertEqual(record_site.webp_animation(webp(0, [80] * 63)), (0, 5040))  # endless and too long: refused
        with self.assertRaises(ValueError):
            record_site.webp_animation(png(1, 1))
        with self.assertRaises(ValueError):
            record_site.webp_animation(b"RIFF\x04\0\0\0WEBP")  # a still image

    def test_png_size_is_read_from_the_header(self):
        self.assertEqual(record_site.png_size(png(3, 2)), (3, 2))
        with self.assertRaises(ValueError):
            record_site.png_size(b"GIF89a" + bytes(30))


class FrameHashTest(unittest.TestCase):
    def test_each_frame_is_recorded_with_the_hash_of_its_bytes(self):
        """#908: scene_stills.py cuts the frame the timeline describes, not one of the same name and size that another
        run left in the folder: the timeline holds each frame's SHA-256, of the bytes written."""
        data = png(4, 2)
        m = unittest.mock.Mock()
        m.send.return_value = {"value": base64.b64encode(data).decode()}
        m.execute.side_effect = [None, 4]  # the remotecontrol attribute removed, then innerWidth
        with tempfile.TemporaryDirectory() as tmp:
            rec = record_site.Recorder(Path(tmp), "link-routed", "en-US")
            name = rec.shot(m)
            self.assertEqual(rec.frames, [{"t": 0.0, "file": name, "sha256": hashlib.sha256(data).hexdigest()}])
            self.assertEqual((rec.dir / name).read_bytes(), data)


class CaptionsTest(unittest.TestCase):
    def test_webvtt(self):
        text = record_site.webvtt([{"t": 0, "text": "Um"}, {"t": 2.5, "text": "Dois --> três"}], 3661.0049)
        self.assertEqual(
            text.splitlines(),
            ["WEBVTT", "", "1", "00:00:00.000 --> 00:00:02.500", "Um", "", "2", "00:00:02.500 --> 01:01:01.005",
             "Dois → três"],
        )  # fmt: skip

    def test_a_caption_that_cannot_be_read_in_its_time_is_reported(self):
        cues = [
            {"t": 0.0, "text": "In the “Personal” profile, the work intranet's address is typed."},
            {"t": 3.995, "text": "A rule sends that site to the “Work” profile."},  # 45 characters in about 1 s
            {"t": 5.019, "text": "The link opens in the “Work” window, and the band says the rule did it."},
        ]
        fast = record_site.fast_cues(cues, 10.333)
        self.assertEqual(len(fast), 1)
        self.assertIn("A rule sends that site", fast[0])
        self.assertEqual(record_site.fast_cues(cues, 6.0), [fast[0], record_site.fast_cues(cues[2:], 6.0)[0]])  # the last one too
        self.assertEqual(record_site.fast_cues([{"t": 0.0, "text": "x" * 40}], 2.0), [])  # 20 a second is the limit
        self.assertEqual(len(record_site.fast_cues([{"t": 0.0, "text": "x" * 41}], 2.0)), 1)
        self.assertEqual(len(record_site.fast_cues([{"t": 1.0, "text": "x"}, {"t": 1.0, "text": "y" * 3}], 9.0)), 1)
        # Measured as the WebVTT file says it, in whole milliseconds: 1.2 - 1.0 is a little less than 0.2 in floating point.
        self.assertEqual(record_site.fast_cues([{"t": 1.0, "text": "four"}], 1.2), [])
        self.assertEqual(len(record_site.fast_cues([{"t": 1.0, "text": "fives"}], 1.2)), 1)

    def test_a_scene_whose_captions_cannot_be_read_is_not_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = record_site.Recorder(Path(tmp), "link-routed", "en-US")
            rec.caption("A rule sends that site to the “Work” profile.")
            rec.hold(1.0)
            with self.assertRaisesRegex(RuntimeError, "too briefly"):
                rec.save("", {})
            self.assertEqual(list(rec.dir.iterdir()), [])

    def test_a_caption_starts_at_the_first_video_frame_that_shows_its_capture(self):
        """#891: a cue that names the window a scene cuts to came up to one frame before the video showed that window.
        The six cue times #891 measured, and the frame each window first shows at in the encoded video."""
        measured = {3.943: 3.967, 3.999: 4.0, 6.451: 6.467, 6.399: 6.4, 9.29: 9.3, 9.311: 9.333}
        for captured, shown in measured.items():
            self.assertEqual(record_site.shown_at(captured), shown, captured)
        fps = record_site.FPS
        for at in (0.0, 1 / fps, 0.5, 6.4, 6.4001, 6.438, 6.467, 9.3, 12.0):
            # The rule compose_frames shows the captures by (and scene_stills.shown_s reads stills by).
            frames = [{"t": 0.0, "file": "0000.png"}, {"t": round(at, 3), "file": "0001.png"}]
            timeline = {"frames": frames, "cursor": [], "end": 13.0}
            first = next(i for i in range(record_site.frame_count(timeline))
                         if record_site.frame_at(timeline["frames"], i / fps) == "0001.png")  # fmt: skip
            self.assertEqual(record_site.shown_at(round(at, 3)), round(first / fps, 3), at)
        cues = [{"t": 0.0, "text": "Um"}, {"t": 6.451, "text": "Dois"}]
        self.assertEqual(record_site.shown_captions(cues), [{"t": 0.0, "text": "Um"}, {"t": 6.467, "text": "Dois"}])
        self.assertEqual(cues[1]["t"], 6.451)  # the timeline keeps its capture times

    def test_the_capture_checks_its_captions_at_the_times_the_video_shows_them(self):
        """A cue readable at its capture times but not once compose starts it at the next video frame is refused by the
        capture, not later by compose, which would lose the whole set (#891)."""
        with tempfile.TemporaryDirectory() as tmp:
            rec = record_site.Recorder(Path(tmp), "link-routed", "en-US")
            rec.caption("x" * 40)  # 40 characters in exactly 2 s: the limit
            rec.hold(2.0)
            rec.caption("y")  # 2.0 s is a video frame; the first cue keeps its 2 s
            rec.hold(10.0)
            rec.size, rec.scale = (2, 2), 1.0
            rec.frames.append({"t": 0.0, "file": "0000.png"})
            rec.save("", {})
            # 41 characters in 2.066 s by the capture's times, in 2.033 s on video: it starts at 0.067 s, the next at 2.1 s.
            rec.captions = [{"t": 0.034, "text": "x" * 41}, {"t": 2.1, "text": "y"}]
            self.assertEqual(record_site.fast_cues(rec.captions, 12.6), [])  # readable by its capture times
            with self.assertRaisesRegex(RuntimeError, "too briefly"):
                rec.save("", {})

    def test_every_scene_has_captions_in_both_languages_with_the_same_count(self):
        for scene in record_site.SCENES:
            counts = {locale: len(record_site.TEXT[locale]["cap"][scene]) for locale in record_site.LOCALES}
            self.assertEqual(len(set(counts.values())), 1, (scene, counts))
            self.assertGreaterEqual(counts["pt-BR"], 2)


class WindowReadyTest(unittest.TestCase):
    """What a window must show before it is filmed (#891)."""

    def test_a_tab_on_gecko_s_error_page_is_not_loaded(self):
        page = "http://127.0.0.1:4040/recipes"
        record_site.pages_loaded([[page, page], ["http://localhost:4040/intranet", "http://localhost:4040/intranet"]])
        error = "about:neterror?e=connectionFailure&u=http%3A//127.0.0.1%3A4040/recipes"
        for loaded in ([[page, error]], [[page, page], [page, "about:certerror?e=x"]], [[page, None]], []):
            with self.subTest(loaded=loaded), self.assertRaisesRegex(RuntimeError, "did not load its page"):
                record_site.pages_loaded(loaded)

    def test_the_scripts_that_wait_for_the_pages_return_what_each_tab_shows(self):
        self.assertIn("documentURI", record_site.TABS_LOADED)
        for script in (record_site.OPEN_PAGES, record_site.RELOAD_PAGES, record_site.SELECTED_LOADED):
            self.assertIn(record_site.TABS_LOADED, script)
            self.assertTrue(script.endswith("return loaded;"), script)

    PAGE = "http://127.0.0.1:4040/recipes"
    ERROR = "about:neterror?e=connectionFailure&u=http%3A//127.0.0.1%3A4040/recipes"

    def ready(self, opened: list):
        """window_ready on a window whose OPEN_PAGES script reports `opened`; returns its error and the later steps run."""
        later = []

        def chrome(script):
            return "en-US" if script == "return Services.locale.appLocaleAsBCP47;" else None

        def chrome_async(_m, script, *_args):
            return opened if script == record_site.OPEN_PAGES else None

        with (
            unittest.mock.patch.object(record_site, "chrome_async", chrome_async),
            unittest.mock.patch.object(record_site, "blocker_settled", lambda _m: later.append("blocker")),
            unittest.mock.patch.object(record_site, "follow_selected_tab", lambda _m: later.append("follow")),
        ):
            try:
                record_site.window_ready(unittest.mock.Mock(chrome=chrome), [self.PAGE], "en-US")
                error = None
            except RuntimeError as raised:
                error = raised
        return error, later

    def test_a_window_whose_page_opened_on_an_error_page_is_not_filmed(self):
        error, later = self.ready([[self.PAGE, self.ERROR]])
        self.assertRegex(str(error), "did not load its page")
        self.assertEqual(later, [])
        self.assertEqual(self.ready([[self.PAGE, self.PAGE]]), (None, ["blocker", "follow"]))

    def routed(self, shown: str):
        """routed_page_shown on a work window whose selected tab shows `shown` once it is no longer busy."""
        scripts = []

        def chrome(script):
            scripts.append(script)
            return {record_site.ROUTED_NOTICE: "Opened here by a rule", record_site.ROUTED_BUSY: False}.get(script)

        def chrome_async(_m, script, *_args):
            self.assertEqual(script, record_site.SELECTED_LOADED)
            return [["http://localhost:4040/intranet", shown]]

        with (
            unittest.mock.patch.object(record_site, "chrome_async", chrome_async),
            unittest.mock.patch.object(record_site.time, "sleep"),
        ):
            said = record_site.routed_page_shown(unittest.mock.Mock(chrome=chrome))
        self.assertEqual(scripts, [record_site.ROUTED_SELECT, record_site.ROUTED_NOTICE, record_site.ROUTED_BUSY])
        return said

    def test_a_routed_tab_on_an_error_page_is_not_filmed(self):
        self.assertEqual(self.routed("http://localhost:4040/intranet"), "Opened here by a rule")
        with self.assertRaisesRegex(RuntimeError, "did not load its page"):
            self.routed("about:neterror?e=connectionFailure&u=http%3A//localhost%3A4040/intranet")

    def settle(self, clears_after: int | None, reloaded: str = PAGE):
        """blocker_settled on a window whose late mark goes once `clears_after` reloads were made (never, for None),
        and whose tab shows `reloaded` after each reload."""
        reloads, looks = [], []

        def chrome(script):
            self.assertEqual(script, record_site.BLOCKER_LATE)
            looks.append(len(reloads))
            return clears_after is None or len(reloads) < clears_after

        def reload(_m, script):
            self.assertEqual(script, record_site.RELOAD_PAGES)
            reloads.append(script)
            return [[self.PAGE, reloaded]]

        with (
            unittest.mock.patch.object(record_site, "chrome_async", reload),
            unittest.mock.patch.object(record_site.time, "sleep"),
        ):
            try:
                record_site.blocker_settled(unittest.mock.Mock(chrome=chrome))
                error = None
            except RuntimeError as raised:
                error = raised
        return error, len(reloads), looks

    def test_a_mark_that_clears_on_the_last_reload_is_looked_for_again(self):
        error, reloads, looks = self.settle(clears_after=record_site.BLOCKER_RELOADS)
        self.assertIsNone(error)
        self.assertEqual(reloads, record_site.BLOCKER_RELOADS)
        self.assertEqual(looks[-8:], [record_site.BLOCKER_RELOADS] * 8)  # two seconds without the mark after it

    def test_a_window_still_marked_after_the_last_reload_fails(self):
        error, reloads, looks = self.settle(clears_after=None)
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(reloads, record_site.BLOCKER_RELOADS)
        self.assertEqual(looks[-1], record_site.BLOCKER_RELOADS)  # observed after the last reload, then failed

    def test_a_window_that_is_never_marked_is_not_reloaded(self):
        self.assertEqual(self.settle(clears_after=0)[:2], (None, 0))

    def test_a_reload_that_ends_on_an_error_page_fails_at_once(self):
        error, reloads, _looks = self.settle(clears_after=None, reloaded=self.ERROR)
        self.assertRegex(str(error), "did not load its page")
        self.assertEqual(reloads, 1)


class SettingsPaneTest(unittest.TestCase):
    """The Settings steps of the scenes on a fake chrome: what the page answers decides whether the scene goes on."""

    BUTTON = "d.querySelector('#unlock')"

    def point(self, in_view: bool):
        chrome = unittest.mock.Mock(return_value=[100.0, 50.0, 1.5, in_view])
        return record_site.prefs_point(unittest.mock.Mock(chrome=chrome), self.BUTTON)

    def test_a_button_wholly_in_view_is_pointed_at_in_device_pixels(self):
        self.assertEqual(self.point(True), (150.0, 75.0))

    def test_a_button_not_wholly_in_view_fails_the_scene(self):
        """The drawn cursor would point outside the frame (#1362)."""
        with self.assertRaisesRegex(RuntimeError, r"not wholly in Settings' view: d\.querySelector\('#unlock'\)"):
            self.point(False)

    def pane(self, group):
        """open_profiles_pane on a pane whose first-group check answers `group`; returns its error and the notes."""
        rec = unittest.mock.Mock(notes=[])

        def chrome(script):
            if "nulavioHere" in script:
                return group
            return "moz-box-item" in script or None  # the pane is there; the other steps return nothing

        with unittest.mock.patch.object(record_site.time, "sleep"):
            try:
                record_site.Scenes.open_profiles_pane(object.__new__(record_site.Scenes), rec, unittest.mock.Mock(chrome=chrome))
                error = None
            except RuntimeError as raised:
                error = raised
        return error, rec.notes

    def test_a_pane_left_as_scrolled_notes_the_scroll(self):
        self.assertEqual(self.pane([False, -12.0]), (None, [record_site.SETTINGS_NOTE]))
        self.assertEqual(self.pane([False, 0.5]), (None, [record_site.SETTINGS_NOTE]))

    def test_a_pane_scrolled_back_up_notes_that_too(self):
        """#1362: the first scroll's note alone would say the list ends at the bottom, and it no longer does."""
        self.assertEqual(self.pane([True, 0]), (None, [record_site.SETTINGS_NOTE, record_site.SETTINGS_BACK_NOTE]))

    def test_a_first_group_still_under_the_search_field_fails_the_scene(self):
        error, notes = self.pane([True, 3.0])
        self.assertRegex(str(error), r"starts under the search field \(3\.0 px\)")
        self.assertEqual(notes, [])

    def test_a_group_or_search_field_not_found_says_so(self):
        """A selector that matches nothing is not an overlap: the message names what was not found."""
        error, notes = self.pane(None)
        self.assertEqual(str(error), "Settings' first group or its search field was not found")
        self.assertEqual(notes, [])


class PersonalLookTest(unittest.TestCase):
    """#1362: the first profile of every scene gets the personal template's avatar and colour before the first frame,
    on a fake chrome. The engine draws that profile's avatar at random, once a briefcase beside the work profile's."""

    class Shot(Exception):
        """Raised by the first step that films, prepares a window or creates a profile: the scene stops there."""

    def test_the_constants_are_the_personal_template(self):
        shell = (ROOT / "browser" / "shell" / "modules" / "NulavioProfiles.sys.mjs").read_text(encoding="utf-8")
        avatar, color = record_site.PERSONAL_LOOK
        self.assertIn(f'{{ id: "personal", avatar: "{avatar}", color: "{color}" }}', shell)
        self.assertEqual(record_site.PERSONAL_LOOK, ("heart", "lima"))

    def look(self, answers: list):
        """personal_look on a chrome whose scripts answer `answers` in turn; returns the calls, the error and the notes."""
        rec = unittest.mock.Mock(notes=[])
        chrome = unittest.mock.Mock(side_effect=answers)
        with (
            unittest.mock.patch.object(record_site, "chrome_async", chrome),
            unittest.mock.patch.object(record_site.time, "sleep"),
        ):
            try:
                record_site.personal_look(rec, "m")
                error = None
            except RuntimeError as raised:
                error = raised
        return chrome.call_args_list, error, rec.notes

    def test_the_current_profile_gets_heart_and_lima_and_the_band_is_waited_for(self):
        calls, error, notes = self.look([7, False, True])
        self.assertIsNone(error)
        self.assertEqual(calls[0], unittest.mock.call("m", record_site.PERSONAL_SET, "heart", "lima"))
        for word in ("P.ensureStore()", "P.current()", "P.update(here.id, {avatar: args[0], color: args[1]})"):
            self.assertIn(word, record_site.PERSONAL_SET)
        self.assertLess(record_site.PERSONAL_SET.index("P.ensureStore()"), record_site.PERSONAL_SET.index("P.current()"))
        self.assertEqual(calls[1:], [unittest.mock.call("m", record_site.PERSONAL_SHOWN, "heart", "lima")] * 2)
        self.assertEqual(notes, [record_site.PERSONAL_NOTE])

    def test_a_current_profile_that_cannot_be_found_fails_the_scene(self):
        calls, error, notes = self.look([None])
        self.assertEqual(str(error), "the current profile was not found, so its avatar and colour cannot be set")
        self.assertEqual(len(calls), 1)
        self.assertEqual(notes, [])

    def test_a_band_that_never_shows_them_fails_the_scene(self):
        clock = iter(range(0, 1000, 10))
        with unittest.mock.patch.object(record_site.time, "monotonic", lambda: next(clock)):
            _calls, error, notes = self.look([7] + [False] * 10)
        self.assertRegex(str(error), "the personal profile's avatar and colour in the band")
        self.assertEqual(notes, [])

    def test_each_scene_sets_it_before_it_creates_a_profile_prepares_a_window_or_films(self):
        order = []

        def step(name, stop=False):
            def run(*_args, **_kwargs):
                order.append(name)
                if stop:
                    raise self.Shot(name)

            return run

        for scene in record_site.SCENES:
            with self.subTest(scene=scene):
                order.clear()
                rec = unittest.mock.Mock(notes=[], shot=step("shot", True), caption=step("caption", True))
                session = unittest.mock.Mock(start=step("start"))
                scenes = record_site.Scenes.__new__(record_site.Scenes)
                with (
                    unittest.mock.patch.object(record_site, "personal_look", step("personal")),
                    unittest.mock.patch.object(record_site, "chrome_async", step("chrome", True)),
                    unittest.mock.patch.object(record_site, "window_ready", step("window", True)),
                    unittest.mock.patch.object(record_site, "prepare_profile", step("prepare", True)),
                    unittest.mock.patch.object(record_site.time, "sleep"),
                    self.assertRaises(self.Shot),
                ):
                    getattr(scenes, scene.replace("-", "_"))(rec, session, unittest.mock.Mock(), "en-US", [])
                self.assertEqual(order[:2], ["start", "personal"])
                self.assertEqual(order.count("personal"), 1)


class WatchTest(unittest.TestCase):
    """Recorder.watch on a fake clock: each frame takes 0.25 s."""

    def watch(self, seconds: float, until, after: float):
        clock = [0.0]
        with tempfile.TemporaryDirectory() as tmp:
            rec = record_site.Recorder(Path(tmp), "protected-unlocks", "en-US")

            def shot(_m):
                rec.frames.append({"t": round(rec.t, 3), "file": f"{len(rec.frames):04d}.png"})
                clock[0] += 0.25

            rec.shot = shot
            with unittest.mock.patch.object(record_site, "time", unittest.mock.Mock(monotonic=lambda: clock[0])):
                rec.watch(None, seconds, until=until and (lambda: until(clock[0])), after=after)
        return rec

    def test_a_state_first_seen_at_the_limit_is_still_filmed_for_after_seconds(self):
        """#891: the unlock page's success came on the last allowed look; no frame showed it, yet the transcript quoted it."""
        rec = self.watch(1.0, until=lambda now: now >= 1.0, after=0.6)
        shown = [f["t"] for f in rec.frames if f["t"] >= 1.0]  # taken once the state held
        self.assertEqual(shown, [1.0, 1.25, 1.5])
        self.assertGreaterEqual(rec.t - 1.0, 0.6)

    def test_a_state_seen_early_ends_the_watch_after_seconds(self):
        rec = self.watch(25.0, until=lambda now: now >= 0.5, after=0.5)
        self.assertEqual([f["t"] for f in rec.frames], [0.0, 0.25, 0.5, 0.75])
        self.assertEqual(rec.t, 1.0)

    def test_a_watch_without_a_state_lasts_its_seconds_and_one_that_never_comes_fails(self):
        rec = self.watch(1.0, until=None, after=0.6)
        self.assertEqual(([f["t"] for f in rec.frames], rec.t), ([0.0, 0.25, 0.5, 0.75], 1.0))
        with self.assertRaisesRegex(RuntimeError, "did not come in 1.0 s"):
            self.watch(1.0, until=lambda _now: False, after=0.6)


class ComposeChecksTest(unittest.TestCase):
    """What compose checks before it writes anything to its output directory."""

    TIMELINE: typing.ClassVar = {
        "schema": 1,
        "scene": "link-routed",
        "locale": "en-US",
        "frames": [{"t": 0, "file": "0000.png"}],
        "poster": "0000.png",
    }

    def test_a_timeline_is_the_one_of_its_directory_and_names_only_this_scripts_frames(self):
        record_site.check_timeline(self.TIMELINE, "link-routed", "en-US")
        for change in (
            {"scene": "profile-opens"},  # another scene's timeline in this scene's directory
            {"locale": "pt-BR"},
            {"scene": "../../site/index"},
            {"frames": [{"t": 0, "file": "../../../etc/hostname"}]},
            {"frames": [{"t": 0, "file": "/etc/hostname"}]},
            {"poster": "../0000.png"},
            {"frames": []},
            {"schema": 2},
        ):
            with self.assertRaises(ValueError, msg=change):
                record_site.check_timeline({**self.TIMELINE, **change}, "link-routed", "en-US")

    def test_a_file_of_the_capture_is_a_regular_file_never_a_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            scene, elsewhere = Path(tmp) / "link-routed-en-US", Path(tmp) / "elsewhere"
            scene.mkdir()
            elsewhere.mkdir()
            (scene / "0000.png").write_bytes(png(1, 1))
            (elsewhere / "0000.png").write_bytes(png(1, 1))
            self.assertEqual(record_site.captured(scene / "0000.png"), scene / "0000.png")
            (scene / "0001.png").symlink_to(elsewhere / "0000.png")
            (Path(tmp) / "linked-scene").symlink_to(elsewhere)
            for path in (scene / "0001.png", Path(tmp) / "linked-scene" / "0000.png", scene / "0002.png", scene):
                with self.assertRaises(ValueError, msg=path):
                    record_site.captured(path)

    def test_a_capture_with_a_scene_missing_is_not_composed_and_nothing_is_written(self):
        """The set is made whole or not at all: no scene of an earlier run is kept beside the new ones."""
        with tempfile.TemporaryDirectory() as tmp:
            root, out = Path(tmp) / "recordings", Path(tmp) / "out"
            for scene in record_site.SCENES:
                for locale in record_site.LOCALES:
                    (root / f"{scene}-{locale}").mkdir(parents=True)
                    (root / f"{scene}-{locale}" / "timeline.json").write_text("{}", encoding="utf-8")
            (root / "link-routed-pt-BR" / "timeline.json").rename(root / "link-routed-pt-BR" / "timeline.json.part")
            out.mkdir()
            (out / "manifest.json").write_text("as it was", encoding="utf-8")
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                self.assertEqual(record_site.compose(root, out), 2)
                self.assertEqual(record_site.compose(Path(tmp), out), 2)  # the artifact root, not its recordings/
            self.assertIn("for link-routed-pt-BR:", said.getvalue())
            self.assertEqual([p.name for p in out.iterdir()], ["manifest.json"])
            self.assertEqual((out / "manifest.json").read_text(encoding="utf-8"), "as it was")

    def test_compose_takes_the_captures_directory_and_nothing_else(self):
        """No frame rate, size, budget or output directory to choose: nothing to validate."""
        said = io.StringIO()
        for extra in (["--out", "x"], ["--fps", "60"], ["--width", "0"], ["--budget", "1"], ["second-directory"]):
            with contextlib.redirect_stderr(said), self.assertRaises(SystemExit, msg=extra):
                record_site.main(["compose", "captures", *extra])

    def test_personal_values_are_found_where_they_can_be_and_fixed_text_is_not_mistaken_for_one(self):
        manifest = '{"locale": "en-US", "harness": "ci/containers/fedora-release-itest", "notes": ["a work profile"]}'
        seen = ["On screen: the address “http://localhost:36017/intranet” is typed; its data is encrypted."]
        found = record_site.personal_values
        self.assertEqual(found(manifest, seen, "/home/someone", "en", "fedora"), [])  # parts of the fixed text
        self.assertEqual(found(manifest, seen, "/home/someone", "work", "localhost"), [])  # only what was read counts
        self.assertEqual(found(manifest, seen, "/home/someone", "someone", "localhost.localdomain"), [])
        self.assertEqual(found(manifest + "/home/someone/x", seen, "/home/someone", "", ""), ["/home/someone"])
        self.assertEqual(found(manifest, [*seen, "the band reads “someone · desk-7”"], "/root", "someone", "desk-7"),
                         ["someone", "desk-7"])  # fmt: skip
        self.assertEqual(found(manifest, ["the address “http://desk-7.example:1/” is typed"], "/", "", "desk-7"), [])
        self.assertEqual(found(manifest, ["desk-7.example and sub.desk-7"], "/", "", "desk-7"), [])
        self.assertEqual(found(manifest, ["encrypted"], "", "en", "crypt"), [])  # a word, not a part of one

    def test_only_browser_words_of_the_persisted_recording_are_personal(self):
        for locale in record_site.LOCALES:
            cases = [
                ("profile-opens", record_site.profile_transcript(locale, "screen · «Desk»"), ["screen · «Desk»"]),
                ("link-routed", record_site.routed_transcript(locale, "http://localhost:4040/intranet", "desk-7"), ["desk-7"]),
                ("protected-unlocks", record_site.unlock_transcript(locale, "lab", "Welcome “back”"), ["Welcome “back”", "lab"]),
                ("protected-unlocks", record_site.unlock_transcript(locale, "lab", None), ["lab"]),
            ]
            for scene, transcript, expected in cases:
                with self.subTest(scene=scene, transcript=transcript):
                    recording = {"scene": scene, "locale": locale, "transcript": transcript}
                    self.assertEqual(record_site.recording_words(recording), expected)
                    changed = dict(recording, transcript=transcript + " nv-test-host-q7")
                    self.assertEqual(record_site.recording_words(changed), [changed["transcript"]])

    def test_compose_checks_the_saved_transcript_before_replacing_the_recordings(self):
        def frames(_src, _timeline, work):
            work.mkdir()
            return 2, 2, 30

        def loop(_work, _span, dest):
            dest.write_bytes(webp(1, [1000]))
            return dest

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root, out = Path(tmp) / "recordings", Path(tmp) / "out"
            src = root / "link-routed-en-US"
            src.mkdir(parents=True)
            (src / "0000.png").write_bytes(png(2, 2))
            for name, replacement in {
                "SCENES": ("link-routed",),
                "LOCALES": ("en-US",),
                "compose_frames": frames,
                "encode": lambda *_: [],
                "loop_webp": loop,
                "poster_webp": lambda frame, _dest: frame,
                "git": lambda *_: "abc1234",
            }.items():
                stack.enter_context(unittest.mock.patch.object(record_site, name, replacement))
            stack.enter_context(unittest.mock.patch.object(record_site.shutil, "which", return_value="ffmpeg"))
            stack.enter_context(unittest.mock.patch.dict(os.environ, {"USER": "screen", "HOME": "/nv-test-home-q7"}))
            stack.enter_context(unittest.mock.patch.object(os, "uname", return_value=unittest.mock.Mock(nodename="desk-7")))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            errors = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            timeline = {**self.TIMELINE, "captions": [], "cuts": [], "size": [2, 2], "window_css": [2, 2],
                        "scale": 1, "notes": [], "buildid": "1", "firefox": "1"}  # fmt: skip
            transcript = ("On screen: in the “Personal” profile, the address “http://localhost:4040/intranet” is typed;"
                          " it opens in the “Work” window, whose band says “Opened by rule”.")  # fmt: skip

            def compose(text, **fields):
                (src / "timeline.json").write_text(json.dumps(dict(timeline, transcript=text, **fields)), encoding="utf-8")
                return record_site.compose(root, out)

            self.assertEqual(compose(transcript), 0, errors.getvalue())
            saved = (out / "manifest.json").read_bytes()
            self.assertEqual(json.loads(saved)["recordings"]["link-routed-en-US"]["transcript"], transcript)
            for text, fields in (
                (transcript.replace("Opened by rule", "screen"), {}),
                (transcript.replace("Opened by rule", "desk-7"), {}),
                (transcript + " desk-7", {}),
                (transcript, {"notes": ["/nv-test-home-q7/file"]}),
                (transcript.replace("Opened by rule", "Computer desk-7."), {}),
            ):
                with self.subTest(text=text, fields=fields):
                    self.assertEqual(compose(text, **fields), 1)
                    self.assertIn("personal value", errors.getvalue())
                    self.assertEqual((out / "manifest.json").read_bytes(), saved)

    def test_a_capture_run_starts_from_an_empty_directory(self):
        """A run that fails before any scene leaves no timeline of an earlier run for compose to publish."""

        class NoEngine:
            @staticmethod
            def nulavio_engine():
                return None

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "recordings"
            (out / "link-routed-en-US").mkdir(parents=True)
            (out / "link-routed-en-US" / "timeline.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                record_site.Scenes(NoEngine, out)
            self.assertEqual(list(out.iterdir()), [])


class ComposeOutputTest(unittest.TestCase):
    """What compose writes, and how it replaces the set (#891). No encoder runs: each step that would call one is a
    stand-in that writes what the test needs."""

    COUNT = 300  # frames composed: 10 s

    def compose(self, tmp: str, frames_in_file: int = COUNT, copytree=None) -> tuple[int, Path, str]:
        root, out = Path(tmp) / "recordings", Path(tmp) / "set" / "2026-11"
        src = root / "link-routed-en-US"
        src.mkdir(parents=True, exist_ok=True)
        (src / "0000.png").write_bytes(png(2, 2))
        (src / "0001.png").write_bytes(png(2, 2))
        timeline = {
            **ComposeChecksTest.TIMELINE,
            "frames": [{"t": 0.0, "file": "0000.png"}, {"t": 6.451, "file": "0001.png"}],
            "poster": "0001.png",
            "captions": [{"t": 0.0, "text": "First."}, {"t": 6.451, "text": "The window it opens in."}],
            "cuts": [{"t": 6.451, "to": "Work", "real_seconds_cut": 2.0}],
            "highlight": 2.0, "end": 9.4, "size": [2, 2], "window_css": [2, 2], "scale": 1, "notes": [],
            "buildid": "1", "firefox": "1", "transcript": "On screen: nothing.",
        }  # fmt: skip
        (src / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")

        def frames(_src, _timeline, work):
            work.mkdir()
            return 2, 2, self.COUNT

        def encode(_work, base):
            videos = [base.with_suffix(".webm"), base.with_suffix(".mp4")]
            for video in videos:
                video.write_bytes(b"video")
            return videos

        def loop(_work, _span, dest):
            dest.write_bytes(webp(1, [1000]))
            return dest

        with contextlib.ExitStack() as stack:
            for name, replacement in {
                "SCENES": ("link-routed",),
                "LOCALES": ("en-US",),
                "compose_frames": frames,
                "encode": encode,
                "video_frames": lambda _video: frames_in_file,
                "loop_webp": loop,
                "poster_webp": lambda frame, _dest: frame,
                "git": lambda *_: "abc1234",
            }.items():
                stack.enter_context(unittest.mock.patch.object(record_site, name, replacement))
            stack.enter_context(unittest.mock.patch.object(record_site.shutil, "which", return_value="/usr/bin/x"))
            if copytree is not None:
                stack.enter_context(unittest.mock.patch.object(record_site.shutil, "copytree", copytree))
            stack.enter_context(unittest.mock.patch.dict(os.environ, {"USER": "nv-test-user-q7", "HOME": "/nv-test-home-q7"}))
            stack.enter_context(unittest.mock.patch.object(os, "uname", return_value=unittest.mock.Mock(nodename="nv-q7")))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            errors = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            status = record_site.compose(root, out)
        return status, out, errors.getvalue()

    def test_ffmpeg_never_reads_the_terminal(self):
        """#891: a `q` typed during an encode ended it early, with status 0."""
        with unittest.mock.patch.object(record_site.subprocess, "run") as run:
            record_site.ffmpeg("-i", "x")
        self.assertIn("-nostdin", run.call_args.args[0])
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        with unittest.mock.patch.object(record_site.subprocess, "run", return_value=unittest.mock.Mock(stdout="310\n")) as run:
            self.assertEqual(record_site.video_frames(Path("a.webm")), 310)
        self.assertEqual(run.call_args.args[0][0], "ffprobe")
        self.assertIn("-count_frames", run.call_args.args[0])
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_a_video_shorter_than_its_frames_is_not_published(self):
        """#891: compose took the length from the frames it composed; it reads each video's frames back from the file."""
        with tempfile.TemporaryDirectory() as tmp:
            status, out, errors = self.compose(tmp)
            self.assertEqual(status, 0, errors)
            before = {p.name: p.read_bytes() for p in out.iterdir()}
            status, out, errors = self.compose(tmp, frames_in_file=self.COUNT - 40)
            self.assertEqual(status, 1)
            self.assertIn(f"link-routed-en-US.webm has {self.COUNT - 40} frames, not the {self.COUNT} composed", errors)
            self.assertIn("link-routed-en-US.mp4 has", errors)
            self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()}, before)

    def test_captions_start_when_the_video_shows_their_capture(self):
        """#891: the cue that names the window the scene cuts to starts at the first video frame that shows the window,
        in the WebVTT file and in the manifest."""
        with tempfile.TemporaryDirectory() as tmp:
            status, out, errors = self.compose(tmp)
            self.assertEqual(status, 0, errors)
            self.assertIn("00:00:06.467 --> 00:00:10.000", (out / "link-routed-en-US.vtt").read_text(encoding="utf-8"))
            recording = json.loads((out / "manifest.json").read_text(encoding="utf-8"))["recordings"]["link-routed-en-US"]
            self.assertEqual([c["t"] for c in recording["captions"]], [0.0, 6.467])
            self.assertEqual(recording["cuts"][0]["t"], 6.451)  # the capture's own times stay where they are

    def test_a_copy_that_fails_leaves_the_set_as_it_was_and_nothing_beside_it(self):
        """#891: the old set was removed before the new one was copied; a full disk left part of a set."""

        def full(src, dst, **_kwargs):
            Path(dst).mkdir()
            (Path(dst) / "manifest.json").write_text("{", encoding="utf-8")
            raise OSError(28, "No space left on device")

        with tempfile.TemporaryDirectory() as tmp:
            status, out, errors = self.compose(tmp)
            self.assertEqual(status, 0, errors)
            before = {p.name: p.read_bytes() for p in out.iterdir()}
            with self.assertRaisesRegex(OSError, "No space left"):
                self.compose(tmp, copytree=full)
            self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()}, before)
            self.assertEqual([p.name for p in out.parent.iterdir()], ["2026-11"])  # nothing left beside it
            status, out, errors = self.compose(tmp)  # and a set that replaces another leaves nothing beside it either
            self.assertEqual((status, [p.name for p in out.parent.iterdir()]), (0, ["2026-11"]), errors)

    def test_a_rename_that_fails_puts_the_set_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage, out = Path(tmp) / "stage", Path(tmp) / "set" / "2026-11"
            stage.mkdir()
            (stage / "new.txt").write_text("new", encoding="utf-8")
            out.mkdir(parents=True)
            (out / "old.txt").write_text("old", encoding="utf-8")
            real = os.rename

            def rename(src, dst):
                if Path(dst) == out and Path(src).name == "new":
                    raise OSError("the rename failed")
                real(src, dst)

            with unittest.mock.patch.object(record_site.os, "rename", rename), self.assertRaises(OSError):
                record_site.replace_dir(stage, out)
            self.assertEqual([p.name for p in out.iterdir()], ["old.txt"])
            self.assertEqual([p.name for p in out.parent.iterdir()], ["2026-11"])
            record_site.replace_dir(stage, out)
            self.assertEqual([p.name for p in out.iterdir()], ["new.txt"])
            self.assertEqual([p.name for p in out.parent.iterdir()], ["2026-11"])


class TeardownTest(unittest.TestCase):
    """A scene's teardown: every step runs whatever the others did, and only a case that passed leaves a timeline."""

    def record(
        self, tmp: str, cleanup_fails: bool, leaves_folder: bool = False, close_fails: bool = False, scene_fails: bool = False
    ):
        """The session's clean-up, as tests/lib/harness's: it raises and keeps the folder when a volume is still mounted
        (`cleanup_fails`), and otherwise removes the folder, ignoring errors (`leaves_folder`: one it could not remove).
        `close_fails`: the fixture server, the last step of the teardown, raises too; `scene_fails`: the scene raises."""
        done = []

        home = Path(tmp) / "session"

        class Session:
            tmp = home

            def cleanup(self):
                done.append("session")
                if cleanup_fails:
                    raise RuntimeError("the session could not be cleaned up")
                if not leaves_folder:
                    shutil.rmtree(home)

        class Fixtures:
            def __init__(self, _locale):
                pass

            def close(self):
                done.append("fixtures")
                if close_fails:
                    raise OSError("the fixture server would not stop")

        def scene(rec, _session, _fixtures, _locale, others):
            others.append(unittest.mock.Mock(quit=unittest.mock.Mock(side_effect=OSError("gone"))))
            rec.size, rec.scale = (2, 2), 1.5
            rec.frames.append({"t": 0.0, "file": "0000.png"})
            if scene_fails:
                raise RuntimeError("the scene failed")
            return "On screen: nothing."

        (home / "home" / "Banking.vault").mkdir(parents=True)
        scenes = record_site.Scenes.__new__(record_site.Scenes)
        scenes.out, scenes.meta = Path(tmp) / "recordings", {}
        scenes.session = lambda _locale: Session()
        scenes.link_routed = scene
        run = unittest.mock.Mock()
        with (
            unittest.mock.patch.object(record_site, "Fixtures", Fixtures),
            unittest.mock.patch.object(record_site.subprocess, "run", run),
        ):
            try:
                scenes.record("link-routed", "en-US")
                error = None
            except (RuntimeError, OSError) as raised:
                error = raised
        # #891: no lazy detach before the clean-up stops the engines: it would take a volume still in use out of the
        # mount table that the clean-up reads to decide whether the folder can go.
        run.assert_not_called()
        return error, done, sorted(p.name for p in (scenes.out / "link-routed-en-US").iterdir())

    def test_a_scene_that_passed_and_was_torn_down_leaves_its_timeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            error, done, files = self.record(tmp, cleanup_fails=False)
            self.assertIsNone(error)
            self.assertEqual(done, ["session", "fixtures"])
            self.assertEqual(files, ["timeline.json"])
            timeline = json.loads((Path(tmp) / "recordings" / "link-routed-en-US" / "timeline.json").read_text(encoding="utf-8"))
            self.assertIn(record_site.FIXTURE_NOTE, timeline["notes"])

    def test_a_teardown_that_fails_leaves_no_timeline_and_still_closes_the_session_and_the_fixture_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            error, done, files = self.record(tmp, cleanup_fails=True)
            self.assertIsInstance(error, RuntimeError)
            self.assertEqual(done, ["session", "fixtures"])
            self.assertEqual(files, ["timeline.json.part"])  # compose reads timeline.json only

    def test_a_clean_up_that_fails_is_what_the_scene_raises(self):
        """#891: the clean-up's error names what was left; the folder it kept on purpose does not replace it."""
        with tempfile.TemporaryDirectory() as tmp:
            error, _done, _files = self.record(tmp, cleanup_fails=True)
            self.assertEqual(str(error), "the session could not be cleaned up")

    def test_a_clean_up_error_is_what_the_scene_raises_when_closing_the_fixture_server_fails_too(self):
        """#1540: the fixture server is closed after the clean-up, and its error does not replace the clean-up's, which
        names what was left (the clean-up's own and the one of a folder left after it). It is kept as a note."""
        for cleanup_fails, leaves_folder, said in (
            (True, False, "the session could not be cleaned up"),
            (False, True, "is still there after its clean-up"),
        ):
            with self.subTest(said=said), tempfile.TemporaryDirectory() as tmp:
                error, done, files = self.record(tmp, cleanup_fails, leaves_folder, close_fails=True)
                self.assertIsInstance(error, RuntimeError)
                self.assertIn(said, str(error))
                self.assertIn("the fixture server would not stop", "\n".join(getattr(error, "__notes__", [])))
                self.assertEqual(done, ["session", "fixtures"])
                self.assertEqual(files, ["timeline.json.part"])

    def test_a_scene_error_is_kept_when_closing_the_fixture_server_fails_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            error, done, _files = self.record(tmp, cleanup_fails=False, close_fails=True, scene_fails=True)
            self.assertEqual(str(error), "the scene failed")
            self.assertIn("the fixture server would not stop", "\n".join(getattr(error, "__notes__", [])))
            self.assertEqual(done, ["session", "fixtures"])

    def test_a_fixture_server_that_fails_to_close_fails_a_scene_that_was_torn_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            error, done, files = self.record(tmp, cleanup_fails=False, close_fails=True)
            self.assertIsInstance(error, OSError)
            self.assertEqual(str(error), "the fixture server would not stop")
            self.assertEqual(done, ["session", "fixtures"])
            self.assertEqual(files, ["timeline.json.part"])

    def test_a_session_folder_left_after_the_clean_up_fails_the_scene(self):
        """#891: the clean-up removes the folder ignoring errors; a folder still there is checked."""
        with tempfile.TemporaryDirectory() as tmp:
            error, done, files = self.record(tmp, cleanup_fails=False, leaves_folder=True)
            self.assertIsInstance(error, RuntimeError)
            self.assertIn("is still there after its clean-up", str(error))
            self.assertEqual(done, ["session", "fixtures"])
            self.assertEqual(files, ["timeline.json.part"])


class SamplesTest(unittest.TestCase):
    """The committed samples are what the media policy (docs/design/site-redesign.md) says: read from the files."""

    DIR = ROOT / "docs" / "design" / "recordings" / "2026-11"

    def setUp(self):
        self.manifest = json.loads((self.DIR / "manifest.json").read_text(encoding="utf-8"))

    def test_every_scene_is_there_in_both_languages_with_the_files_the_manifest_lists(self):
        keys = {f"{scene}-{locale}" for scene in record_site.SCENES for locale in record_site.LOCALES}
        self.assertEqual(set(self.manifest["recordings"]), keys)
        listed = {"manifest.json"}
        for key, recording in self.manifest["recordings"].items():
            self.assertEqual({f["file"] for f in recording["files"]},
                             {f"{key}{end}" for end in (".webm", ".mp4", "-loop.webp", "-poster.webp", ".vtt")})  # fmt: skip
            for described in recording["files"]:
                data = (self.DIR / described["file"]).read_bytes()
                self.assertEqual(hashlib.sha256(data).hexdigest(), described["sha256"], described["file"])
                self.assertLessEqual(len(data), self.manifest["budget_bytes_per_file"], described["file"])
                listed.add(described["file"])
        self.assertEqual({p.name for p in self.DIR.iterdir()}, listed)  # nothing left over from another run

    def test_loops_play_once_and_stop_within_five_seconds(self):
        for key, recording in self.manifest["recordings"].items():
            loops, total = record_site.webp_animation((self.DIR / f"{key}-loop.webp").read_bytes())
            self.assertEqual(loops, 1, key)
            self.assertLessEqual(total, 5000, key)
            self.assertEqual(total, recording["loop_ms"], key)
            start, stop = recording["loop_s"]
            cut = recording["cuts"][-1]["t"]  # the loop shows the window that opens, for a second at least
            self.assertTrue(start <= cut <= stop - record_site.LOOP_SHOWS, key)

    def test_captions_last_to_the_end_of_the_video_and_can_be_read(self):
        for key, recording in self.manifest["recordings"].items():
            end = recording["duration_s"]
            self.assertEqual(recording["fps"], record_site.FPS, key)
            # A whole number of frames, written as compose writes it: to the millisecond.
            self.assertEqual(round(round(end * record_site.FPS) / record_site.FPS, 3), end, key)
            self.assertEqual(record_site.fast_cues(recording["captions"], end), [], key)
            track = (self.DIR / f"{key}.vtt").read_text(encoding="utf-8")
            self.assertEqual(track, record_site.webvtt(recording["captions"], end), key)
            self.assertIn(f"--> {record_site.vtt_time(end)}", track.splitlines()[-2], key)

    def test_the_cut_says_what_its_real_seconds_include(self):
        """#928: the seconds cut are not all start-up or routing; the script's own preparation and pause are in them."""
        self.assertEqual(self.manifest["edits"], record_site.EDITS)
        cut = next(edit for edit in record_site.EDITS if "nothing is recorded" in edit)
        self.assertIn("content blocker", cut)
        self.assertIn(f"fixed {record_site.ROUTED_SETTLE} s pause", cut)

    def test_the_cut_says_where_its_seconds_start_and_what_the_blocker_check_shows(self):
        """#943: the last frame stays on screen through the end of watch. Only then does the cut timer start.
        #928: some start-up or routing happens earlier, and the blocker check only sees whether a tab is marked late."""
        self.assertEqual(self.manifest["edits"], record_site.EDITS)
        cut = next(edit for edit in record_site.EDITS if "nothing is recorded" in edit)
        self.assertIn("the video holds the outgoing window's last frame until its final Recorder.watch call returns", cut)
        self.assertIn("The real seconds cut run from that return to Recorder.cut, when the next window is ready to film", cut)
        self.assertNotIn("count from that last frame", cut)
        self.assertIn("The cut excludes any start-up or routing while the outgoing window was still being filmed", cut)
        self.assertIn("does not show that the blocker is installed", cut)
        self.assertNotIn("content blocker was ready", cut)

    def test_each_recording_says_what_captured_it_and_what_composed_it(self):
        self.assertNotIn("commit", self.manifest)  # no revision is claimed for the footage as a whole
        for key, recording in self.manifest["recordings"].items():
            self.assertRegex(recording["capture"]["script_blob"], r"^[0-9a-f]{40}$", key)
            self.assertRegex(recording["capture"]["utc"], r"^\d{4}-\d\d-\d\dT", key)
            self.assertRegex(recording["capture"]["buildid"], r"^\d{14}$", key)
            self.assertRegex(recording["composed"]["commit"], r"^[0-9a-f]{7,}$", key)

    def test_each_recording_notes_what_the_script_arranged_for_neutrality(self):
        """A window's own first page and Settings' provider list never show: the recording says what was done instead."""
        for key, recording in self.manifest["recordings"].items():
            self.assertIn(record_site.FIXTURE_NOTE, recording["notes"], key)
            in_settings = recording["scene"] in ("profile-opens", "protected-unlocks")
            self.assertEqual(record_site.SETTINGS_NOTE in recording["notes"], in_settings, key)
            # Only where the scroll hid Settings' first group, so not in every Settings recording; once, after the scroll.
            notes = recording["notes"]
            if record_site.SETTINGS_BACK_NOTE in notes:
                self.assertTrue(in_settings, key)
                self.assertEqual(notes.count(record_site.SETTINGS_BACK_NOTE), 1, key)
                self.assertEqual(notes.index(record_site.SETTINGS_BACK_NOTE), notes.index(record_site.SETTINGS_NOTE) + 1, key)
            # Every scene sets the first profile's look right after its first start, before anything else (#1362).
            self.assertEqual(notes.count(record_site.PERSONAL_NOTE), 1, key)
            self.assertEqual(notes[0], record_site.PERSONAL_NOTE, key)


class OutsideTheSuiteTest(unittest.TestCase):
    def test_the_capture_step_is_run_by_name_only(self):
        """tests/run.py integration discovers test*.py: the recordings never run in CI, the release or a plain suite run."""
        shim = ROOT / "tests" / "integration" / "record_site_scenes.py"
        self.assertTrue(shim.is_file())
        self.assertFalse(fnmatch.fnmatch(shim.name, "test*.py"))
        self.assertIn("record_site_scenes.py", (ROOT / "scripts" / "site" / "record_site.sh").read_text(encoding="utf-8"))

    def test_fixture_pages_carry_only_their_own_text(self):
        for locale in record_site.LOCALES:
            for path in record_site.TEXT[locale]["pages"]:
                page = record_site.fixture_page(locale, path).decode()
                self.assertNotIn("http", page.replace('lang="', ""))  # no link, image or font from anywhere
                self.assertNotIn("<script", page)
                self.assertNotIn("@", page)  # no address of anyone
                self.assertNotIn("url(", page)
            self.assertIsNone(record_site.fixture_page(locale, "/nowhere"))

    def test_fixture_pages_have_something_on_them_and_the_same_shape_in_both_languages(self):
        shapes = {}
        for locale in record_site.LOCALES:
            pages = record_site.TEXT[locale]["pages"]
            self.assertEqual(len(pages), 5)
            for path, (site, title, lead, blocks) in pages.items():
                self.assertTrue(site and title and lead, path)
                page = record_site.fixture_page(locale, path).decode()
                self.assertIn("<table>", page)
                self.assertIn("<ul>", page)
                self.assertGreaterEqual(sum(len(rows) for _heading, rows in blocks), 7, path)
                for _heading, rows in blocks:  # a table's rows all have its header's cells
                    self.assertEqual(len({len(row) if isinstance(row, tuple) else 0 for row in rows}), 1, path)
            shapes[locale] = [[(type(rows[0]), len(rows)) for _heading, rows in page[3]] for page in pages.values()]
        self.assertEqual(shapes["pt-BR"], shapes["en-US"])

    WRAPPER = "scripts/site/record_site.sh"  # as the documentation writes it: by its path from the checkout

    # A stand-in for podman that records its arguments and captures nothing. The log's path comes from the
    # environment, so no character of TMPDIR reaches shell source (#892).
    PODMAN = '#!/bin/sh\nprintf "%s\\n" "$@" >> "$RECORD_SITE_TEST_PODMAN_LOG"\n'

    def podman(self, tmp: str) -> tuple[str, Path]:
        """The PATH that puts the stand-in first, and its log. The wrapper runs only when that PATH finds the stand-in:
        a TMPDIR with a colon splits the entry, and the host's podman would then build the release test image (#892)."""
        bin_dir = Path(tmp) / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "podman").write_text(self.PODMAN, encoding="utf-8")
        (bin_dir / "podman").chmod(0o755)
        path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
        if shutil.which("podman", path=path) != str(bin_dir / "podman"):
            self.skipTest(f"PATH cannot put the podman stand-in in {bin_dir} first (TMPDIR has a {os.pathsep!r}?)")
        return path, Path(tmp) / "podman.args"

    def wrapper(self, tmp: str, *args: str, cwd: Path = ROOT, path: str | None = None):
        """Run for real. `cache` has a space in its name, and CDPATH is set, as a maintainer's shell may have them.
        Always with the podman stand-in first in PATH. NULAVIO_ASAN_LOG_DIR is left out: the integration runner would
        make that directory on the host (#892)."""
        cache = Path(tmp) / "not there" / "yet"
        path = path or self.podman(tmp)[0]
        env = {**os.environ, "XDG_CACHE_HOME": str(cache), "CDPATH": ".", "PATH": path}
        env["RECORD_SITE_TEST_PODMAN_LOG"] = str(Path(tmp) / "podman.args")
        env.pop("NULAVIO_ASAN_LOG_DIR", None)
        wrapper = self.WRAPPER if cwd == ROOT else str(ROOT / self.WRAPPER)
        done = subprocess.run(["bash", wrapper, *args], cwd=cwd, env=env, capture_output=True, text=True, check=False)
        return done, list(cache.glob("nulavio-record.*"))

    def test_the_wrapper_keeps_the_captures_when_the_capture_fails_and_makes_its_cache_directory(self):
        """With an install directory that has no build: the integration runner refuses it before any container or engine
        starts."""
        with tempfile.TemporaryDirectory() as tmp:
            path, log = self.podman(tmp)
            done, kept = self.wrapper(tmp, str(Path(tmp) / "no-build"), path=path)
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertIn("has no nulavio executable", done.stderr)
            self.assertFalse(log.exists(), done.stderr)  # refused before podman
            self.assertEqual(len(kept), 1, done.stderr)
            self.assertIn(f"the capture failed (status 2); its files are kept in {kept[0]}/recordings", done.stderr)
            self.assertNotIn("compose them again", done.stderr)  # a capture that failed is not composed

    def test_the_wrapper_refuses_a_path_that_podman_cannot_mount_before_making_anything(self):
        """#891: the integration runner mounts with `podman run -v src:dst`, which splits at ':'."""
        with tempfile.TemporaryDirectory() as tmp:
            path, log = self.podman(tmp)
            for name in ("in:stall", "install"):
                install = Path(tmp) / name
                install.mkdir()
                (install / "nulavio").write_text("#!/bin/sh\n", encoding="utf-8")
                (install / "nulavio").chmod(0o755)
            colon = Path(tmp) / "a:b"  # the wrapper's cache directory is made under it
            colon.mkdir()
            for home, install, named in ((tmp, "in:stall", "in:stall"), (str(colon), "install", "a:b/not there/yet")):
                with self.subTest(named=named):
                    done, kept = self.wrapper(home, str(Path(tmp) / install), path=path)
                    self.assertEqual(done.returncode, 2, done.stderr)
                    self.assertIn("which podman's -v cannot mount", done.stderr)
                    self.assertIn(named.split("/")[0], done.stderr)
                    self.assertEqual(kept, [])
                    self.assertFalse(log.exists(), done.stderr)  # refused before podman
                    self.assertNotIn("its files are kept", done.stderr)
            self.assertEqual(list(colon.iterdir()), [])  # not even the cache directory was made

    def test_the_wrapper_takes_the_install_directory_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            for args in ((), (tmp, "docs/design/recordings/elsewhere")):
                done, kept = self.wrapper(tmp, *args)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn("usage: record_site.sh <install-dir>", done.stderr)
                self.assertEqual(kept, [])

    def test_the_documented_command_starts_the_capture_on_the_install_directory_and_says_how_to_compose_again(self):
        """`scripts/site/record_site.sh <install-dir>`, with the directory that holds the executable, from another
        directory and by a relative path, reaches the container with that directory as the build. podman is a stand-in
        that records its arguments and captures nothing, so compose then refuses and the wrapper prints the command that
        composes again, which must run as pasted."""
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "-install dir"
            install.mkdir()
            (install / "nulavio").write_text("#!/bin/sh\n", encoding="utf-8")
            (install / "nulavio").chmod(0o755)
            path, log = self.podman(tmp)
            done, kept = self.wrapper(tmp, "./-install dir", cwd=Path(tmp), path=path)
            self.assertEqual(done.returncode, 2, done.stderr)
            args = log.read_text(encoding="utf-8").splitlines()
            # The runner mounts the directories it resolved: TMPDIR may be reached through a link.
            self.assertIn(f"{install.resolve()}:/opt/nulavio-built:ro", args)
            self.assertIn(f"{ROOT}:/src:ro", args)
            self.assertEqual(args[-1], "record_site_scenes.py")
            self.assertIn(f"{kept[0].resolve()}:/artifacts", args)
            self.assertIn("the compose failed (status 2)", done.stderr)
            # Printed shell-quoted (%q): a checkout path with a space is escaped, so the words are read as a shell would.
            again = done.stderr.split("compose them again with: ")[1].splitlines()[0]
            self.assertIn(str(ROOT / "scripts" / "site" / "record_site.py"), shlex.split(again))
            retried = subprocess.run(["bash", "-c", again], cwd=tmp, capture_output=True, text=True, check=False)
            self.assertEqual(retried.returncode, 2, retried.stderr)
            self.assertIn(f"no timeline.json under {kept[0]}/recordings for", retried.stderr)


if __name__ == "__main__":
    unittest.main()
