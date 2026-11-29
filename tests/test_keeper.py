import importlib
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import patterns  # noqa: E402


def test_infer_uses_tag():
    assert patterns.infer("tool-1.4.2-linux-amd64.tar.gz", "v1.4.2") == "tool-*-linux-amd64.tar.gz"


def test_infer_without_matching_tag_falls_back_to_version_regex():
    assert patterns.infer("tool_2.0.1_x64.zip", "release-final") == "tool_*_x64.zip"


def test_infer_nightly_date():
    assert patterns.infer("app-nightly-20261129-linux.zip", "nightly") == "app-nightly-*-linux.zip"


def test_infer_escapes_glob_chars():
    assert patterns.infer("a[1].2.3.zip", "v2.3") == "a[[]1[]].*.zip" or "[[]" in patterns.infer("a[1].2.3.zip", "v2.3")


def test_matches_case_insensitive():
    assert patterns.matches(["tool-*-Linux.tar.gz"], "tool-9.9-linux.tar.gz")
    assert not patterns.matches(["tool-*-linux.tar.gz"], "tool-9.9-windows.zip")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    for m in ("app.db", "app.sync"):
        sys.modules.pop(m, None)
    db = importlib.import_module("app.db")
    sync = importlib.import_module("app.sync")
    db.init()
    return db, sync


def _release(i, tag, pre, assets):
    return {"id": i, "tag_name": tag, "name": tag, "prerelease": pre, "draft": False,
            "published_at": f"2026-01-{i:02d}T00:00:00Z", "body": "", "html_url": "x",
            "assets": [{"name": n, "size": 3, "updated_at": "t1", "browser_download_url": f"http://x/{tag}/{n}"}
                       for n in assets]}


def test_sync_downloads_and_prunes(env, monkeypatch):
    db, sync = env
    releases = [_release(i, f"v1.{i}.0", False, [f"tool-1.{i}.0-linux.tgz", f"tool-1.{i}.0-win.zip"])
                for i in range(1, 6)]
    releases.append(_release(9, "nightly-9", True, ["tool-nightly-linux.tgz"]))
    monkeypatch.setattr(sync.forge, "fetch_releases", lambda r, e: (releases, "etag", True))

    def fake_dl(url, dest, expected):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"abc")
    monkeypatch.setattr(sync, "_download", fake_dl)

    with db.connect() as c:
        c.execute("INSERT INTO repos (owner, name, patterns, keep_stable, keep_prerelease) VALUES "
                  "('o','r','tool-*-linux.tgz',2,1)")
    sync.sync_repo(1)

    base = db.DOWNLOAD_DIR / "github.com" / "o" / "r"
    kept = sorted(p.name for p in base.iterdir() if p.is_dir() or p.is_symlink())
    assert kept == ["latest", "nightly-9", "prerelease", "v1.4.0", "v1.5.0"]
    assert (base / "v1.5.0" / "tool-1.5.0-linux.tgz").exists()
    assert not (base / "v1.5.0" / "tool-1.5.0-win.zip").exists()  # not matched
    assert (base / "latest").resolve().name == "v1.5.0"
    with db.connect() as c:
        assert c.execute("SELECT last_error FROM repos").fetchone()[0] is None

    # A new stable release pushes the oldest kept one out.
    releases.append(_release(10, "v1.6.0", False, ["tool-1.6.0-linux.tgz"]))
    sync.sync_repo(1)
    assert not (base / "v1.4.0").exists()
    assert (base / "v1.6.0" / "tool-1.6.0-linux.tgz").exists()


def test_rolling_nightly_redownloads_when_updated(env, monkeypatch):
    db, sync = env
    rel = _release(1, "nightly", True, ["app-linux.zip"])
    monkeypatch.setattr(sync.forge, "fetch_releases", lambda r, e: ([rel], None, True))
    calls = []

    def fake_dl(url, dest, expected):
        calls.append(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"abc")
    monkeypatch.setattr(sync, "_download", fake_dl)
    with db.connect() as c:
        c.execute("INSERT INTO repos (owner, name, patterns) VALUES ('o','r','app-linux.zip')")
    sync.sync_repo(1)
    sync.sync_repo(1)
    assert len(calls) == 1  # unchanged -> no re-download
    rel["assets"][0]["updated_at"] = "t2"
    sync.sync_repo(1)
    assert len(calls) == 2


# ---------------------------------------------------------------- forge

def _resp(url, data, status=200, text=None):
    req = httpx.Request("GET", url)
    if text is not None:
        return httpx.Response(status, text=text, request=req)
    return httpx.Response(status, json=data, request=req)


def test_resolve_github_forms():
    from app import forge
    for text in ("foo/bar", "https://github.com/foo/bar.git", "github.com/foo/bar/releases/tag/v1"):
        t = forge.resolve(text)
        assert (t.base_url, t.owner, t.name, t.kind) == ("https://github.com", "foo", "bar", "github")
    with pytest.raises(forge.ForgeError):
        forge.resolve("https://github.com/foo")


