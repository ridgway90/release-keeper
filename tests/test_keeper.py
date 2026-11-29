import importlib
import sys
from pathlib import Path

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
    monkeypatch.setattr(sync.github, "fetch_releases", lambda o, n, e: (releases, "etag"))

    def fake_dl(url, dest, expected):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"abc")
    monkeypatch.setattr(sync, "_download", fake_dl)

    with db.connect() as c:
        c.execute("INSERT INTO repos (owner, name, patterns, keep_stable, keep_prerelease) VALUES "
                  "('o','r','tool-*-linux.tgz',2,1)")
    sync.sync_repo(1)

    base = db.DOWNLOAD_DIR / "o" / "r"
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
    monkeypatch.setattr(sync.github, "fetch_releases", lambda o, n, e: ([rel], None))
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


def test_parse_repo():
    from app import github
    assert github.parse_repo("https://github.com/foo/bar.git") == ("foo", "bar")
    assert github.parse_repo("https://github.com/foo/bar/releases/tag/v1") == ("foo", "bar")
    assert github.parse_repo("foo/bar") == ("foo", "bar")
    with pytest.raises(github.GitHubError):
        github.parse_repo("nonsense")
