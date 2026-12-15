"""UX7 motion rules, read from the style sheets: what moves waits for "no preference", its time and curve
come from the motion tokens, reduced motion takes the time out without cancelling delayed reveals,
and security cues never move."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHEETS = [
    ROOT / "browser" / "shell" / "shared" / f"{name}.css" for name in ("components", "pages", "accessibility", "window-band")
] + [
    ROOT / "browser" / "branding" / "nulavio" / "content" / "theme" / "horizon.css",
    ROOT / "browser" / "startpage" / "startpage.css",
]
# The last one is a transition of the engine's own, kept in a variable that Horizon gives a new value (the motion map, #319).
MOTION = ("animation", "transition", "animation-duration", "transition-duration", "animation-name", "--tab-dragover-transition")
NO_PREFERENCE = "prefers-reduced-motion: no-preference"
# Animations of 0 s that reveal something after a delay: they show, they do not move.
REVEALS = ("nv-reveal-fallback", "nv-skeleton-in")


def declarations(sheet: Path) -> list[tuple[list[str], str, str]]:
    """(enclosing preludes, property, value) for every declaration, comments removed."""
    text = re.sub(r"/\*.*?\*/", "", sheet.read_text(encoding="utf-8"), flags=re.S)
    stack: list[str] = []
    buf = ""
    out = []

    def flush(chunk: str) -> None:
        if ":" in chunk and stack:
            prop, _, value = chunk.partition(":")
            out.append((list(stack), prop.strip(), value.strip()))

    for ch in text:
        if ch == "{":
            stack.append(buf.strip())
            buf = ""
        elif ch == "}":
            if buf.strip():
                flush(buf.strip())
            buf = ""
            if stack:
                stack.pop()
        elif ch == ";":
            flush(buf.strip())
            buf = ""
        else:
            buf += ch
    return out


def motion() -> list[tuple[str, list[str], str, str]]:
    return [(sheet.name, stack, prop, value) for sheet in SHEETS for stack, prop, value in declarations(sheet) if prop in MOTION]


def still(value: str) -> bool:
    """`none`, a 0 s reveal, or a zero time: nothing on screen moves."""
    value = value.replace("!important", "").strip()
    return value in ("none", "0s", "0ms") or (any(name in value for name in REVEALS) and " 0s " in f" {value} ")


class MotionSheetTest(unittest.TestCase):
    def test_the_scan_sees_the_known_motion(self):
        found = {(sheet, prop) for sheet, _, prop, _ in motion()}
        for expected in (("components.css", "transition"), ("pages.css", "animation"), ("horizon.css", "animation")):
            self.assertIn(expected, found)
        # The motion map (#319): the engine's tab transition that Horizon puts on the tokens is scanned as well.
        self.assertIn(("horizon.css", "--tab-dragover-transition"), found)

    def test_every_movement_waits_for_no_preference(self):
        for sheet, stack, prop, value in motion():
            if prop == "animation-name" or still(value):
                continue
            with self.subTest(sheet=sheet, rule=stack[-1][:80], prop=prop):
                self.assertTrue(any(NO_PREFERENCE in prelude for prelude in stack), value)

    def test_durations_and_curves_come_from_tokens(self):
        for sheet, stack, prop, value in motion():
            if still(value) or prop == "animation-name":
                continue
            with self.subTest(sheet=sheet, rule=stack[-1][:80]):
                bare = re.sub(r"var\(--nv-motion-(duration|easing)-[\w-]+\)", "", value)
                bare = re.sub(r"(?<![\d.])0m?s\b", "", bare)  # an explicit zero delay moves nothing
                self.assertNotRegex(bare, r"\d+(\.\d+)?m?s\b", f"a time outside the tokens: {value}")
                self.assertNotIn("cubic-bezier", bare, f"a curve outside the tokens: {value}")
                self.assertNotRegex(bare, r"\bease(-in|-out|-in-out)?\b", f"a curve outside the tokens: {value}")

    def test_reduce_guard_zeroes_time_but_keeps_delayed_reveals(self):
        guard = [
            (prop, value)
            for _, stack, prop, value in [(s.name, *d) for s in SHEETS[2:3] for d in declarations(s)]
            if any("prefers-reduced-motion: reduce" in p for p in stack)
        ]
        props = dict(guard)
        self.assertEqual(props.get("animation-duration"), "0s !important")
        self.assertEqual(props.get("animation-iteration-count"), "1 !important")
        self.assertEqual(props.get("transition-duration"), "0s !important")
        self.assertEqual(props.get("transition-delay"), "0s !important")
        self.assertNotIn("animation", props, "animation: none would cancel the delayed reveals")
        self.assertNotIn("animation-delay", props)

    def test_security_cues_and_warnings_never_move(self):
        never = ("nv-band", "nulavio-fullscreen", "callout--warning", "callout--critical", "dialog--critical", "dialog--danger",
                 "badge--security", "badge--warning", "chip--temporary", 'data-level="warn"', 'data-level="error"')  # fmt: skip
        selectors = []
        for sheet, stack, _prop, value in motion():
            if still(value) or not any(NO_PREFERENCE in prelude for prelude in stack):
                continue
            selector = stack[-1]
            selectors.append(selector)
            bare = re.sub(r":not\((?:[^()]|\([^()]*\))*\)", "", selector)
            with self.subTest(sheet=sheet, rule=selector[:80]):
                for name in never:
                    self.assertNotIn(name, bare)
        calm = [s for s in selectors if ".dialog" in s or ".status--toast" in s]
        self.assertTrue(calm, "the calm-surface motion is gone")
        for selector in calm:
            if ".dialog" in selector:
                self.assertIn(":not(.dialog--critical, .dialog--danger)", selector)
            else:
                self.assertIn('[data-level="warn"], [data-level="error"]', selector)

    def test_security_and_reduced_durations_are_zero(self):
        tokens = json.loads((ROOT / "docs" / "brand" / "tokens.json").read_text(encoding="utf-8"))
        self.assertEqual(tokens["motion"]["reduced"]["duration"]["$value"], "0ms")
        self.assertEqual(tokens["security"]["duration"]["$value"], "0ms")
        self.assertEqual(tokens["motion"]["duration"]["spin"]["$value"], "900ms")


class SidebarMotionTest(unittest.TestCase):
    """The launcher's width moves on the motion tokens. Since Firefox 160 the engine animates it with a view
    transition whose timing is CSS (sidebar.css); Horizon re-values those variables, which Firefox 161 renamed to
    design-system tokens (--sidebar-motion-*, --sidebar-panel-*). Expand-on-hover reads a pref."""

    HORIZON = ROOT / "browser" / "branding" / "nulavio" / "content" / "theme" / "horizon.css"
    VERTICAL_TAB = '#tabbrowser-tabs[orient="vertical"] .tabbrowser-tab'

    def test_horizon_puts_the_engine_transition_on_the_tokens(self):
        engine = ("--sidebar-motion-", "--sidebar-panel-", "--motion-")
        every = [(preludes, prop, value) for preludes, prop, value in declarations(self.HORIZON) if prop.startswith(engine)]
        found = {prop: (preludes, value) for preludes, prop, value in every if preludes[-1] != self.VERTICAL_TAB}
        self.assertEqual(
            {prop: value for prop, (_, value) in found.items()},
            {
                "--sidebar-motion-duration-enter": "var(--nv-motion-duration-expand)",
                "--sidebar-motion-duration-exit": "var(--nv-motion-duration-collapse)",
                "--sidebar-motion-easing": "var(--nv-motion-easing-standard)",
                # The motion map (#319): a sidebar panel opening, closing and giving way to another.
                "--sidebar-panel-motion-duration-enter": "var(--nv-motion-duration-expand)",
                "--sidebar-panel-motion-duration-exit": "var(--nv-motion-duration-collapse)",
                "--sidebar-panel-content-motion-duration-fade": "var(--nv-motion-duration-fast)",
                "--sidebar-panel-content-motion-easing-fade": "var(--nv-motion-easing-standard)",
            },
        )  # Firefox 161's names; the engine reads none of the 160 ones (--motion-dur-sidebar-*), so none is left.
        for prop, (preludes, _) in found.items():
            with self.subTest(prop=prop):
                # Off with the rest of Horizon (nulavio.horizon.enabled), on the root element.
                self.assertIn('@media -moz-pref("nulavio.horizon.enabled")', preludes)
                self.assertEqual(preludes[-1], ":root")

    def test_a_tab_closing_in_the_vertical_list_does_not_move(self):
        # The motion map (#319): closing stays instant by decision. From Firefox 162 the engine shrinks a closing
        # vertical tab over --sidebar-motion-duration-exit (tabs.css); Horizon sets it to 0s on the tab alone, so the
        # launcher's exit (read on the root) keeps the collapse token. The only motion variable set off the root.
        off_root = [(preludes, prop, value) for preludes, prop, value in declarations(self.HORIZON)
                    if prop.startswith(("--sidebar-motion-", "--sidebar-panel-")) and preludes[-1] != ":root"]  # fmt: skip
        self.assertEqual(len(off_root), 1, off_root)
        preludes, prop, value = off_root[0]
        self.assertEqual((preludes[-1], prop, value), (self.VERTICAL_TAB, "--sidebar-motion-duration-exit", "0s"))
        self.assertIn('@media -moz-pref("nulavio.horizon.enabled")', preludes)

    def test_only_expand_on_hover_is_a_pref(self):
        text = (ROOT / "browser" / "branding" / "nulavio" / "pref" / "firefox-branding.js").read_text(encoding="utf-8")
        prefs = dict(re.findall(r'^pref\("(sidebar\.animation\.[\w.-]+)",\s*(.+?)\);', text, re.M))
        tokens = json.loads((ROOT / "docs" / "brand" / "tokens.json").read_text(encoding="utf-8"))["motion"]
        expand = tokens["duration"]["expand"]["$value"].removesuffix("ms")
        self.assertEqual(prefs, {"sidebar.animation.expand-on-hover.duration-ms": expand})

    def test_no_engine_patch_for_the_sidebar_motion(self):
        # The sidebar's motion is Horizon's: the motion tokens on the engine's own view transition (#19, patch 0008
        # gone). This read "no patch names the sidebar" until a patch arranged the sidebar without moving it
        # differently (0013, the panel opposite the tabs, #527): now no patch changes the sidebar's timing or how it
        # animates, by what the patches add.
        patches = ROOT / "browser" / "patches"
        lines = (patches / "series").read_text(encoding="utf-8").splitlines()
        series = [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]
        self.assertTrue(series)
        for name in series:
            with self.subTest(patch=name):
                self.assertNotRegex(name, r"motion|animation")
                text = (patches / name).read_text(encoding="utf-8")
                # What a patch adds and what it takes away: removing the engine's motion is changing it too.
                changed = "\n".join(
                    line for line in text.splitlines() if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
                )
                motion = (
                    r"sidebar\.animation|--motion-|--sidebar(-panel)?(-content)?-motion-|startViewTransition|_getRects"
                    r"|\.animate\(|easing|KeyframeEffect|_animation[A-Z]"
                )
                self.assertNotRegex(changed, motion)


if __name__ == "__main__":
    unittest.main()
