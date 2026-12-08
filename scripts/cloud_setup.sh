#!/usr/bin/env bash
# Prepare the cloud (Linux) test environment. Installs packages only; no models, no keys.
set -euo pipefail

if [ -n "${GROQ_API_KEY:-}" ] || [ -n "${LIVECUE_GROQ_API_KEY:-}" ]; then
  echo "[cloud_setup] Groq key found in the environment. Remove it from the cloud settings." >&2
  exit 2
fi

cd "$(dirname "$0")/.."

# Qt offscreen needs these system libraries. Tests that need Qt fail without them.
if [ "$(id -u)" = "0" ] && command -v apt-get >/dev/null 2>&1; then
  apt-get update -qq && apt-get install -y -qq libegl1 libgl1 libxkbcommon0 libdbus-1-3 libglib2.0-0 libportaudio2 \
    || echo "[cloud_setup] system libraries not installed; Qt and audio tests may fail." >&2
fi

if command -v python3.14 >/dev/null 2>&1; then
  python3.14 -m venv .venv-cloud
elif command -v uv >/dev/null 2>&1; then
  uv venv --python 3.14 --seed .venv-cloud
else
  echo "[cloud_setup] Python 3.14 is required. Install python3.14 or uv." >&2
  exit 3
fi

.venv-cloud/bin/python -m pip install --quiet -r requirements/cloud-linux.txt
.venv-cloud/bin/python -V
echo "[cloud_setup] ready. Run scripts/cloud_test.sh"
