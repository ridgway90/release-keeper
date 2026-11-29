"""Infer and match filename patterns for release assets.

When you pick an asset like ``tool-1.4.2-linux-amd64.tar.gz`` from release
``v1.4.2``, we turn it into the glob ``tool-*-linux-amd64.tar.gz`` so the same
file is picked from every future release.
"""
import fnmatch
import re

_VERSION = re.compile(r"v?\d+(?:\.\d+){1,3}")
_DATE = re.compile(r"(?<!\d)20\d{2}[-_]?(?:0[1-9]|1[0-2])[-_]?(?:0[1-9]|[12]\d|3[01])(?!\d)")
_MARK = "\x00"


def infer(asset_name: str, tag: str) -> str:
    out = asset_name
    # Replace the release tag (with and without a leading "v") if it has a digit.
    for t in sorted({tag, tag.lstrip("vV")}, key=len, reverse=True):
        if t and any(c.isdigit() for c in t) and t in out:
            out = out.replace(t, _MARK)
    if _MARK not in out:
        out = _VERSION.sub(_MARK, out, count=1)
    out = _DATE.sub(_MARK, out)
    out = re.sub(r"([\[\]*?])", r"[\1]", out)  # escape literal glob characters
    out = re.sub(_MARK + "+", "*", out)
    return re.sub(r"\*{2,}", "*", out)


def infer_many(picks: list[tuple[str, str]]) -> list[str]:
    """picks: (asset_name, release_tag) pairs -> de-duplicated glob list."""
    seen: dict[str, None] = {}
    for name, tag in picks:
        seen[infer(name, tag)] = None
    return list(seen)


def parse(text: str) -> list[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()]


def matches(patterns: list[str], name: str) -> bool:
    n = name.lower()
    return any(fnmatch.fnmatchcase(n, p.lower()) for p in patterns)
