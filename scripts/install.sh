#!/usr/bin/env bash
# Install step for the Kiro Crew 'virtual-product-animator' app.
set -euo pipefail
APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_DIR="${HOME}/.kiro/crew/apps/virtual-product-animator/data"
PYTHON="${PYTHON:-python3}"
# The data dir holds the Teams sign-in: owner-only.
mkdir -p "${DATA_DIR}/staging"
chmod 700 "${DATA_DIR}"
REQS="${APP_ROOT}/backend/vendor/requirements-teams-auth.txt"
if [ -f "${REQS}" ]; then
    "${PYTHON}" -m pip install -q -r "${REQS}" || echo "warning: Teams auth dependencies not installed" >&2
fi
echo "virtual-product-animator installed; data dir: ${DATA_DIR}"
