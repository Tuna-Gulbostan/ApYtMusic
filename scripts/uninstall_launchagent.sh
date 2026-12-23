#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_PYTHON="${PROJECT_DIR}/.venv/bin/python"

if [[ ! -x "${VENV_PYTHON}" ]]; then
  LABEL="com.apytmusic.agent"
  PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"
  launchctl bootout "gui/$(id -u)" "${PLIST_PATH}" 2>/dev/null || true
  rm -f "${PLIST_PATH}"
  echo "Removed LaunchAgent: ${PLIST_PATH}"
  exit 0
fi

exec "${VENV_PYTHON}" -m apyt_music.launchagent uninstall
