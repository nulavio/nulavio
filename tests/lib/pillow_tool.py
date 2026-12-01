"""The one gate for the unit test classes that read or write pictures with Pillow (#1104).

The site's capture tools (scripts/site/capture_site.py compose and cut, scripts/site/scene_stills.py) need Pillow on
the host, and so do the tests that check what they make. Where Pillow is not installed such a class is skipped, as a
missing optional tool's tests are. With NULAVIO_REQUIRE_PILLOW=1, which CI's unit job sets after installing the
distribution's python3-pil, it fails instead: a runner without Pillow must not turn these tests into silent skips
(I12). tests/unit/test_site_capture.py checks that no unit test reaches Pillow other than through `requires_pillow`.
"""

from __future__ import annotations

import importlib.util
import os
import unittest

KNOB = "NULAVIO_REQUIRE_PILLOW"


def available() -> bool:
    return importlib.util.find_spec("PIL") is not None


def requires_pillow(cls: type[unittest.TestCase]) -> type[unittest.TestCase]:
    """Class decorator: run the class where Pillow imports, else skip it, or fail it under NULAVIO_REQUIRE_PILLOW=1."""
    if available():
        return cls
    if os.environ.get(KNOB) == "1":

        def refuse(klass) -> None:
            raise RuntimeError(f"{KNOB}=1 but Pillow is not installed: {klass.__qualname__} cannot run")

        cls.setUpClass = classmethod(refuse)  # an error for the class, never a skip
        return cls
    return unittest.skip(f"Pillow is not installed (CI sets {KNOB}=1)")(cls)
