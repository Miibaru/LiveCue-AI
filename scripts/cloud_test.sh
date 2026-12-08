#!/usr/bin/env bash
# Run the Python tests in the cloud environment. Usage: scripts/cloud_test.sh ["test_groq*"]
set -uo pipefail

if [ -n "${GROQ_API_KEY:-}" ] || [ -n "${LIVECUE_GROQ_API_KEY:-}" ]; then
  echo "[cloud_test] Groq key found in the environment. Remove it from the cloud settings." >&2
  exit 2
fi

cd "$(dirname "$0")/.."
# Tests create temporary folders under .work (git-ignored), so it must exist first.
mkdir -p .work
# The product runs on Windows only. Test-only Linux substitution (tests/cloud_support):
# POSIX paths for the material file import checks. The bundled NanumGothic needs no hook.
QT_QPA_PLATFORM=offscreen LIVECUE_CLOUD_TEST_POSIX_PATHS=1 PYTHONPATH="tests/cloud_support:.:tests:scripts" \
  .venv-cloud/bin/python -B -X utf8 -m unittest discover -s tests -p "${1:-test_*.py}"
