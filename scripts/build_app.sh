#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_PYTHON="${PROJECT_DIR}/.venv/bin/python"

INSTALL_TO_APPLICATIONS=0
for arg in "$@"; do
  case "${arg}" in
    --install)
      INSTALL_TO_APPLICATIONS=1
      ;;
    *)
      echo "Usage: $0 [--install]" >&2
      exit 1
      ;;
  esac
done

if [[ ! -x "${VENV_PYTHON}" ]]; then
  echo "Error: Virtual environment Python not found at ${VENV_PYTHON}" >&2
  exit 1
fi

APP_NAME="ApYtMusic"
BUNDLE_ID="com.apytmusic.app"
VERSION="$("${VENV_PYTHON}" -c 'import tomllib, pathlib; print(tomllib.loads(pathlib.Path("pyproject.toml").read_text())["project"]["version"])')"

DIST_DIR="${PROJECT_DIR}/dist"
APP_BUNDLE="${DIST_DIR}/${APP_NAME}.app"
CONTENTS_DIR="${APP_BUNDLE}/Contents"
MACOS_DIR="${CONTENTS_DIR}/MacOS"
RESOURCES_DIR="${CONTENTS_DIR}/Resources"

rm -rf "${APP_BUNDLE}"
mkdir -p "${MACOS_DIR}" "${RESOURCES_DIR}"

# 1. Generate multi-resolution ApYtMusic.icns via native AppKit/CoreGraphics
"${VENV_PYTHON}" "${SCRIPT_DIR}/generate_icon.py" "${RESOURCES_DIR}/${APP_NAME}.icns"

# Include third-party license notices inside the app bundle resources if present
if [[ -f "${PROJECT_DIR}/THIRD_PARTY_LICENSES.txt" ]]; then
  cp "${PROJECT_DIR}/THIRD_PARTY_LICENSES.txt" "${RESOURCES_DIR}/THIRD_PARTY_LICENSES.txt"
fi

# 2. Write Contents/Info.plist (menu-bar accessory app, LSUIElement=true)
INFO_PLIST="${CONTENTS_DIR}/Info.plist"
cat > "${INFO_PLIST}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>${APP_NAME}</string>
    <key>CFBundleDisplayName</key>
    <string>${APP_NAME}</string>
    <key>CFBundleIdentifier</key>
    <string>${BUNDLE_ID}</string>
    <key>CFBundleVersion</key>
    <string>${VERSION}</string>
    <key>CFBundleShortVersionString</key>
    <string>${VERSION}</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleExecutable</key>
    <string>${APP_NAME}</string>
    <key>CFBundleIconFile</key>
    <string>${APP_NAME}</string>
    <key>LSMinimumSystemVersion</key>
    <string>13.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSAppleEventsUsageDescription</key>
    <string>ApYtMusic controls Music.app to start your personalized YouTube Music radio playlist with Lossless audio and AutoMix.</string>
</dict>
</plist>
EOF

/usr/bin/plutil -lint "${INFO_PLIST}" >/dev/null

# 3. Compile lightweight native Mach-O launcher embedding libpython IN-PROCESS (no execv!)
#    Why in-process? On macOS 26/27+, execv() increments pidversion and switches the executable
#    to Python.app, causing RunningBoard/MenuBarAgent to reject NSStatusItem XPC connections
#    ("process has mismatched pid version"). Embedding libpython keeps PID, pidversion,
#    bundle ID (com.apytmusic.app), MenuBarAgent status item, and Keychain identity 100% native.
PYTHON_INCLUDE="$("${VENV_PYTHON}" -c 'import sysconfig; print(sysconfig.get_path("include"))')"
PYTHON_FRAMEWORK_LIB="$("${VENV_PYTHON}" -c 'import pathlib, sysconfig; p = pathlib.Path(sysconfig.get_config_var("PYTHONFRAMEWORKPREFIX") or "") / (sysconfig.get_config_var("LDLIBRARY") or ""); print(p if p.exists() else "")')"
PYTHON_LIBDIR="$("${VENV_PYTHON}" -c 'import sysconfig; print(sysconfig.get_config_var("LIBDIR") or "")')"
PYTHON_LDVERSION="$("${VENV_PYTHON}" -c 'import sysconfig; print(sysconfig.get_config_var("LDVERSION") or sysconfig.get_config_var("py_version_short"))')"

