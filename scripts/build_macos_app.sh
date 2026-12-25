#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${ROOT_DIR}/desktop/macos/OmniPilotBar.m"
UI_DIR="${ROOT_DIR}/desktop/macos/ui"
SCRIPTS_SRC="${ROOT_DIR}/scripts"
APP_VERSION="$(cd "${SCRIPTS_SRC}" && python3 -B -c 'from version import OMNI_VERSION; print(OMNI_VERSION)')"
[[ "$APP_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Invalid application version" >&2; exit 1; }
APP_BUILD="${APP_VERSION//./}"
DIST_APP_DIR="${ROOT_DIR}/dist/OmniPilot.app"
LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"

# CRITICAL macOS TCC Rule:
# Running an Accessibility/ScreenCapture app from inside `~/Desktop`, `~/Documents`, or `~/Downloads`
# causes macOS HIServices / AXServer / SecStaticCode verification to hit Desktop-folder TCC EPERM,
# making `AXIsProcessTrusted()` return FALSE even when the switch in System Settings is ON!
# Therefore on local macOS machines (outside CI) we install directly to `/Applications/OmniPilot.app`
# and embed `scripts/` inside `Contents/Resources/scripts/` so zero `~/Desktop` access occurs at runtime.
if [[ "${CI:-}" == "true" ]] || [[ "${1:-}" == "--dist-only" ]] || [[ ! -w "/Applications" ]]; then
  APP_DIR="${DIST_APP_DIR}"
  INSTALL_TO_APPLICATIONS="0"
else
  APP_DIR="/Applications/OmniPilot.app"
  INSTALL_TO_APPLICATIONS="1"
fi
BIN_DIR="${APP_DIR}/Contents/MacOS"
RES_DIR="${APP_DIR}/Contents/Resources"
RES_UI="${RES_DIR}/ui"
RES_SCRIPTS="${RES_DIR}/scripts"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "OmniPilot.app build requires macOS with Apple Clang (Command Line Tools)." >&2
  exit 1
fi

if [[ "${INSTALL_TO_APPLICATIONS}" == "1" ]] && [[ -d "${DIST_APP_DIR}" ]]; then
  if [[ -x "${LSREG}" ]]; then
    "${LSREG}" -u "${DIST_APP_DIR}" >/dev/null 2>&1 || true
  fi
  rm -rf "${DIST_APP_DIR}"
fi

rm -rf "${APP_DIR}"
mkdir -p "${BIN_DIR}" "${RES_UI}" "${RES_SCRIPTS}"
cp -R "${UI_DIR}/." "${RES_UI}/"
rsync -a --exclude '__pycache__' --exclude '*.pyc' "${SCRIPTS_SRC}/" "${RES_SCRIPTS}/"
if [[ "${INSTALL_TO_APPLICATIONS}" == "1" ]]; then
  mkdir -p "${HOME}/.local/share/omni-ui-pilot/ui"
  cp -R "${UI_DIR}/." "${HOME}/.local/share/omni-ui-pilot/ui/"
fi

# Build native macOS AppIcon.icns (zero-dependency `sips` + `iconutil` from committed 1024x1024 asset)
ICON_SRC="${ROOT_DIR}/desktop/macos/assets/AppIcon.png"
ICONSET_DIR="$(mktemp -d)/AppIcon.iconset"
mkdir -p "${ICONSET_DIR}"
if [[ -f "${ICON_SRC}" ]] && command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
  for base in 16 32 128 256 512; do
    double=$((base * 2))
    sips -z "${base}" "${base}" "${ICON_SRC}" --out "${ICONSET_DIR}/icon_${base}x${base}.png" >/dev/null
    sips -z "${double}" "${double}" "${ICON_SRC}" --out "${ICONSET_DIR}/icon_${base}x${base}@2x.png" >/dev/null
  done
  iconutil -c icns "${ICONSET_DIR}" -o "${RES_DIR}/AppIcon.icns"
  cp -f "${ICON_SRC}" "${RES_DIR}/AppIcon.png"
else
  PY_BIN="$(command -v python3 || echo /usr/bin/python3)"
  "${PY_BIN}" - "${ICONSET_DIR}" << 'PYEOF' || true
import sys
from pathlib import Path
try:
    from PIL import Image, ImageDraw
except Exception:
    sys.exit(0)
out_dir = Path(sys.argv[1])
def render_icon(sz: int) -> Image.Image:
    im = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    pad = max(2, int(sz * 0.08))
    rad = max(4, int(sz * 0.22))
    d.rounded_rectangle([pad, pad, sz - pad, sz - pad], radius=rad, fill=(13, 19, 30, 255), outline=(45, 70, 92, 255), width=max(1, sz // 48))
    cx, cy = sz / 2.0, sz / 2.0
    r_outer, r_inner, sw = sz * 0.27, sz * 0.10, max(2, int(sz * 0.048))
    d.ellipse([cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer], outline=(16, 185, 129, 255), width=sw)
    d.ellipse([cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner], fill=(52, 211, 153, 255))
    return im
for base in (16, 32, 128, 256, 512):
    render_icon(base).save(out_dir / f"icon_{base}x{base}.png", format="PNG")
    render_icon(base * 2).save(out_dir / f"icon_{base}x{base}@2x.png", format="PNG")
PYEOF
  if [[ -f "${ICONSET_DIR}/icon_512x512.png" ]] && command -v iconutil >/dev/null 2>&1; then
    iconutil -c icns "${ICONSET_DIR}" -o "${RES_DIR}/AppIcon.icns" || true
  fi
fi
rm -rf "$(dirname "${ICONSET_DIR}")"

cat > "${APP_DIR}/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleExecutable</key>
  <string>OmniPilot</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>com.omnipilot.desktop</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>OmniPilot</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${APP_VERSION}</string>
  <key>CFBundleVersion</key>
  <string>${APP_BUILD}</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAccessibilityUsageDescription</key>
  <string>OmniPilot 需要辅助功能权限读取控件树并执行后台无感点击与输入。</string>
  <key>NSScreenCaptureUsageDescription</key>
  <string>OmniPilot 需要屏幕录制权限进行纯内存画面观测与视觉定位（零落盘）。</string>
  <key>NSMicrophoneUsageDescription</key>
  <string>OmniPilot 需要使用麦克风进行本机端侧语音唤醒与中途纠偏。</string>
  <key>NSSpeechRecognitionUsageDescription</key>
  <string>OmniPilot 需要使用 Apple 端侧语音识别解析语音指令与急停口令。</string>
</dict>
</plist>
EOF

clang -O2 -fobjc-arc -framework ApplicationServices -framework Cocoa -framework CoreGraphics -framework ImageIO -framework Security -framework WebKit -weak_framework ScreenCaptureKit "${SRC}" -o "${BIN_DIR}/OmniPilot"
chmod +x "${BIN_DIR}/OmniPilot"

# CRITICAL macOS Sequoia Architecture Rule:
# `tccd system` (which governs Accessibility & Screen Recording) runs as `root` (UID 0) and ONLY reads
# System/Admin Trust Settings (`security dump-trust-settings -d` / `/Library/Keychains/System.keychain`).
# A self-signed cert trusted ONLY in user `login.keychain-db` passes `find-identity -v` for UID 501
# yet is REJECTED by `root` `tccd system`! Therefore ONLY auto-use `OmniPilot Local Dev` when `-d` Admin Trust has it;
# otherwise use clean ad-hoc signing (`-`), which `root` `tccd system` natively accepts by CDHash!
SIGN_ID="${OMNI_CODESIGN_IDENTITY:-}"
if [[ -z "${SIGN_ID}" ]]; then
  DEFAULT_CERT="OmniPilot Local Dev"
  if security find-identity -v -p codesigning "${HOME}/Library/Keychains/login.keychain-db" 2>/dev/null | grep -Fq "\"${DEFAULT_CERT}\"" \
     && security dump-trust-settings -d 2>/dev/null | grep -Fq "${DEFAULT_CERT}"; then
    SIGN_ID="${DEFAULT_CERT}"
  fi
fi

xattr -cr "${APP_DIR}" >/dev/null 2>&1 || true
if [[ -n "${SIGN_ID}" ]]; then
  codesign --force --sign "${SIGN_ID}" "${APP_DIR}"
  SIGN_MODE="system-trusted persistent certificate '${SIGN_ID}'"
else
  codesign --force --sign - "${APP_DIR}" >/dev/null 2>&1 || true
  SIGN_MODE="ad-hoc (installed outside ~/Desktop; run 'bash scripts/setup_local_codesign.sh --trust' for System Admin Trust)"
fi
if [[ "${INSTALL_TO_APPLICATIONS}" == "1" && -x "${LSREG}" ]]; then
  "${LSREG}" -f "${APP_DIR}" >/dev/null 2>&1 || true
fi
if [[ "${INSTALL_TO_APPLICATIONS}" == "1" ]] && [[ -f "${ROOT_DIR}/scripts/build_jarvis_hud.sh" ]]; then
  bash "${ROOT_DIR}/scripts/build_jarvis_hud.sh"
fi
echo "Built native Liquid-Glass macOS app bundle: ${APP_DIR} ($(du -sh "${APP_DIR}" | awk '{print $1}'), binary $(stat -f%z "${BIN_DIR}/OmniPilot") bytes, signed: ${SIGN_MODE})"
