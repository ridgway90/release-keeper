import os
import re

import httpx

API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()


class GitHubError(Exception):
    pass


def parse_repo(text: str) -> tuple[str, str]:
    text = text.strip()
    m = re.match(r"^(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:[/#?].*)?$", text)
    if not m:
        m = re.match(r"^([\w.-]+)/([\w.-]+?)(?:\.git)?$", text)
    if not m:
        raise GitHubError("Could not understand that. Use https://github.com/owner/repo or owner/repo.")
    return m.group(1), m.group(2)


def _headers(etag: str | None = None) -> dict:
    h = {"Accept": "application/vnd.github+json", "User-Agent": "release-keeper"}
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    if etag:
        h["If-None-Match"] = etag
    return h


def fetch_releases(owner: str, name: str, etag: str | None = None):
    """Return (releases | None if unchanged, new_etag)."""
    r = httpx.get(
        f"{API}/repos/{owner}/{name}/releases",
        params={"per_page": 100},
        headers=_headers(etag),
        timeout=30,
        follow_redirects=True,
    )
    if r.status_code == 304:
        return None, etag
    if r.status_code == 404:
        raise GitHubError(f"{owner}/{name} not found (or private; set GITHUB_TOKEN).")
    if r.status_code in (403, 429):
        reset = r.headers.get("x-ratelimit-reset", "?")
        raise GitHubError(f"GitHub rate limit hit (resets at epoch {reset}). Set GITHUB_TOKEN to raise the limit.")
    r.raise_for_status()
    return [x for x in r.json() if not x.get("draft")], r.headers.get("etag")
