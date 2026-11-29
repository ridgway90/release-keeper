"""Talk to release hosts: GitHub, and Forgejo/Gitea/Codeberg (GitHub-like API).

Everything is normalised to GitHub's release JSON shape so the rest of the app
does not care where a release came from.
"""
import os
import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

GITHUB_WEB = "https://github.com"
GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()  # only ever sent to GitHub
MAX_PAGES = 10  # safety cap: 500 (GitHub) / 500 (Forgejo) releases
UA = {"User-Agent": "release-keeper"}
_NAME = r"[\w.-]+"
_PAGE_LINK = re.compile(rf"(https?://[^\s\"'<>/]+)/({_NAME})/({_NAME})/releases/(?:download|tag)/")


class ForgeError(Exception):
    pass


@dataclass
class Target:
    base_url: str  # e.g. https://github.com or https://git.example.com
    owner: str
    name: str
    kind: str  # "github" | "gitea"


def _strip_git(name: str) -> str:
    return name[:-4] if name.endswith(".git") else name


def _get(url: str, **kw):
    return httpx.get(url, headers={**UA, **kw.pop("headers", {})}, timeout=kw.pop("timeout", 20),
                     follow_redirects=True, **kw)


def _probe_gitea(base: str, owner: str, name: str) -> Target | None:
    """Is base/owner/name a repo on a Forgejo/Gitea server?"""
    try:
        r = _get(f"{base}/api/v1/repos/{owner}/{name}")
        data = r.json() if r.status_code == 200 else None
        if isinstance(data, dict) and data.get("full_name"):
            # Prefer the server's own canonical address (a CDN/mirror host may also answer).
            home = urlparse(data.get("html_url") or "")
            canon = f"{home.scheme}://{home.netloc}" if home.scheme and home.netloc else base
            return Target(canon, owner, name, "gitea")
    except (httpx.HTTPError, ValueError):
        pass
    return None


def _from_page(url: str) -> Target:
    """Find the release host behind a normal download page by reading its links."""
    try:
        r = _get(url)
    except httpx.HTTPError as e:
        raise ForgeError(f"Couldn't reach {url}: {e}") from e
    if r.status_code >= 400:
        raise ForgeError(f"Couldn't open {url} (HTTP {r.status_code}). Check the address.")
    html = r.text[:2_000_000]
    found = Counter(m.groups() for m in _PAGE_LINK.finditer(html))
    for (base, owner, name), _n in found.most_common():
        name = _strip_git(name)
        if urlparse(base).netloc.lower() in ("github.com", "www.github.com"):
            return Target(GITHUB_WEB, owner, name, "github")
        t = _probe_gitea(base, owner, name)
        if t:
            return t
    raise ForgeError("Couldn't find a GitHub or Forgejo/Gitea repo behind that page. "
                     "Paste the repository URL instead.")


def resolve(text: str) -> Target:
    """Accepts owner/repo, a GitHub URL, a Forgejo/Gitea repo URL, or a download page."""
    text = text.strip()
    if re.fullmatch(rf"{_NAME}/{_NAME}", text):
        owner, name = text.split("/")
        return Target(GITHUB_WEB, owner, _strip_git(name), "github")
    if not re.match(r"https?://", text, re.I):
        text = "https://" + text
    u = urlparse(text)
    if not u.netloc:
        raise ForgeError("That doesn't look like a URL or owner/repo.")
    base = f"{u.scheme}://{u.netloc}"
    parts = [p for p in u.path.split("/") if p]
    if u.netloc.lower() in ("github.com", "www.github.com"):
        if len(parts) < 2:
            raise ForgeError("Use https://github.com/owner/repo")
        return Target(GITHUB_WEB, parts[0], _strip_git(parts[1]), "github")
    if len(parts) >= 2:
        t = _probe_gitea(base, parts[0], _strip_git(parts[1]))
        if t:
            return t
    return _from_page(text)


# ---------------------------------------------------------------- fetching

def _norm_gitea(r: dict) -> dict:
    return {
        "id": r["id"], "tag_name": r["tag_name"], "name": r.get("name"),
        "prerelease": bool(r.get("prerelease")), "draft": bool(r.get("draft")),
        "published_at": r.get("published_at") or r.get("created_at"),
        "created_at": r.get("created_at"), "body": r.get("body"), "html_url": r.get("html_url"),
        "assets": [{"name": a["name"], "size": a.get("size") or 0,
                    # Forgejo leaves updated_at null; created_at still changes on re-upload.
                    "updated_at": a.get("updated_at") or a.get("created_at") or "",
                    "browser_download_url": a["browser_download_url"]} for a in r.get("assets") or []],
    }


def _github_headers(etag):
    h = {"Accept": "application/vnd.github+json"}
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    if etag:
        h["If-None-Match"] = etag
    return h


def _fetch_github(owner, name, etag):
    out, new_etag, complete = [], etag, True
    for page in range(1, MAX_PAGES + 1):
        r = _get(f"{GITHUB_API}/repos/{owner}/{name}/releases", params={"per_page": 100, "page": page},
                 headers=_github_headers(etag if page == 1 else None))
        if r.status_code == 304:
            return None, etag, True
        if r.status_code == 404:
            raise ForgeError(f"{owner}/{name} not found (or private; set GITHUB_TOKEN).")
        if r.status_code in (403, 429):
            raise ForgeError("GitHub rate limit hit or access denied. Set GITHUB_TOKEN to raise the limit.")
        r.raise_for_status()
        if page == 1:
            new_etag = r.headers.get("etag")
        batch = r.json()
        out += batch
        if len(batch) < 100:
            break
        if page == MAX_PAGES:
            complete = False
    return [x for x in out if not x.get("draft")], new_etag, complete


def _fetch_gitea(base, owner, name):
    out, complete = [], True
    for page in range(1, MAX_PAGES + 1):
        r = _get(f"{base}/api/v1/repos/{owner}/{name}/releases", params={"limit": 50, "page": page})
        if r.status_code == 404:
            raise ForgeError(f"{owner}/{name} not found on {base} (or private).")
        r.raise_for_status()
        batch = r.json()
        out += batch
        if len(batch) < 50:  # Forgejo caps page size at 50 by default
            break
        if page == MAX_PAGES:
            complete = False
    return [_norm_gitea(x) for x in out if not x.get("draft")], None, complete


def fetch_releases(repo, etag=None):
    """repo: row/dict with base_url, kind, owner, name.
    Returns (releases | None if unchanged, etag, complete)."""
    try:
        if repo["kind"] == "gitea":
            return _fetch_gitea(repo["base_url"], repo["owner"], repo["name"])
        return _fetch_github(repo["owner"], repo["name"], etag)
    except httpx.HTTPError as e:
        raise ForgeError(f"Network problem talking to {repo['base_url']}: {e}") from e
