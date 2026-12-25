#!/usr/bin/env bash
# Idempotent pure-skill bootstrap for Omni-UI-Pilot (macOS / Linux).
# Installs minimal Python dependencies into `<SKILL_DIR>/.venv` and runs `doctor`.
# Does NOT build or require `/Applications/OmniPilot.app` unless `--with-desktop-app` is passed!
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${SKILL_DIR}/.venv"
WITH_APP="0"
WITH_WEB="0"

for arg in "$@"; do
  case "$arg" in
    --with-desktop-app|--with-app) WITH_APP="1" ;;
    --with-web) WITH_WEB="1" ;;
  esac
done

PY_SYS=""
for cand in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 || true)" /usr/bin/python3; do
  if [[ -n "$cand" && -x "$cand" ]]; then
    PY_SYS="$cand"
    break
  fi
done
if [[ -z "$PY_SYS" ]]; then
  echo '{"ok":false,"error":"PYTHON3_NOT_FOUND","hint":"Install Python 3.9+ first (e.g. brew install python)"}'
  exit 1
fi

ensure_runtime() {
  local directory="$1" py="$1/bin/python3"
  if [[ ! -x "${py}" ]]; then
    "${PY_SYS}" -m venv "${directory}"
  fi
  if ! "${py}" -c "import PIL" >/dev/null 2>&1 || { [[ "$(uname -s)" == "Darwin" ]] && ! "${py}" -c "import Quartz, ApplicationServices, Vision" >/dev/null 2>&1; }; then
    "${py}" -m pip install --require-virtualenv --disable-pip-version-check -q -r "${SKILL_DIR}/requirements.txt"
  fi
  if [[ "${WITH_WEB}" == "1" ]] && ! "${py}" -c "import playwright" >/dev/null 2>&1; then
    "${py}" -m pip install --require-virtualenv --disable-pip-version-check -q "playwright>=1.45.0"
  fi
}

ensure_runtime "${VENV_DIR}"
VENV_PY="${VENV_DIR}/bin/python3"
if [[ "${WITH_WEB}" == "1" ]]; then
  "${VENV_PY}" -m playwright install chromium
fi

if [[ "${WITH_APP}" == "1" && "$(uname -s)" == "Darwin" ]]; then
  # The packaged app cannot locate the checkout's .venv once copied to /Applications.
  # Keep the desktop interpreter usable even if the extracted archive is moved.
  ensure_runtime "${HOME}/.local/share/omni-ui-pilot/venv"
  bash "${SKILL_DIR}/scripts/build_macos_app.sh"
fi

echo "OMNI_VENV_PYTHON=${VENV_PY}"
"${VENV_PY}" -B "${SKILL_DIR}/scripts/workbench.py" --platform auto doctor
