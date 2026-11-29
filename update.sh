#!/usr/bin/env bash
# Pull the latest code and rebuild, stamping the build with its git commit
# so the page footer can tell you whether you're up to date.
set -euo pipefail
cd "$(dirname "$0")"
git pull --ff-only
export APP_COMMIT="$(git rev-parse --short HEAD)"  # optional: the Dockerfile also reads it from .git
docker compose up -d --build
echo "Release Keeper now running build $APP_COMMIT (v$(cat app/VERSION))"