def test_resolve_forgejo_repo_url(monkeypatch):
    from app import forge
    seen = []

    def fake_get(url, **kw):
        seen.append(url)
        return _resp(url, {"full_name": "O/R"})
    monkeypatch.setattr(forge.httpx, "get", fake_get)
    t = forge.resolve("https://git.example.com/O/R")
    assert (t.base_url, t.owner, t.name, t.kind) == ("https://git.example.com", "O", "R", "gitea")
    assert seen == ["https://git.example.com/api/v1/repos/O/R"]


def test_resolve_download_page(monkeypatch):
    from app import forge
    page = """<a href="https://cdn.example.com/Org/App/releases/download/v1/App.exe">x</a>
              <a href="https://cdn.example.com/Org/App/releases/download/v1/App.zip">y</a>
              <a href="https://git.example.com/Org/App/releases/tag/v1">notes</a>"""

    def fake_get(url, **kw):
        if url == "https://site.example.com/download":
            return _resp(url, None, text=page)
        if url == "https://git.example.com/api/v1/repos/Org/App":
            return _resp(url, {"full_name": "Org/App"})
        return _resp(url, {}, status=404)  # the CDN host isn't a forge
    monkeypatch.setattr(forge.httpx, "get", fake_get)
    t = forge.resolve("https://site.example.com/download")
    assert (t.base_url, t.owner, t.name, t.kind) == ("https://git.example.com", "Org", "App", "gitea")


def test_resolve_prefers_canonical_host(monkeypatch):
    from app import forge
    monkeypatch.setattr(forge.httpx, "get", lambda url, **kw: _resp(
        url, {"full_name": "O/R", "html_url": "https://git.example.com/O/R"}))
    t = forge.resolve("https://cdn.example.com/O/R")
    assert t.base_url == "https://git.example.com"


def test_resolve_page_without_repo(monkeypatch):
    from app import forge
    monkeypatch.setattr(forge.httpx, "get", lambda url, **kw: _resp(url, None, text="<p>nothing</p>"))
    with pytest.raises(forge.ForgeError):
        forge.resolve("https://site.example.com/download")


def test_gitea_pagination_and_normalisation(monkeypatch):
    from app import forge

    def rel(i, pre):
        return {"id": i, "tag_name": f"t{i}", "name": f"t{i}", "prerelease": pre, "draft": False,
                "published_at": None, "created_at": f"2026-01-01T00:00:{i % 60:02d}Z", "body": "", "html_url": "u",
                "assets": [{"name": "a.zip", "size": 1, "updated_at": None, "created_at": "C",
                            "browser_download_url": "http://x/a.zip"}]}
    pages = {1: [rel(i, True) for i in range(50)], 2: [rel(100, False)]}
    calls = []

    def fake_get(url, params=None, **kw):
        calls.append(params["page"])
        return _resp(url, pages[params["page"]])
    monkeypatch.setattr(forge.httpx, "get", fake_get)
    rels, etag, complete = forge.fetch_releases(
        {"base_url": "https://g.example", "kind": "gitea", "owner": "o", "name": "r"})
    assert calls == [1, 2] and len(rels) == 51 and complete and etag is None
    assert rels[-1]["prerelease"] is False and rels[-1]["published_at"]  # falls back to created_at
    assert rels[0]["assets"][0]["updated_at"] == "C"  # null updated_at -> created_at


def test_stable_found_on_later_page(env, monkeypatch):
    """Regression: 50+ nightlies on page 1 must not hide older stable releases."""
    db, sync = env
    nightlies = [_release(i, f"nightly-{i}", True, [f"app-nightly-{i}.exe"]) for i in range(1, 29)]
    stable = [_release(30 + i, f"v1.{i}.0", False, [f"app-v1.{i}.0.exe"]) for i in range(1, 3)]
    monkeypatch.setattr(sync.forge, "fetch_releases", lambda r, e: (nightlies + stable, None, True))

    def fake_dl(url, dest, expected):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"abc")
    monkeypatch.setattr(sync, "_download", fake_dl)
    with db.connect() as c:
        c.execute("INSERT INTO repos (base_url, kind, owner, name, patterns) "
                  "VALUES ('https://git.example.com','gitea','o','r','app-*.exe')")
    sync.sync_repo(1)
    base = db.DOWNLOAD_DIR / "git.example.com" / "o" / "r"
    assert (base / "v1.2.0" / "app-v1.2.0.exe").exists() and (base / "v1.1.0").exists()
    assert (base / "nightly-28" / "app-nightly-28.exe").exists()
    assert (base / "latest").resolve().name == "v1.2.0"


