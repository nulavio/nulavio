"""Personal values checked before publishing screenshot and recording manifests."""

import json
import re


def transcript_fields(text: str, template: str) -> list[str] | None:
    """Read the {} fields between the capture script's literal phrases from the saved transcript.
    A different sentence has no known fields: its caller checks all of it."""
    prefix, *separators, suffix = template.split("{}")
    if not text.startswith(prefix):
        return None
    rest = text.removeprefix(prefix)
    if not rest.endswith(suffix):
        return None
    rest = rest.removesuffix(suffix)
    fields = []
    for separator in separators:
        value, found, rest = rest.partition(separator)
        if not found:
            return None
        fields.append(value)
    return [*fields, rest]


def personal_values(text: str, seen: list[str], home: str, user: str, host: str) -> list[str]:
    """Values of this machine that a manifest must not hold. The home directory is looked for in the whole manifest
    (`text`); the user and host names are short words that the manifest's own fixed text can contain (`en` in
    `en-US`, `fedora` in the container's name), so they are looked for as whole words, and only in `seen`: what the
    capture read from the screen. A host with no name of its own (`localhost`) is not a personal value."""
    found = [home] if home and home != "/" and json.dumps(home, ensure_ascii=False)[1:-1] in text else []
    names = [user]
    if host not in ("localhost", "localhost.localdomain"):
        names.append(host)
    for name in names:
        if not name:
            continue
        # A dot between labels belongs to the name. A full stop at the end of a sentence does not.
        word = re.compile(rf"(?<![\w-])(?<![\w-]\.){re.escape(name)}(?![\w-]|\.[\w-])")
        if any(word.search(s) for s in seen):
            found.append(name)
    return found