LAUNCHER_SRC="$(mktemp -t apyt_launcher).c"
trap 'rm -f "${LAUNCHER_SRC}"' EXIT

cat > "${LAUNCHER_SRC}" <<'EOF'
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    const char *python_bin = getenv("APYT_PYTHON");
    if (!python_bin || python_bin[0] == '\0') {
        python_bin = DEFAULT_VENV_PYTHON;
    }
    if (chdir(DEFAULT_PROJECT_DIR) != 0) {
        /* Non-fatal: continue even if project dir moved */
    }
    setenv("PYTHONUNBUFFERED", "1", 1);

    PyStatus status;
    PyConfig config;
    PyConfig_InitPythonConfig(&config);

    /* Point Python at the .venv executable so pyvenv.cfg & site-packages load automatically */
    status = PyConfig_SetBytesString(&config, &config.executable, python_bin);
    if (PyStatus_Exception(status)) {
        PyConfig_Clear(&config);
        Py_ExitStatusException(status);
    }

    char **py_argv = calloc((size_t)argc + 4, sizeof(char *));
    if (!py_argv) {
        perror("calloc");
        PyConfig_Clear(&config);
        return 1;
    }
    int out = 0;
    py_argv[out++] = (char *)python_bin;
    py_argv[out++] = "-m";
    py_argv[out++] = "apyt_music.cli";
    for (int i = 1; i < argc; i++) {
        /* Finder / LaunchServices may pass legacy -psn_* process serial numbers */
        if (strncmp(argv[i], "-psn_", 5) == 0) {
            continue;
        }
        py_argv[out++] = argv[i];
    }
    py_argv[out] = NULL;

    config.parse_argv = 1;
    status = PyConfig_SetBytesArgv(&config, out, py_argv);
    free(py_argv);
    if (PyStatus_Exception(status)) {
        PyConfig_Clear(&config);
        Py_ExitStatusException(status);
    }

    status = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(status)) {
        Py_ExitStatusException(status);
    }

    return Py_RunMain();
}
EOF

if [[ -n "${PYTHON_FRAMEWORK_LIB}" && -f "${PYTHON_FRAMEWORK_LIB}" ]]; then
  /usr/bin/clang -O2 -Wall -Wextra \
    -I"${PYTHON_INCLUDE}" \
    -DDEFAULT_VENV_PYTHON="\"${VENV_PYTHON}\"" \
    -DDEFAULT_PROJECT_DIR="\"${PROJECT_DIR}\"" \
    -o "${MACOS_DIR}/${APP_NAME}" \
    "${LAUNCHER_SRC}" \
    "${PYTHON_FRAMEWORK_LIB}" \
    -framework CoreFoundation
else
  /usr/bin/clang -O2 -Wall -Wextra \
    -I"${PYTHON_INCLUDE}" \
    -L"${PYTHON_LIBDIR}" \
    -Wl,-rpath,"${PYTHON_LIBDIR}" \
    -DDEFAULT_VENV_PYTHON="\"${VENV_PYTHON}\"" \
    -DDEFAULT_PROJECT_DIR="\"${PROJECT_DIR}\"" \
    -o "${MACOS_DIR}/${APP_NAME}" \
    "${LAUNCHER_SRC}" \
    -l"python${PYTHON_LDVERSION}" \
    -framework CoreFoundation
fi

chmod 0755 "${MACOS_DIR}/${APP_NAME}"

# 4. Sign & strictly verify the .app bundle
SIGN_IDENTITY="${APYT_CODESIGN_IDENTITY:--}"
/usr/bin/codesign --force --deep --sign "${SIGN_IDENTITY}" --identifier "${BUNDLE_ID}" "${APP_BUNDLE}"
/usr/bin/codesign --verify --deep --strict "${APP_BUNDLE}"

echo "Built and verified signed app bundle: ${APP_BUNDLE}"

if [[ "${INSTALL_TO_APPLICATIONS}" -eq 1 ]]; then
  TARGET_APP="/Applications/${APP_NAME}.app"
  rm -rf "${TARGET_APP}"
  /usr/bin/ditto "${APP_BUNDLE}" "${TARGET_APP}"
  /usr/bin/codesign --verify --deep --strict "${TARGET_APP}"
  echo "Installed to: ${TARGET_APP}"
fi
