#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

echo "============================================================"
echo "  CDT-SketchUp: On-Demand Service Launcher (PC 171)"
echo "============================================================"

# Locate Python
PYTHON_BIN=""
if [ -f "${REPO_ROOT}/.venv/Scripts/python.exe" ]; then
    PYTHON_BIN="${REPO_ROOT}/.venv/Scripts/python.exe"
elif [ -f "${REPO_ROOT}/.venv/bin/python" ]; then
    PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
elif [ -f "${REPO_ROOT}/venv/Scripts/python.exe" ]; then
    PYTHON_BIN="${REPO_ROOT}/venv/Scripts/python.exe"
elif command -v python3 &>/dev/null; then
    PYTHON_BIN="python3"
elif command -v python &>/dev/null; then
    PYTHON_BIN="python"
else
    echo "[ERROR] Python not found. Please setup .venv."
    exit 1
fi

PORT="${1:-8814}"
TRANSPORT="${2:-http}"

echo "[INFO] Python:    ${PYTHON_BIN}"
echo "[INFO] Transport: ${TRANSPORT}"
echo "[INFO] Port:      ${PORT}"
echo "[INFO] Note:       Ensure SketchUp 2024 is running with Ruby extension (port 19876)."
echo "------------------------------------------------------------"
echo "Starting CDT-SketchUp service on PC 171..."

if [ "${TRANSPORT}" = "stdio" ]; then
    exec "${PYTHON_BIN}" -m cdt_sketchup.server --transport stdio
else
    exec "${PYTHON_BIN}" -m cdt_sketchup.server --transport http --host 127.0.0.1 --port "${PORT}"
fi
