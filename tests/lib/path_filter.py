"""GitHub's `paths` filter of a workflow trigger, for the tests that check which files start a workflow.

Shared by tests/unit/test_site.py (site.yml) and tests/unit/test_ai_review.py (ai-review.yml), #794.
"""

from __future__ import annotations

import re


def path_filter_matches(patterns: list[str], path: str) -> bool:
    """GitHub's paths filter: * stops at "/", ** crosses it, **/ also matches at the root; the last
    matching pattern decides, "!" excludes (fnmatch would let * cross "/").

    GitHub reads ?, + and [] its own way (? makes the character before it optional), so a pattern
    with one is refused, not guessed at.
    """
    included = False
    for pattern in patterns:
        negative = pattern.startswith("!")
        glob = pattern[1:] if negative else pattern
        if re.search(r"[?+\[\]]", glob):
            raise ValueError(f"{pattern!r}: teach path_filter_matches GitHub's ?, + and [] first")
        regex = "".join(
            "(?:.*/)?" if token == "**/" else ".*" if token == "**" else "[^/]*" if token == "*" else re.escape(token)
            for token in re.findall(r"\*\*/|\*\*|\*|[^*]+", glob)
        )
        if re.fullmatch(regex, path, re.S):
            included = not negative
    return included
