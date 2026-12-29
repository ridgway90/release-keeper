"""Talk to release hosts: GitHub, and Forgejo/Gitea/Codeberg (GitHub-like API).

Everything is normalised to GitHub's release JSON shape so the rest of the app
does not care where a release came from.
"""
import hashlib
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlparse

import httpx

GITHUB_WEB = "https://github.com"
GITHUB_API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()  # only ever sent to GitHub
MAX_PAGES = 10  # safety cap: 500 (GitHub) / 500 (Forgejo) releases
UA = {"User-Agent": "release-keeper"}
# Radicle: where to look when only a bare rad:... id is given, and the web explorer used for links.
DEFAULT_SEED = os.environ.get("RADICLE_SEED", "seed.radicle.garden")
RAD_EXPLORER = "https://radicle.network"
MAX_TAGS = 200
_RAD_ID = re.compile(r"rad:([A-Za-z0-9]{20,})")
_commit_time: dict[str, int] = {}  # commit times never change, so cache them for the process lifetime
_NAME = r"[\w.-]+"
_PAGE_LINK = re.compile(rf"(https?://[^\s\"'<>/]+)/({_NAME})/({_NAME})/releases/(?:download|tag)/")


class ForgeError(Exception):
    pass


@dataclass
class Target:
    base_url: str  # e.g. https://github.com or https://git.example.com
    owner: str
    name: str
    kind: str  # "github" | "gitea" | "radicle"
    title: str = ""  # display name, when the repo has no readable owner/name (Radicle)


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
    rad = _resolve_radicle(text)
    if rad:
        return rad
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


# ---------------------------------------------------------------- Radicle

def _probe_radicle(base: str, nid: str) -> Target | None:
    try:
        r = _get(f"{base}/api/v1/repos/rad:{nid}")
        data = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        data = None
    if not (isinstance(data, dict) and data.get("rid")):
        return None
    proj = ((data.get("payloads") or {}).get("xyz.radicle.project") or {}).get("data") or {}
    return Target(base, "rad", nid, "radicle", proj.get("name") or "")


def _resolve_radicle(text: str) -> Target | None:
    """Accepts a Radicle explorer URL (.../nodes/<seed>/rad:<id>), a seed URL, or a bare rad:<id>."""
    plain = unquote(text)
    m = _RAD_ID.search(plain)
    if not m:
        return None
    nid = m.group(1)
    node = re.search(r"/nodes/([^/?#]+)/", plain)
    if node:
        host = node.group(1)
    elif plain.lower().startswith("rad:"):
        host = DEFAULT_SEED
    else:
        host = urlparse(plain if "://" in plain else "https://" + plain).netloc or DEFAULT_SEED
    t = _probe_radicle(f"https://{host}", nid)
    if not t:
        raise ForgeError(f"Couldn't find that Radicle repository on {host}. Paste the explorer URL "
                         "(…/nodes/<seed>/rad:…) of a seed node that has it.")
    return t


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


# ---------------------------------------------------------------- Radicle fetching
#
# Radicle has no GitHub-style "releases". What we can fetch over plain HTTPS from a seed node:
#   - git tags (via the git smart-HTTP ref list)      -> stable releases, with a source tarball each
#   - the default branch                              -> a rolling "nightly" source snapshot
#   - the experimental artifact COB (build files)     -> listed, but only on the iroh p2p network
# so that is how a Radicle repo is mapped onto the app's stable / pre-release model.

def _int_id(key: str) -> int:
    return int(hashlib.sha1(key.encode()).hexdigest()[:12], 16)


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pkt_lines(data: bytes):
    i = 0
    while i + 4 <= len(data):
        n = int(data[i:i + 4], 16)
        if n == 0:  # flush packet
            i += 4
            continue
        yield data[i + 4:i + n]
        i += n


def _git_refs(base: str, nid: str) -> dict[str, str]:
    r = _get(f"{base}/{nid}.git/info/refs", params={"service": "git-upload-pack"})
    if r.status_code != 200:
        raise ForgeError(f"The seed didn't serve git data for this repository (HTTP {r.status_code}).")
    refs: dict[str, str] = {}
    try:
        for line in _pkt_lines(r.content):
            text = line.split(b"\0", 1)[0].decode(errors="replace").strip()
            if text.startswith("#"):
                continue
            sha, _, name = text.partition(" ")
            if name:
                refs[name] = sha
    except ValueError as e:
        raise ForgeError("Unexpected reply from the seed's git endpoint.") from e
    return refs


