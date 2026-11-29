"""Print the short commit a .git directory points at (no git binary needed).

Used by the Dockerfile so the build knows its own commit however it was started.
Usage: python stamp_commit.py <path-to-git-dir>
"""
import sys
from pathlib import Path


def resolve(gitdir: str) -> str:
    g = Path(gitdir)
    head = (g / "HEAD").read_text().strip()
    if not head.startswith("ref:"):
        return head  # detached HEAD
    ref = head.split(None, 1)[1]
    loose = g / ref
    if loose.is_file():
        return loose.read_text().strip()
    packed = g / "packed-refs"
    if packed.is_file():
        for line in packed.read_text().splitlines():
            if line and line[0] not in "#^":
                sha, _, name = line.partition(" ")
                if name.strip() == ref:
                    return sha
    return ""


if __name__ == "__main__":
    try:
        print(resolve(sys.argv[1])[:7] or "unknown")
    except (OSError, IndexError):
        print("unknown")
