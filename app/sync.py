"""Poll GitHub, apply retention, download matching assets."""
import gzip
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx

from urllib.parse import unquote, urlparse

from . import db, forge, patterns

log = logging.getLogger("keeper")
POLL_MINUTES = int(os.environ.get("POLL_MINUTES", "60"))

_pool = ThreadPoolExecutor(max_workers=1)  # one sync at a time, keeps things simple
_pending: set[int] = set()
_pending_lock = threading.Lock()


def _safe(s: str) -> str:
    s = re.sub(r"[^\w.+\-]", "_", s).strip(".")
    return s or "_"


def repo_dir(repo) -> Path:
    host = urlparse(repo["base_url"]).netloc
    return db.DOWNLOAD_DIR / _safe(host) / _safe(repo["owner"]) / _safe(repo["name"])


def release_dir(repo, tag: str) -> Path:
    return repo_dir(repo) / _safe(tag)


def keep_ids(releases, keep_stable: int, keep_pre: int) -> set[int]:
    """releases: rows with id, prerelease, published_at. Newest N of each kind."""
    ordered = sorted(releases, key=lambda r: r["published_at"] or "", reverse=True)
    stable = [r["id"] for r in ordered if not r["prerelease"]][: max(keep_stable, 0)]
    pre = [r["id"] for r in ordered if r["prerelease"]][: max(keep_pre, 0)]
    return set(stable) | set(pre)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def schedule(repo_id: int):
    with _pending_lock:
        if repo_id in _pending:
            return
        _pending.add(repo_id)
    _pool.submit(_run, repo_id)


def is_pending(repo_id: int) -> bool:
    with _pending_lock:
        return repo_id in _pending


def _run(repo_id: int):
    try:
        sync_repo(repo_id)
    except Exception:
        log.exception("sync failed for repo %s", repo_id)
    finally:
        with _pending_lock:
            _pending.discard(repo_id)


def poll_loop(stop: threading.Event):
    while not stop.is_set():
        with db.connect() as c:
            ids = [r["id"] for r in c.execute("SELECT id FROM repos WHERE enabled = 1")]
        for i in ids:
            schedule(i)
        stop.wait(POLL_MINUTES * 60)


def _store_releases(c, repo, fetched, complete):
    seen = set()
    for r in fetched:
        c.execute(
            """INSERT INTO releases (repo_id, gh_id, tag, title, prerelease, published_at, body, html_url)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(repo_id, gh_id) DO UPDATE SET tag=excluded.tag, title=excluded.title,
                 prerelease=excluded.prerelease, published_at=excluded.published_at,
                 body=excluded.body, html_url=excluded.html_url""",
            (repo["id"], r["id"], r["tag_name"], r.get("name"), int(r["prerelease"]),
             r.get("published_at") or r.get("created_at"), r.get("body"), r.get("html_url")),
        )
        rel_id = c.execute("SELECT id FROM releases WHERE repo_id=? AND gh_id=?", (repo["id"], r["id"])).fetchone()["id"]
        seen.add(r["id"])
        names = []
        for a in r.get("assets", []):
            names.append(a["name"])
            old = c.execute("SELECT * FROM assets WHERE release_id=? AND name=?", (rel_id, a["name"])).fetchone()
            if old is None:
                c.execute(
                    "INSERT INTO assets (release_id, name, size, updated_at, url) VALUES (?,?,?,?,?)",
                    (rel_id, a["name"], a["size"], a["updated_at"], a["browser_download_url"]),
                )
            else:
                c.execute(
                    "UPDATE assets SET size=?, updated_at=?, url=? WHERE id=?",
                    (a["size"], a["updated_at"], a["browser_download_url"], old["id"]),
                )
        # assets removed upstream
        for row in c.execute("SELECT id, name, local_path FROM assets WHERE release_id=?", (rel_id,)).fetchall():
            if row["name"] not in names:
                _rm(row["local_path"])
                c.execute("DELETE FROM assets WHERE id=?", (row["id"],))
    # Releases deleted upstream (only trustworthy when we saw the whole list).
    if complete:
        for row in c.execute("SELECT id, gh_id, tag FROM releases WHERE repo_id=?", (repo["id"],)).fetchall():
            if row["gh_id"] not in seen:
                _rm_dir(release_dir(repo, row["tag"]))
                c.execute("DELETE FROM releases WHERE id=?", (row["id"],))


