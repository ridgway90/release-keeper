import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from urllib.parse import urlencode, urlparse

from . import db, forge, patterns, sync, updates, version

BASE = Path(__file__).parent
stop_event = threading.Event()


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    t = threading.Thread(target=sync.poll_loop, args=(stop_event,), daemon=True)
    t.start()
    yield
    stop_event.set()


app = FastAPI(title="Release Keeper", lifespan=lifespan)
db.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/files", StaticFiles(directory=db.DOWNLOAD_DIR), name="files")
templates = Jinja2Templates(directory=BASE / "templates")


def _size(n):
    if not n:
        return ""  # unknown (e.g. a Radicle source archive is built on request)
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _day(s):
    return (s or "")[:10]


def repo_label(repo) -> str:
    if repo["kind"] == "radicle":
        return repo["title"] or f"rad:{repo['name'][:8]}…"
    return f"{repo['owner']}/{repo['name']}"


def repo_web(repo) -> str:
    if repo["kind"] == "radicle":
        return f"{forge.RAD_EXPLORER}/nodes/{urlparse(repo['base_url']).netloc}/rad:{repo['name']}"
    return f"{repo['base_url']}/{repo['owner']}/{repo['name']}"


templates.env.globals["repo_label"] = repo_label
templates.env.filters["size"] = _size
templates.env.filters["day"] = _day


def _host(base_url: str) -> str:
    return urlparse(base_url).netloc


templates.env.filters["host"] = _host
templates.env.globals["app_version"] = version.VERSION
templates.env.globals["app_commit"] = version.COMMIT


def _go(url: str):
    return RedirectResponse(url, status_code=303)


def _repo_or_404(c, repo_id: int):
    repo = c.execute("SELECT * FROM repos WHERE id=?", (repo_id,)).fetchone()
    if repo is None:
        raise HTTPException(404, "Unknown repo")
    return repo


@app.get("/api/update")
def update_status(force: int = 0):
    return updates.get(force=bool(force))


@app.get("/")
def index(request: Request, error: str = ""):
    with db.connect() as c:
        repos = []
        for r in c.execute("SELECT * FROM repos ORDER BY owner, name").fetchall():
            rels = c.execute("SELECT * FROM releases WHERE repo_id=?", (r["id"],)).fetchall()
            stable = max((x for x in rels if not x["prerelease"]),
                         key=lambda x: x["published_at"] or "", default=None)
            pre = max((x for x in rels if x["prerelease"]), key=lambda x: x["published_at"] or "", default=None)
            n = c.execute(
                """SELECT COUNT(*) n, COALESCE(SUM(size),0) s FROM assets
                   WHERE local_path IS NOT NULL AND release_id IN (SELECT id FROM releases WHERE repo_id=?)""",
                (r["id"],)).fetchone()
            repos.append({**dict(r), "stable": stable, "pre": pre, "files": n["n"], "bytes": n["s"],
                          "syncing": sync.is_pending(r["id"])})
    return templates.TemplateResponse(request, "index.html", {"repos": repos, "error": error})


@app.post("/repos")
def add_repo(url: str = Form(...)):
    try:
        t = forge.resolve(url)
    except forge.ForgeError as e:
        return _go("/?" + urlencode({"error": str(e)}))
    with db.connect() as c:
        c.execute("INSERT OR IGNORE INTO repos (base_url, kind, owner, name, title) VALUES (?,?,?,?,?)",
                  (t.base_url, t.kind, t.owner, t.name, t.title or None))
        repo = c.execute("SELECT id FROM repos WHERE base_url=? AND owner=? AND name=?",
                         (t.base_url, t.owner, t.name)).fetchone()
    sync.schedule(repo["id"])
    return _go(f"/repo/{repo['id']}")


