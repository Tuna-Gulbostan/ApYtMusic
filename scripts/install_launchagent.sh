#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_PYTHON="${PROJECT_DIR}/.venv/bin/python"

if [[ ! -x "${VENV_PYTHON}" ]]; then
  echo "Error: Virtual environment Python not found at ${VENV_PYTHON}" >&2
  echo "Create the venv and install ApYtMusic first (see README.md)." >&2
  exit 1
fi

exec "${VENV_PYTHON}" -m apyt_music.launchagent install
