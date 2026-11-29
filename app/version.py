"""Build identity: semantic version (app/VERSION) plus the git commit it was built from."""
import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSION = (HERE / "VERSION").read_text().strip()


def _commit() -> str:
    env = os.environ.get("APP_COMMIT", "").strip()
    if env and env != "unknown":
        return env
    try:  # running from a git checkout (not inside Docker)
        out = subprocess.run(["git", "-C", str(HERE), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


COMMIT = _commit()