def _rm(path):
    if path:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


def _rm_dir(path: Path):
    shutil.rmtree(path, ignore_errors=True)


def _verify(path: Path, name: str):
    """Archives whose size we couldn't know in advance (e.g. Radicle builds them on request) must be
    read through once, so a truncated one is never kept as if it were good."""
    low = name.lower()
    try:
        if low.endswith((".tar.gz", ".tgz", ".gz")):
            with gzip.open(path, "rb") as f:
                while f.read(1 << 20):
                    pass
        elif low.endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                if z.testzip() is not None:
                    raise IOError("zip has a damaged member")
    except (EOFError, OSError, zlib.error, zipfile.BadZipFile) as e:
        raise IOError(f"the server sent an incomplete or corrupt archive ({e})") from e


def _download_once(url: str, dest: Path, expected: int | None):
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=httpx.Timeout(30, read=120),
                          headers={"User-Agent": "release-keeper", "Accept-Encoding": "identity"}) as r:
            r.raise_for_status()
            with open(part, "wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
        if expected is not None and part.stat().st_size != expected:
            raise IOError(f"size mismatch: got {part.stat().st_size}, expected {expected}")
        if expected is None:
            _verify(part, dest.name)
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)


def _bust(url: str, attempt: int) -> str:
    """Radicle seeds sit behind a cache that now and then keeps a half-generated archive for 10 minutes.
    A throwaway query parameter on a retry skips that cached copy (the seed ignores unknown parameters)."""
    if attempt and "/raw/rad:" in url:
        return f"{url}{'&' if '?' in url else '?'}cb={int(time.time())}{attempt}"
    return url


def _radicle_git(url: str):
    """(git url, ref) for a Radicle seed archive URL, else None."""
    m = re.match(r"^(https?://[^/]+)/raw/rad:([A-Za-z0-9]+)/archive/([^?]+)", url)
    return (f"{m.group(1)}/{m.group(2)}.git", unquote(m.group(3))) if m else None


def _git_archive(git_url: str, ref: str, dest: Path, timeout: int = 600):
    """Build dest (.tar.gz) from the repo itself: shallow-fetch the tag/branch over git and `git archive` it.
    Slower to set up than a seed's ready-made archive but not subject to its truncation problem."""
    git = shutil.which("git")
    if not git:
        raise OSError("git is not installed")
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".gitfetch-", dir=dest.parent))
    part = dest.with_name(dest.name + ".part")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "http:https:file"}
    prefix = re.sub(r"(\.tar\.gz|\.tgz)$", "", dest.name) + "/"

    def run(*args):
        try:
            subprocess.run([git, *args], cwd=work, env=env, check=True, capture_output=True, timeout=timeout)
        except subprocess.CalledProcessError as e:
            tail = (e.stderr or b"").decode(errors="replace").strip().splitlines()[-1:] or [""]
            raise OSError(f"git {args[0]} failed: {tail[0]}") from e
        except subprocess.TimeoutExpired as e:
            raise OSError(f"git {args[0]} timed out") from e

    try:
        run("init", "-q")
        for full in (f"refs/tags/{ref}", f"refs/heads/{ref}"):  # full names: a ref can never act as an option
            try:
                run("fetch", "-q", "--depth", "1", git_url, full)
                break
            except OSError as e:
                last = e
        else:
            raise OSError(f"couldn't fetch {ref!r} with git ({last})")
        run("archive", "--format=tar.gz", f"--prefix={prefix}", "-o", str(part), "FETCH_HEAD")
        _verify(part, dest.name)
        os.replace(part, dest)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        part.unlink(missing_ok=True)


def _download(url: str, dest: Path, expected: int | None, attempts: int | None = None):
    if attempts is None:  # Radicle seeds were seen to need ~6 tries for one archive
        attempts = 5 if "/raw/rad:" in url else 3
    rad = _radicle_git(url)
    for i in range(attempts):
        try:
            return _download_once(_bust(url, i), dest, expected)
        except (OSError, httpx.TransportError) as e:  # truncated/corrupt/dropped: worth another go
            if rad and i == 0 and shutil.which("git"):
                # The seed's archive is the flaky part; build the same thing from git instead of waiting.
                try:
                    _git_archive(*rad, dest)
                    log.info("%s: seed archive failed (%s); built it with git instead", dest.name, e)
                    return
                except (OSError, subprocess.SubprocessError) as ge:
                    log.warning("%s: git fallback failed too: %s", dest.name, ge)
            if i == attempts - 1:
                raise
            log.info("retrying %s after: %s", dest.name, e)
            time.sleep(2 * (i + 1))


