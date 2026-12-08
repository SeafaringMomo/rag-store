#!/usr/bin/env bash
# Build the standalone rag-mcp wheel.
#
# The wheel ships the two storage services, the gateway that fronts them and the
# /v1 REST surface. It is built from the repository root so the package set stays
# explicit and nothing from an application leaks in.
#
# Usage: scripts/build_rag_mcp_wheel.sh [output-dir]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# The repo's own venv, or whatever Python the caller points at. This package is
# deployed on its own, so it must not reach into an application's environment.
PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
OUT="${1:-$ROOT/dist}"

if [ ! -x "$PYTHON" ]; then
  echo "python not found: $PYTHON" >&2
  echo "create a venv here (uv venv) or pass PYTHON=/path/to/python" >&2
  exit 1
fi

# setuptools is the backend; the build runs without isolation so it needs no
# network access.
if ! "$PYTHON" -c "import setuptools" >/dev/null 2>&1; then
  echo "setuptools is missing from $PYTHON; install it with:" >&2
  echo "  uv pip install --python $PYTHON setuptools" >&2
  exit 1
fi

mkdir -p "$OUT"

"$PYTHON" - "$ROOT" "$OUT" <<'PY'
import os
import sys

root_dir, out_dir = sys.argv[1], sys.argv[2]

site = os.path.join(os.path.dirname(os.path.dirname(sys.executable)),
                    "lib", f"python{sys.version_info.major}.{sys.version_info.minor}",
                    "site-packages")
if os.path.isdir(site) and site not in sys.path:
    sys.path.insert(0, site)

from setuptools import build_meta  # noqa: E402

os.chdir(root_dir)
name = build_meta.build_wheel(os.path.abspath(out_dir))
print(name)
PY

echo "wheel written to $OUT"
