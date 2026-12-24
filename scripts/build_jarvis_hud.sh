#!/usr/bin/env bash
# Build standalone frameless 3D J.A.R.V.I.S. Magnetic Core HUD binary for macOS.
# Produces a ~45 KB native Cocoa+WebKit binary requiring ZERO macOS TCC permissions
# and NEVER touching /Applications/OmniPilot.app or OmniPilotVoice.app signatures.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC_FILE="$ROOT_DIR/desktop/macos/OmniJarvisHUD.m"
OUT_DIR="${OMNI_JARVIS_BIN_DIR:-$HOME/.local/share/omni-ui-pilot/bin}"
OUT_BIN="$OUT_DIR/OmniJarvisHUD"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "OmniJarvisHUD is macOS-only; skipping on $(uname -s)."
  exit 0
fi

if [[ ! -f "$SRC_FILE" ]]; then
  echo "ERROR: missing source file: $SRC_FILE" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
clang -O2 -Wall -Wextra -fobjc-arc \
  -framework Cocoa -framework QuartzCore -framework WebKit -framework Carbon \
  "$SRC_FILE" -o "$OUT_BIN"
chmod +x "$OUT_BIN"

# Also mirror jarvis_orb.html to hot runtime UI dir so OmniJarvisHUD loads it immediately
UI_DIR="$HOME/.local/share/omni-ui-pilot/ui"
if [[ -f "$ROOT_DIR/desktop/macos/ui/jarvis_orb.html" ]]; then
  mkdir -p "$UI_DIR"
  cp "$ROOT_DIR/desktop/macos/ui/jarvis_orb.html" "$UI_DIR/jarvis_orb.html"
fi

SZ=$(ls -lh "$OUT_BIN" | awk '{print $5}')
echo "Built OmniJarvisHUD -> $OUT_BIN ($SZ, zero TCC permissions required)"
