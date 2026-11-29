"""Check whether a newer version of Release Keeper exists on GitHub (cached, never blocks a page)."""
import os
import threading
import time

import httpx

from . import forge, version

REPO = os.environ.get("UPDATE_REPO", "ridgway90/release-keeper")
BRANCH = os.environ.get("UPDATE_BRANCH", "main")
ENABLED = os.environ.get("UPDATE_CHECK", "1") not in ("0", "false", "no")
TTL = 6 * 3600

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "result": None}


def _api(path: str):
    return forge._get(f"{forge.GITHUB_API}/repos/{REPO}/{path}", headers=forge._github_headers(None))


def _check() -> dict:
    base = {"version": version.VERSION, "commit": version.COMMIT, "repo": REPO}
    if not ENABLED:
        return {**base, "status": "disabled"}
    try:
        latest = None
        if version.COMMIT != "unknown":
            r = _api(f"compare/{version.COMMIT}...{BRANCH}")
            if r.status_code == 200:
                d = r.json()
                latest = d["commits"][-1] if d.get("commits") else None
                if d["status"] in ("identical", "behind"):  # same, or we're ahead of GitHub
                    return {**base, "status": "current"}
                if d["status"] in ("ahead", "diverged"):
                    c = latest or {}
                    return {**base, "status": "update", "behind_by": d.get("ahead_by"),
                            "latest": (c.get("sha") or "")[:7],
                            "message": ((c.get("commit") or {}).get("message") or "").split("\n")[0]}
            elif r.status_code not in (404, 422):
                return _http_problem(base, r.status_code)
        # Commit unknown to GitHub (or unknown build): just report what is newest.
        r = _api(f"commits/{BRANCH}")
        if r.status_code != 200:
            return _http_problem(base, r.status_code)
        c = r.json()
        return {**base, "status": "unknown", "latest": c["sha"][:7],
                "message": c["commit"]["message"].split("\n")[0]}
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return {**base, "status": "error", "detail": f"Couldn't reach GitHub: {e}"}


def _http_problem(base: dict, code: int) -> dict:
    if code in (401, 403, 404):
        hint = ("The repo is private or rate-limited. Set GITHUB_TOKEN to a token that can read "
                f"{REPO}, or set UPDATE_CHECK=0 to turn this off.")
    else:
        hint = f"GitHub answered HTTP {code}."
    return {**base, "status": "error", "detail": hint}


def get(force: bool = False) -> dict:
    with _lock:
        if force or _cache["result"] is None or time.time() - _cache["at"] > TTL:
            _cache["result"], _cache["at"] = _check(), time.time()
        return _cache["result"]