def _has_files(d: Path) -> bool:
    return d.is_dir() and any(p.is_file() and not p.name.endswith(".part") for p in d.iterdir())


def _update_links(repo, releases):
    base = repo_dir(repo)
    base.mkdir(parents=True, exist_ok=True)
    for link, want_pre in (("latest", False), ("prerelease", True)):
        cands = sorted((r for r in releases if bool(r["prerelease"]) == want_pre and
                        _has_files(release_dir(repo, r["tag"]))),
                       key=lambda r: r["published_at"] or "", reverse=True)
        p = base / link
        if p.is_symlink() or p.exists():
            p.unlink()
        if cands:
            p.symlink_to(_safe(cands[0]["tag"]))


def sync_repo(repo_id: int):
    with db.connect() as c:
        repo = c.execute("SELECT * FROM repos WHERE id=?", (repo_id,)).fetchone()
    if repo is None:
        return
    try:
        fetched, etag, complete = forge.fetch_releases(repo, repo["etag"])
        with db.connect() as c:
            if fetched is not None:
                _store_releases(c, repo, fetched, complete)
            c.execute("UPDATE repos SET etag=? WHERE id=?", (etag, repo_id))
        _apply(repo_id)
        err = None
    except Exception as e:  # shown on the repo page
        log.warning("sync %s/%s: %s", repo["owner"], repo["name"], e)
        err = str(e)
    with db.connect() as c:
        c.execute("UPDATE repos SET last_checked=?, last_error=? WHERE id=?", (_now(), err, repo_id))


def apply_now(repo_id: int):
    _apply(repo_id)


def _apply(repo_id: int):
    """Retention + downloads from what's already in the DB."""
    with db.connect() as c:
        repo = c.execute("SELECT * FROM repos WHERE id=?", (repo_id,)).fetchone()
        releases = c.execute("SELECT * FROM releases WHERE repo_id=?", (repo_id,)).fetchall()
    keep = keep_ids(releases, repo["keep_stable"], repo["keep_prerelease"])
    pats = patterns.parse(repo["patterns"])
    errors = []

    for rel in releases:
        rdir = release_dir(repo, rel["tag"])
        with db.connect() as c:
            assets = c.execute("SELECT * FROM assets WHERE release_id=?", (rel["id"],)).fetchall()
        if rel["id"] not in keep:
            if rdir.exists():
                _rm_dir(rdir)
            with db.connect() as c:
                c.execute("UPDATE assets SET local_path=NULL, dl_updated_at=NULL WHERE release_id=?", (rel["id"],))
            continue
        for a in assets:
            wanted = patterns.matches(pats, a["name"])
            have = a["local_path"] and Path(a["local_path"]).exists() and a["dl_updated_at"] == a["updated_at"]
            if not wanted:
                continue
            if have or not a["url"].startswith(("http://", "https://")):
                continue  # already stored, or only offered over p2p (e.g. Radicle iroh) — nothing to fetch
            dest = rdir / _safe(a["name"])
            try:
                log.info("downloading %s/%s %s %s", repo["owner"], repo["name"], rel["tag"], a["name"])
                _download(a["url"], dest, a["size"])
                with db.connect() as c:
                    c.execute("UPDATE assets SET local_path=?, dl_updated_at=?, error=NULL WHERE id=?",
                              (str(dest), a["updated_at"], a["id"]))
            except Exception as e:
                errors.append(f"{a['name']}: {e}")
                with db.connect() as c:
                    c.execute("UPDATE assets SET error=? WHERE id=?", (str(e), a["id"]))
    for rel in releases:  # a failed download can leave an empty folder behind
        d = release_dir(repo, rel["tag"])
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    _update_links(repo, releases)
    if errors:
        raise RuntimeError("Download problems: " + "; ".join(errors[:3]))
