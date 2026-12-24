#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cross-OS Click-Through On-Screen HUD Overlay (Skydive-style Aim Ring & Real-Time Teaching Callout).

Zero external GUI framework bloat, 0% idle CPU (ephemeral process/window destroyed immediately after display):
  - macOS: spawns a lightweight short-lived PyObjC `AppKit.NSWindow` (`NSWindowStyleMaskBorderless`,
    `setOpaque_(False)`, `setIgnoresMouseEvents_(True)`, `NSFloatingWindowLevel`) drawing a crisp glowing
    target ring + step callout pill at exact logical coordinates `(lx, ly)` (auto-converts top-left
    Quartz coords to bottom-left Cocoa screen coords!).
  - Windows: runs a short-lived Session-1 WinForms borderless click-through layered form
    (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST`) with `TransparencyKey` drawing the target ring.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any, Optional

MAC_HUD_SUBPROCESS_CODE = r"""
import sys
import AppKit
import Foundation

lx, ly, radius, duration_ms, label, mode = (
    float(sys.argv[1]),
    float(sys.argv[2]),
    float(sys.argv[3]),
    int(sys.argv[4]),
    sys.argv[5],
    sys.argv[6],
)

app = AppKit.NSApplication.sharedApplication()
app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

# Convert Quartz top-left logical coordinates to Cocoa bottom-left primary screen coordinates
screens = AppKit.NSScreen.screens()
primary_h = float(screens[0].frame().size.height) if screens else 1080.0
cocoa_y = primary_h - ly

pad = radius + 46.0
win_w = max(240.0, pad * 2.0 + 140.0)
win_h = pad * 2.0 + 36.0
rect = Foundation.NSMakeRect(lx - pad, cocoa_y - pad, win_w, win_h)

win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
    rect,
    AppKit.NSWindowStyleMaskBorderless,
    AppKit.NSBackingStoreBuffered,
    False,
)
win.setOpaque_(False)
win.setBackgroundColor_(AppKit.NSColor.clearColor())
win.setLevel_(AppKit.NSFloatingWindowLevel + 2)
win.setIgnoresMouseEvents_(True)
win.setHasShadow_(False)


class HudRingView(AppKit.NSView):
    def drawRect_(self, dirty_rect):
        # Outer soft halo
        if mode == "teach":
            halo_col = AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.36, 0.18, 0.28)
            core_col = AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.26, 0.15, 0.96)
        else:
            halo_col = AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.06, 0.78, 0.96, 0.26)
            core_col = AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.04, 0.84, 0.65, 0.96)

        cx, cy = pad, pad
        outer = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
            Foundation.NSMakeRect(cx - radius - 5, cy - radius - 5, (radius + 5) * 2, (radius + 5) * 2)
        )
        halo_col.setStroke()
        outer.setLineWidth_(6.0)
        outer.stroke()

        ring = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
            Foundation.NSMakeRect(cx - radius, cy - radius, radius * 2, radius * 2)
        )
        core_col.setStroke()
        ring.setLineWidth_(3.0)
        ring.stroke()

        dot = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
            Foundation.NSMakeRect(cx - 3.5, cy - 3.5, 7.0, 7.0)
        )
        core_col.setFill()
        dot.fill()

        if label:
            pill_rect = Foundation.NSMakeRect(cx + radius + 8, cy - 13, min(200.0, len(label) * 13.0 + 22.0), 26.0)
            pill = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(pill_rect, 8.0, 8.0)
            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.08, 0.10, 0.14, 0.88).setFill()
            pill.fill()
            core_col.setStroke()
            pill.setLineWidth_(1.5)
            pill.stroke()

            attrs = {
                AppKit.NSFontAttributeName: AppKit.NSFont.boldSystemFontOfSize_(12.0),
                AppKit.NSForegroundColorAttributeName: AppKit.NSColor.whiteColor(),
            }
            ns_str = Foundation.NSString.stringWithString_(label[:22])
            ns_str.drawAtPoint_withAttributes_(Foundation.NSMakePoint(cx + radius + 17, cy - 7), attrs)


view = HudRingView.alloc().initWithFrame_(Foundation.NSMakeRect(0, 0, win_w, win_h))
win.setContentView_(view)
win.orderFrontRegardless()

Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
    max(0.12, duration_ms / 1000.0),
    app,
    "terminate:",
    None,
    False,
)
app.run()
"""


def show_hud_ring(
    driver: Any,
    lx: float,
    ly: float,
    label: str = "",
    duration_ms: int = 240,
    radius: float = 22.0,
    mode: str = "aim",
    blocking: bool = False,
) -> bool:
    """Display a click-through visual target ring on macOS or Windows desktop."""
    plat = getattr(driver, "platform_name", "")
    clean_label = (label or "").replace("\n", " ").strip()[:24]

    if plat == "macos":
        cmd = [
            sys.executable, "-c", MAC_HUD_SUBPROCESS_CODE,
            str(round(lx, 1)), str(round(ly, 1)), str(round(radius, 1)),
            str(int(duration_ms)), clean_label, mode,
        ]
        try:
            if blocking:
                subprocess.run(cmd, capture_output=True, timeout=max(2.0, duration_ms / 1000.0 + 2.0), check=False)
            else:
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            return False

    if plat == "tabbit" and hasattr(driver, "show_dom_hud_ring"):
        try:
            return bool(
                driver.show_dom_hud_ring(
                    lx=lx,
                    ly=ly,
                    label=clean_label,
                    duration_ms=duration_ms,
                    radius=radius,
                    mode=mode,
                    blocking=blocking,
                )
            )
        except Exception:
            return False

    if plat == "windows" and hasattr(driver, "_run_ps_in_interactive_session"):
        import base64 as _b64
        lbl_b64 = _b64.b64encode(clean_label.encode("utf-8")).decode("ascii")
        teach_str = "$true" if mode == "teach" else "$false"
        ps = f"""
$lbl = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{lbl_b64}'))
[OmniWinNative]::ShowClickThroughRing({int(round(lx))}, {int(round(ly))}, {int(round(radius))}, {max(120, int(duration_ms))}, $lbl, {teach_str})
@{{ ok = $true }}
"""
        try:
            res = driver._run_ps_in_interactive_session(ps)
            return bool(res.get("ok"))
        except Exception:
            return False

    if plat == "linux" and hasattr(driver, "_exec"):
        col = "#ff5232" if mode == "teach" else "#0ad6a6"
        tk_py = (
            "import tkinter as tk; r = tk.Tk(); r.overrideredirect(True); "
            "r.attributes('-topmost', True); "
            f"pad={int(round(radius))+8}; sz=pad*2; "
            f"r.geometry(f'{{sz}}x{{sz}}+{max(0, int(round(lx - radius - 8)))}+{max(0, int(round(ly - radius - 8)))}'); "
            "c = tk.Canvas(r, width=sz, height=sz, bg='black', highlightthickness=0); c.pack(); "
            f"c.create_oval(6, 6, sz-6, sz-6, outline='{col}', width=3); "
            "r.wm_attributes('-alpha', 0.72); "
            f"r.after({max(120, int(duration_ms))}, r.destroy); r.mainloop()"
        )
        try:
            proc = driver._exec(["python3", "-c", tk_py], timeout=max(3.0, duration_ms / 1000.0 + 2.0))
            return proc.returncode == 0
        except Exception:
            return False

    return False
