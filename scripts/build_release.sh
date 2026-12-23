#!/usr/bin/env bash
set -euo pipefail

# Build a 100% standalone, portable macOS ApYtMusic.app bundle (and .zip archive)
# suitable for GitHub Releases — bundles Python + all dependencies internally so
# other users can download, unzip, move to /Applications, and run without installing Python.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_PYTHON="${PROJECT_DIR}/.venv/bin/python"
PYINSTALLER="${PROJECT_DIR}/.venv/bin/pyinstaller"

if [[ ! -x "${VENV_PYTHON}" ]]; then
  VENV_PYTHON="$(command -v python3)"
fi
if [[ ! -x "${PYINSTALLER}" ]]; then
  PYINSTALLER="$(command -v pyinstaller || true)"
fi
if [[ -z "${PYINSTALLER}" || ! -x "${PYINSTALLER}" ]]; then
  echo "Error: PyInstaller not found. Install it with: pip install -e '.[release]'" >&2
  exit 1
fi

APP_NAME="ApYtMusic"
BUNDLE_ID="com.apytmusic.app"
ARCH="$(uname -m)"
VERSION="$("${VENV_PYTHON}" -c 'import tomllib, pathlib; print(tomllib.loads(pathlib.Path("'"${PROJECT_DIR}"'/pyproject.toml").read_text())["project"]["version"])')"

DIST_DIR="${PROJECT_DIR}/dist"
RELEASE_STAGE="$(mktemp -d /tmp/apytmusic_release.XXXXXX)"
trap 'rm -rf "${RELEASE_STAGE}"' EXIT

mkdir -p "${DIST_DIR}"

# Copy project sources into neutral /tmp staging dir so apyt_music .pyc files never embed local user paths
cp -R "${PROJECT_DIR}/src" "${RELEASE_STAGE}/src"
cp "${PROJECT_DIR}/scripts/app_entry.py" "${RELEASE_STAGE}/app_entry.py"
cp "${PROJECT_DIR}/scripts/generate_icon.py" "${RELEASE_STAGE}/generate_icon.py"

# 1. Generate multi-resolution ApYtMusic.icns
ICON_PATH="${RELEASE_STAGE}/${APP_NAME}.icns"
"${VENV_PYTHON}" "${RELEASE_STAGE}/generate_icon.py" "${ICON_PATH}"

# 2. Build standalone .app bundle with PyInstaller (--onedir --windowed)
OUT_DIST="${RELEASE_STAGE}/dist"
OUT_WORK="${RELEASE_STAGE}/build"
OUT_SPEC="${RELEASE_STAGE}/spec"

"${PYINSTALLER}" \
  --noconfirm \
  --clean \
  --onedir \
  --windowed \
  --name "${APP_NAME}" \
  --icon "${ICON_PATH}" \
  --osx-bundle-identifier "${BUNDLE_ID}" \
  --paths "${RELEASE_STAGE}/src" \
  --distpath "${OUT_DIST}" \
  --workpath "${OUT_WORK}" \
  --specpath "${OUT_SPEC}" \
  --collect-data ytmusicapi \
  --collect-data certifi \
  --hidden-import apyt_music.ui.popover \
  --hidden-import apyt_music.ui.main_view \
  --hidden-import apyt_music.ui.settings_view \
  --hidden-import apyt_music.ui.state \
  --hidden-import apyt_music.ui.widgets \
  --hidden-import PyObjCTools.AppHelper \
  --hidden-import AppKit \
  --hidden-import Foundation \
  --hidden-import objc \
  --hidden-import requests \
  --hidden-import ytmusicapi \
  --exclude-module tkinter \
  --exclude-module pytest \
  --exclude-module _pytest \
  --exclude-module pydoc \
  --exclude-module doctest \
  --exclude-module unittest \
  "${RELEASE_STAGE}/app_entry.py"

APP_BUNDLE="${OUT_DIST}/${APP_NAME}.app"
CONTENTS_DIR="${APP_BUNDLE}/Contents"
RESOURCES_DIR="${CONTENTS_DIR}/Resources"
INFO_PLIST="${CONTENTS_DIR}/Info.plist"

# 3. Patch Info.plist for menu-bar accessory behavior (LSUIElement=true) & permissions
"${VENV_PYTHON}" - "${INFO_PLIST}" "${APP_NAME}" "${BUNDLE_ID}" "${VERSION}" <<'PY'
import plistlib, sys
from pathlib import Path

plist_path = Path(sys.argv[1])
app_name, bundle_id, version = sys.argv[2], sys.argv[3], sys.argv[4]

with plist_path.open("rb") as f:
    data = plistlib.load(f)

data["CFBundleName"] = app_name
data["CFBundleDisplayName"] = app_name
data["CFBundleIdentifier"] = bundle_id
data["CFBundleVersion"] = version
data["CFBundleShortVersionString"] = version
data["CFBundleIconFile"] = app_name
data["LSMinimumSystemVersion"] = "13.0"
data["LSUIElement"] = True
data["NSHighResolutionCapable"] = True
data["NSAppleEventsUsageDescription"] = (
    "ApYtMusic controls Music.app to start your personalized YouTube Music radio "
    "playlist with Lossless audio and AutoMix."
)

with plist_path.open("wb") as f:
    plistlib.dump(data, f, fmt=plistlib.FMT_XML, sort_keys=False)
PY

/usr/bin/plutil -lint "${INFO_PLIST}" >/dev/null

# 4. Include MIT LICENSE and THIRD_PARTY_LICENSES.txt inside Contents/Resources
for doc in LICENSE THIRD_PARTY_LICENSES.txt; do
  if [[ -f "${PROJECT_DIR}/${doc}" ]]; then
    cp "${PROJECT_DIR}/${doc}" "${RESOURCES_DIR}/${doc}"
  fi
done

# 5. Re-sign the complete bundle cleanly and verify
SIGN_IDENTITY="${APYT_CODESIGN_IDENTITY:--}"
/usr/bin/codesign --force --deep --sign "${SIGN_IDENTITY}" --identifier "${BUNDLE_ID}" "${APP_BUNDLE}"
/usr/bin/codesign --verify --deep --strict "${APP_BUNDLE}"

# 6. Copy standalone .app and create GitHub Release .zip archive
STANDALONE_APP="${DIST_DIR}/${APP_NAME}-Standalone.app"
ZIP_PATH="${DIST_DIR}/${APP_NAME}-v${VERSION}-macos-${ARCH}.zip"

rm -rf "${STANDALONE_APP}" "${ZIP_PATH}"
/usr/bin/ditto "${APP_BUNDLE}" "${STANDALONE_APP}"
/usr/bin/ditto -c -k --sequesterRsrc --keepParent "${APP_BUNDLE}" "${ZIP_PATH}"

echo "Built standalone app: ${STANDALONE_APP}"
echo "Built release zip:    ${ZIP_PATH} ($(du -h "${ZIP_PATH}" | awk '{print $1}'))"
