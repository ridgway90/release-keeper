# Release Keeper

Paste a repo URL, pick the file(s) you want once, and it keeps the latest
releases downloaded automatically: the last N stable releases plus the newest
pre-release/nightly.

## Supported sources

Paste any of these into the *Add repo* box:

| You paste | Example |
|---|---|
| GitHub repo | `https://github.com/owner/repo` or just `owner/repo` |
| Forgejo / Gitea / Codeberg repo | `https://git.example.com/owner/repo` |
| Radicle repo | `https://radicle.network/nodes/<seed>/rad:z3U…` (the explorer URL), or a bare `rad:z3U…` |
| A normal download page | `https://example.com/download`. The page's `.../releases/download/...` and `.../releases/tag/...` links are used to find the repo behind it. |

Radicle repos are described in [Radicle](#radicle) below. Forgejo/Gitea servers are detected automatically (via `/api/v1`). Long release lists are paged
through (up to 500 releases), so stable releases buried behind many nightlies are still found.
GitLab and pages with no release API are not supported yet.

## Radicle

Radicle has no GitHub-style releases, so a repo is mapped like this (all over plain HTTPS from a seed node,
no Radicle software needed):

- each **git tag** is a stable release with a **source archive** (`<name>-<tag>.tar.gz`);
- the **default branch** is a rolling pre-release snapshot (`<name>-main.tar.gz`), re-downloaded when the branch moves;
- build files a project lists as artifacts (the experimental `dev.radicle.artifact` objects, such as a `.exe`) are
  shown with a **p2p only** label. They are offered over Radicle's iroh peer-to-peer network, not HTTP, so this app
  cannot download them. Untagged builds are not listed.
- It does **not compile** anything. Running a stranger's build scripts on your server is unsafe, so you get the
  source archive and build it yourself.

Seed archives are generated on demand and sometimes come back truncated, so every Radicle archive is checked
(fully read) before it is kept. If the seed's copy is bad, the app builds the same archive itself: it fetches that
tag/branch over git (HTTPS) and runs `git archive` (identical contents; verified against a seed's good copy).
This needs `git`, which the Docker image includes; without it the app just retries the seed. If both fail,
the error is shown on the repo page and retried at the next sync. Nothing corrupt is ever kept.
Use the explorer URL so the app knows which seed to ask; a bare `rad:` id is looked up on `RADICLE_SEED`
(default `seed.radicle.garden`).

## How it works

1. **Add a repo** – paste a URL as above. The release list is fetched.
2. **Pick once** – tick the file(s) you want from any release and press *Use selected as pattern*.
   `tool-1.4.2-linux-amd64.tar.gz` becomes `tool-*-linux-amd64.tar.gz`. You can edit patterns by hand.
3. **It takes over** – every `POLL_MINUTES` (default 60) it checks for new releases, downloads files
   matching the patterns, and prunes releases outside your retention (default: 3 stable + 1 pre-release).
   Rolling nightlies (same tag, re-uploaded assets) are re-downloaded when the asset changes.

Nothing is downloaded until a pattern is set. If a repo changes its naming and nothing matches,
the new release shows no "downloaded" chip, so edit the pattern.

Files are stored as `data/downloads/<host>/<owner>/<repo>/<tag>/<file>`, with convenience symlinks
`latest` (newest stable) and `prerelease` (newest pre-release) in each repo folder, served at
`/files/<host>/<owner>/<repo>/latest/<file>`. That makes stable URLs for scripts, e.g.
`curl -O http://host:8080/files/github.com/owner/repo/latest/tool-linux-amd64.tar.gz`.

## Deploy on Proxmox (Debian LXC + Docker)

1. Create a Debian 12 LXC. Under *Options → Features* enable **nesting** (and **keyctl**) so Docker works.
2. Inside it, install Docker: `curl -fsSL https://get.docker.com | sh`
3. Copy this folder in, then:

```bash
cd release-keeper
echo "GITHUB_TOKEN=ghp_yourtoken" > .env   # optional, raises API limit 60 -> 5000/hour
./update.sh   # or: docker compose up -d --build
```

4. Open `http://<lxc-ip>:8080`.

To store downloads on bulk storage, bind-mount a host/NAS path into the LXC and change
`./data:/data` in `docker-compose.yml`.

## Updating

The page footer shows the version and build commit, and checks GitHub for newer code
(cached for 6 hours; *check now* forces it). To update:

```bash
./update.sh
```

That pulls, rebuilds, and stamps the build with its commit so the footer can compare.
Because this repo is private, the update check needs `GITHUB_TOKEN` set to a token that can read it
(a fine-grained token with *Contents: read* on this repo is enough). Without one the footer says so.
Set `UPDATE_CHECK=0` to switch the check off.

## Notes

- **No login.** Keep it on your LAN or behind a reverse proxy with auth.
- Public repos only (downloads use the public asset URLs). `GITHUB_TOKEN` is only ever sent to GitHub.
- Pasting a download page makes the server fetch that URL, which is fine on a private network but another reason not to expose it publicly.
- `GITHUB_API` env var overrides the GitHub API base URL (GitHub Enterprise, testing).
- Upgrading from the first version: the database is migrated automatically, but download folders now include the host, so existing GitHub files are re-downloaded into `downloads/github.com/...`.
- Tests: `pip install pytest && pytest`