def _commit_ts(base: str, rid: str, sha: str) -> int:
    if sha in _commit_time:
        return _commit_time[sha]
    ts = 0
    r = _get(f"{base}/api/v1/repos/{rid}/commits", params={"parent": sha, "perPage": 1})
    if r.status_code == 200:
        items = r.json()
        if items:
            ts = int((items[0].get("committer") or {}).get("time") or 0)
    if ts:
        _commit_time[sha] = ts
    return ts


def _fetch_radicle(base: str, nid: str):
    rid = f"rad:{nid}"
    r = _get(f"{base}/api/v1/repos/{rid}")
    if r.status_code == 404:
        raise ForgeError(f"{rid} not found on {urlparse(base).netloc}.")
    r.raise_for_status()
    info = r.json()
    proj = ((info.get("payloads") or {}).get("xyz.radicle.project") or {})
    data, meta = proj.get("data") or {}, proj.get("meta") or {}
    branch = data.get("defaultBranch") or "main"
    slug = re.sub(r"[^\w.-]+", "-", (data.get("name") or nid[:8]).lower()).strip("-") or nid[:8]
    host = urlparse(base).netloc
    web = f"{RAD_EXPLORER}/nodes/{host}/{rid}"
    archive = lambda ref: f"{base}/raw/{rid}/archive/{quote(ref, safe='/')}"  # noqa: E731

    refs = _git_refs(base, nid)
    # Build artifacts, where the repo publishes them (experimental COB): tag name -> artifacts
    artifacts: dict[str, list] = {}
    try:
        cr = _get(f"{base}/api/v1/repos/{rid}/releases")
        if cr.status_code == 200:
            for rel in cr.json():
                if rel.get("tagName"):
                    artifacts[rel["tagName"]] = rel.get("artifacts") or []
    except (httpx.HTTPError, ValueError):
        pass

    def art_assets(tag):
        seen, out = set(), []
        for a in artifacts.get(tag, []):
            if a["name"] in seen:
                continue
            seen.add(a["name"])
            locs = a.get("locations") or []
            out.append({"name": a["name"], "size": (a.get("metadata") or {}).get("sizeBytes"),
                        "updated_at": a.get("cid") or "",
                        # radiroh:// (iroh p2p) is not fetchable over HTTP; "" when nobody published a location
                        "browser_download_url": (locs[0].get("url") if locs else "") or ""})
        return out

    releases = []
    tags = sorted(n[len("refs/tags/"):] for n in refs if n.startswith("refs/tags/") and not n.endswith("^{}"))[-MAX_TAGS:]
    head = refs.get(f"refs/heads/{branch}") or meta.get("head")
    peeled = {t: refs.get(f"refs/tags/{t}^{{}}", refs[f"refs/tags/{t}"]) for t in tags}  # annotated tags -> commit
    todo = {c for c in [*peeled.values(), head] if c and c not in _commit_time}
    if todo:  # commit dates, fetched in parallel (first sync only; they're cached afterwards)
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda c: _commit_ts(base, rid, c), todo))
    for tag in tags:
        commit = peeled[tag]
        ts = _commit_ts(base, rid, commit)
        releases.append({
            "id": _int_id(f"tag:{rid}:{tag}"), "tag_name": tag, "name": tag, "prerelease": False, "draft": False,
            "published_at": _iso(ts) if ts else None, "created_at": None, "body": "", "html_url": web,
            "assets": [{"name": f"{slug}-{tag}.tar.gz", "size": None, "updated_at": commit,
                        "browser_download_url": archive(tag)}] + art_assets(tag)})

    if head:
        ts = _commit_ts(base, rid, head)
        releases.append({
            "id": _int_id(f"head:{rid}"), "tag_name": branch, "name": f"{branch} @ {head[:7]}", "prerelease": True,
            "draft": False, "published_at": _iso(ts) if ts else None, "created_at": None, "body": "",
            "html_url": web,
            # updated_at is the commit, so the snapshot is re-downloaded whenever the branch moves
            "assets": [{"name": f"{slug}-{branch}.tar.gz", "size": None, "updated_at": head,
                        "browser_download_url": archive(branch)}]})
    return releases, None, True


def fetch_releases(repo, etag=None):
    """repo: row/dict with base_url, kind, owner, name.
    Returns (releases | None if unchanged, etag, complete)."""
    try:
        if repo["kind"] == "radicle":
            return _fetch_radicle(repo["base_url"], repo["name"])
        if repo["kind"] == "gitea":
            return _fetch_gitea(repo["base_url"], repo["owner"], repo["name"])
        return _fetch_github(repo["owner"], repo["name"], etag)
    except httpx.HTTPError as e:
        raise ForgeError(f"Network problem talking to {repo['base_url']}: {e}") from e