@app.get("/repo/{repo_id}")
def repo_page(request: Request, repo_id: int):
    with db.connect() as c:
        repo = _repo_or_404(c, repo_id)
        rels = c.execute(
            "SELECT * FROM releases WHERE repo_id=? ORDER BY published_at DESC", (repo_id,)).fetchall()
        assets = {}
        for a in c.execute(
                "SELECT a.* FROM assets a JOIN releases r ON r.id=a.release_id WHERE r.repo_id=? ORDER BY a.name",
                (repo_id,)):
            assets.setdefault(a["release_id"], []).append(a)
    pats = patterns.parse(repo["patterns"])
    keep = sync.keep_ids(rels, repo["keep_stable"], repo["keep_prerelease"])
    rows = []
    for r in rels:
        rdir = sync.release_dir(repo, r["tag"])
        items = []
        for a in assets.get(r["id"], []):
            matched = patterns.matches(pats, a["name"])
            have = bool(a["local_path"]) and Path(a["local_path"]).exists()
            link = f"/files/{rdir.relative_to(db.DOWNLOAD_DIR).as_posix()}/{sync._safe(a['name'])}" if have else None
            if have:
                state = "downloaded"
            elif not a["url"].startswith(("http://", "https://")):
                state = "p2p"  # only offered over a peer-to-peer network; this app can't fetch it
            elif a["error"] and matched and r["id"] in keep:
                state = "error"
            elif matched and r["id"] in keep:
                state = "queued"
            elif matched:
                state = "matched"
            else:
                state = ""
            items.append({**dict(a), "matched": matched, "state": state, "link": link})
        rows.append({**dict(r), "kept": r["id"] in keep, "assets": items})
    return templates.TemplateResponse(request, "repo.html", {
        "repo": repo, "web": repo_web(repo), "releases": rows, "has_patterns": bool(pats), "syncing": sync.is_pending(repo_id)})


@app.post("/repo/{repo_id}/settings")
def save_settings(repo_id: int, patterns_text: str = Form(""), keep_stable: int = Form(3),
                  keep_prerelease: int = Form(1), enabled: str = Form("")):
    with db.connect() as c:
        _repo_or_404(c, repo_id)
        c.execute("UPDATE repos SET patterns=?, keep_stable=?, keep_prerelease=?, enabled=? WHERE id=?",
                  ("\n".join(patterns.parse(patterns_text)), max(keep_stable, 0), max(keep_prerelease, 0),
                   1 if enabled else 0, repo_id))
    sync.schedule(repo_id)
    return _go(f"/repo/{repo_id}")


@app.post("/repo/{repo_id}/pick")
async def pick(request: Request, repo_id: int):
    form = await request.form()
    ids = [int(x) for x in form.getlist("asset") if str(x).isdigit()]
    if not ids:
        return _go(f"/repo/{repo_id}")
    with db.connect() as c:
        _repo_or_404(c, repo_id)
        q = ",".join("?" * len(ids))
        picks = [(r["name"], r["tag"]) for r in c.execute(
            f"""SELECT a.name, r.tag FROM assets a JOIN releases r ON r.id=a.release_id
                WHERE r.repo_id=? AND a.id IN ({q})""", [repo_id, *ids])]
        pats = patterns.infer_many(picks)
        c.execute("UPDATE repos SET patterns=? WHERE id=?", ("\n".join(pats), repo_id))
    sync.schedule(repo_id)
    return _go(f"/repo/{repo_id}")


@app.post("/repo/{repo_id}/sync")
def sync_now(repo_id: int):
    with db.connect() as c:
        _repo_or_404(c, repo_id)
        c.execute("UPDATE repos SET etag=NULL WHERE id=?", (repo_id,))
    sync.schedule(repo_id)
    return _go(f"/repo/{repo_id}")


@app.post("/repo/{repo_id}/delete")
def delete_repo(repo_id: int, delete_files: str = Form("")):
    with db.connect() as c:
        repo = _repo_or_404(c, repo_id)
        c.execute("DELETE FROM repos WHERE id=?", (repo_id,))
    if delete_files:
        shutil.rmtree(sync.repo_dir(repo), ignore_errors=True)
    return _go("/")