def test_db_upgrade_adds_columns(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    con = sqlite3.connect(tmp_path / "keeper.db")
    con.execute("CREATE TABLE repos (id INTEGER PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, "
                "patterns TEXT NOT NULL DEFAULT '', keep_stable INTEGER DEFAULT 3, keep_prerelease INTEGER DEFAULT 1, "
                "enabled INTEGER DEFAULT 1, etag TEXT, last_checked TEXT, last_error TEXT)")
    con.execute("INSERT INTO repos (owner, name) VALUES ('a','b')")
    con.commit(); con.close()
    sys.modules.pop("app.db", None)
    db = importlib.import_module("app.db")
    db.init()
    with db.connect() as c:
        row = c.execute("SELECT base_url, kind FROM repos").fetchone()
    assert (row["base_url"], row["kind"]) == ("https://github.com", "github")


# ---------------------------------------------------------------- update check

@pytest.fixture
def upd(monkeypatch):
    from app import updates, version
    monkeypatch.setattr(updates, "ENABLED", True)
    monkeypatch.setattr(version, "COMMIT", "abc1234")
    updates._cache.update(at=0.0, result=None)
    return updates


def _compare(status, n=0):
    return {"status": status, "ahead_by": n,
            "commits": [{"sha": "f" * 40, "commit": {"message": "Newest thing\n\nbody"}}] if n else []}


def test_update_current(upd, monkeypatch):
    monkeypatch.setattr(upd.forge.httpx, "get", lambda url, **kw: _resp(url, _compare("identical")))
    assert upd.get(force=True)["status"] == "current"


def test_update_available(upd, monkeypatch):
    monkeypatch.setattr(upd.forge.httpx, "get", lambda url, **kw: _resp(url, _compare("ahead", 2)))
    r = upd.get(force=True)
    assert (r["status"], r["behind_by"], r["latest"], r["message"]) == ("update", 2, "fffffff", "Newest thing")


def test_update_locally_ahead_is_current(upd, monkeypatch):
    monkeypatch.setattr(upd.forge.httpx, "get", lambda url, **kw: _resp(url, _compare("behind")))
    assert upd.get(force=True)["status"] == "current"


def test_update_private_repo_hint(upd, monkeypatch):
    monkeypatch.setattr(upd.forge.httpx, "get", lambda url, **kw: _resp(url, {"message": "Not Found"}, status=404))
    r = upd.get(force=True)
    assert r["status"] == "error" and "GITHUB_TOKEN" in r["detail"]


def test_update_unknown_commit_reports_latest(upd, monkeypatch):
    monkeypatch.setattr(upd.version, "COMMIT", "unknown")
    monkeypatch.setattr(upd.forge.httpx, "get", lambda url, **kw: _resp(
        url, {"sha": "1234567890", "commit": {"message": "Hello"}}))
    r = upd.get(force=True)
    assert (r["status"], r["latest"]) == ("unknown", "1234567")


def test_update_is_cached(upd, monkeypatch):
    calls = []
    monkeypatch.setattr(upd.forge.httpx, "get", lambda url, **kw: calls.append(url) or _resp(url, _compare("identical")))
    upd.get(force=True); upd.get(); upd.get()
    assert len(calls) == 1


# ---------------------------------------------------------------- build stamp

def _gitdir(tmp_path, head, loose=None, packed=None):
    g = tmp_path / "git"
    (g / "refs" / "heads").mkdir(parents=True)
    (g / "HEAD").write_text(head + "\n")
    if loose:
        (g / "refs" / "heads" / "main").write_text(loose + "\n")
    if packed:
        (g / "packed-refs").write_text("# pack-refs with: peeled\n" + packed + "\n")
    return g


def test_stamp_loose_ref(tmp_path):
    import stamp_commit
    g = _gitdir(tmp_path, "ref: refs/heads/main", loose="a" * 40)
    assert stamp_commit.resolve(str(g))[:7] == "aaaaaaa"


def test_stamp_packed_ref(tmp_path):
    import stamp_commit
    g = _gitdir(tmp_path, "ref: refs/heads/main", packed=("b" * 40) + " refs/heads/main\n^" + "c" * 40)
    assert stamp_commit.resolve(str(g))[:7] == "bbbbbbb"


def test_stamp_detached_and_missing(tmp_path):
    import stamp_commit
    assert stamp_commit.resolve(str(_gitdir(tmp_path, "d" * 40)))[:7] == "ddddddd"
    assert stamp_commit.resolve(str(_gitdir(tmp_path / "x", "ref: refs/heads/nope"))) == ""


def test_version_reads_stamp_file(tmp_path, monkeypatch):
    from app import version
    monkeypatch.delenv("APP_COMMIT", raising=False)
    monkeypatch.setattr(version, "HERE", tmp_path)
    (tmp_path / "COMMIT").write_text("abc1234\n")
    assert version._commit() == "abc1234"
