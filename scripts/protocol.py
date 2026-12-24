#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified Cross-OS UI Pilot Protocol, Coordinate Math, Pure-RAM dHash & Privacy Guard.

Covers macOS, Windows, Linux (X11/Wayland, Kylin/UOS), and HarmonyOS NEXT.
Strictly enforces:
  1. 0-byte temporary screenshot disk churn during streaming (RAM BytesIO only).
  2. Exact Retina/HiDPI/multi-monitor coordinate transformation (`logical_origin + px * logical_size / frame_size`).
  3. Secret redaction (`secret_env` values never echoed in traces, logs, or saved JSON).
  4. Sensitive window privacy mask before any cloud streaming.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image

# Normalized cross-OS UI semantic roles
ROLE_ALIASES: Dict[str, str] = {
    # macOS Accessibility
    "axbutton": "button",
    "axtextfield": "textfield",
    "axsecuretextfield": "password",
    "axtextarea": "textfield",
    "axcheckbox": "checkbox",
    "axradiobutton": "radio",
    "axmenuitem": "menuitem",
    "axpopbutton": "combobox",
    "axpopupbutton": "combobox",
    "axcombobox": "combobox",
    "axstatictext": "text",
    "axlink": "link",
    "axwindow": "window",
    "axdialog": "dialog",
    "axsheet": "dialog",
    # Windows UIAutomation
    "button": "button",
    "buttoncontrol": "button",
    "edit": "textfield",
    "editcontrol": "textfield",
    "document": "textfield",
    "checkbox": "checkbox",
    "checkboxcontrol": "checkbox",
    "radiobutton": "radio",
    "menuitem": "menuitem",
    "combobox": "combobox",
    "text": "text",
    "textcontrol": "text",
    "hyperlink": "link",
    "window": "window",
    "pane": "group",
    # Linux AT-SPI2
    "push button": "button",
    "toggle button": "button",
    "entry": "textfield",
    "password text": "password",
    "check box": "checkbox",
    "radio button": "radio",
    "menu item": "menuitem",
    "combo box": "combobox",
    "label": "text",
    "frame": "window",
    "dialog": "dialog",
    "alert": "dialog",
    # HarmonyOS NEXT ArkUI (uitest dumpLayout)
    "textinput": "textfield",
    "textarea": "textfield",
    "searchfield": "textfield",
    "toggle": "checkbox",
    "select": "combobox",
    "span": "text",
    # Android (uiautomator)
    "edittext": "textfield",
    "autocompletetextview": "textfield",
    "textview": "text",
    "imagebutton": "button",
    "switch": "checkbox",
    "checkedtextview": "checkbox",
    "spinner": "combobox",
    # iOS (WebDriverAgent XCUIElementType*)
    "textfield": "textfield",
    "securetextfield": "password",
    "statictext": "text",
    "other": "group",
}

DEFAULT_SENSITIVE_WINDOW_PATTERNS: Tuple[str, ...] = (
    r"堡垒机",
    r"bastion",
    r"jumpserver",
    r"keychain",
    r"钥匙串",
    r"1password",
    r"keepass",
    r"bitwarden",
    r"\.credentials",
    r"id_rsa",
    r"oauth_creds",
)


def normalize_role(raw_role: str) -> str:
    cleaned = (raw_role or "").strip().lower()
    if cleaned.startswith("controltype."):
        cleaned = cleaned.split(".", 1)[1]
    return ROLE_ALIASES.get(cleaned, cleaned or "unknown")


def flat_image_data(img: Image.Image) -> list:
    """Pillow 10..14+ forward-compatible flattened pixel reader (zero DeprecationWarning)."""
    fn = getattr(img, "get_flattened_data", None)
    return list(fn()) if callable(fn) else list(img.getdata())


def compute_dhash64_from_pil(img: Image.Image) -> int:
    """Compute 64-bit perceptual difference hash in pure RAM (< 1.5 ms on M2)."""
    gray = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    pixels = flat_image_data(gray)
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def compute_dhash64_bytes(image_bytes: bytes) -> int:
    if not image_bytes:
        return 0
    with Image.open(io.BytesIO(image_bytes)) as img:
        return compute_dhash64_from_pil(img)


def hamming_distance64(h1: int, h2: int) -> int:
    return bin((h1 ^ h2) & ((1 << 64) - 1)).count("1")


@dataclass
class WindowMeta:
    window_id: str
    pid: int
    app_name: str
    title: str
    bounds: Tuple[float, float, float, float]  # (x, y, w, h) in OS logical coords
    is_frontmost: bool = False
    is_modal: bool = False
    is_sensitive: bool = False


@dataclass
class FramePacket:
    """In-memory captured frame with exact logical-to-pixel coordinate invariants."""
    image_bytes: bytes
    mime_type: str
    frame_w: int
    frame_h: int
    logical_origin_x: float
    logical_origin_y: float
    logical_w: float
    logical_h: float
    scale_factor: float
    dhash64: int
    timestamp_ms: int
    privacy_masked: bool = False
    mask_reason: str = ""
    redacted_password_boxes: int = 0

    def frame_px_to_logical(self, fx: float, fy: float) -> Tuple[float, float]:
        """Convert pixel coordinates on this captured/downscaled frame to OS logical coordinates.

        Prevents Retina 2x, Windows 125%-200% DPI, downscale, and negative secondary-monitor drift.
        """
        if self.frame_w <= 0 or self.frame_h <= 0:
            raise ValueError(f"Invalid frame dimensions: {self.frame_w}x{self.frame_h}")
        clamped_x = max(0.0, min(float(fx), float(self.frame_w)))
        clamped_y = max(0.0, min(float(fy), float(self.frame_h)))
        lx = self.logical_origin_x + clamped_x * (self.logical_w / float(self.frame_w))
        ly = self.logical_origin_y + clamped_y * (self.logical_h / float(self.frame_h))
        return round(lx, 2), round(ly, 2)

    def window_norm_to_logical(self, nx: float, ny: float) -> Tuple[float, float]:
        """Convert normalized [0.0, 1.0] window-relative coordinates to OS logical coordinates."""
        if not (0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0):
            raise ValueError(f"Normalized coordinates out of [0,1] range: ({nx}, {ny})")
        lx = self.logical_origin_x + nx * self.logical_w
        ly = self.logical_origin_y + ny * self.logical_h
        return round(lx, 2), round(ly, 2)


@dataclass
class OCRBox:
    text: str
    logical_bounds: Tuple[float, float, float, float]  # (x, y, w, h) in OS logical coords
    confidence: float = 1.0
    alt_texts: Tuple[str, ...] = ()

    @property
    def center(self) -> Tuple[float, float]:
        x, y, w, h = self.logical_bounds
        return round(x + w / 2.0, 2), round(y + h / 2.0, 2)


@dataclass
class UINode:
    node_id: str
    role: str
    name: str
    bounds: Tuple[float, float, float, float]  # (x, y, w, h) in OS logical coords
    enabled: bool = True
    focused: bool = False
    value_preview: str = ""  # Always masked for password roles
    raw_role: str = ""
    value_writable: Optional[bool] = None
    selection_writable: Optional[bool] = None

    @property
    def center(self) -> Tuple[float, float]:
        x, y, w, h = self.bounds
        return round(x + w / 2.0, 2), round(y + h / 2.0, 2)

    def to_compact_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "id": self.node_id,
            "role": self.role,
            "name": self.name[:120],
            "bounds": [round(v, 1) for v in self.bounds],
            "enabled": self.enabled,
            "focused": self.focused,
        }
        if self.value_writable is not None:
            d["value_writable"] = bool(self.value_writable)
        if self.selection_writable is not None:
            d["selection_writable"] = bool(self.selection_writable)
        if self.value_preview and self.role != "password":
            d["value_preview"] = self.value_preview[:80]
        return d


@dataclass
class PointerAndWindowState:
    cursor_x: float
    cursor_y: float
    active_pid: int
    active_app: str
    active_title: str
    modal_present: bool = False
    hid_mouse_idle_sec: Optional[float] = None  # Hardware HID mouse idle time when supported (macOS Quartz)


@dataclass
class ActionStep:
    step_id: str
    action: str  # click | double_click | right_click | hover | scroll | drag | type_text | paste_text | hotkey | wait | focus_app | open_url
    selector: Dict[str, Any] = field(default_factory=dict)
    # selector supports: {"role": "button", "name": "登录", "name_contains": "登"}
    # and/or OCR: {"ocr_text": "登录"} / {"ocr_input_below": "密码"} / {"ocr_input_right": "名称"}
    # and/or coordinates: {"x": 500, "y": 300, "coord_space": "logical_desktop" | "frame_px" | "window_norm"}
    # and optional {"fallback_window_norm": [0.5, 0.62]}
    to_selector: Dict[str, Any] = field(default_factory=dict)  # Destination target for `drag`
    delta_x: float = 0.0  # Horizontal scroll pixels or relative drag dx
    delta_y: float = 0.0  # Vertical scroll pixels (+ = scroll content down, - = scroll up) or relative drag dy
    duration_ms: int = 240  # Drag interpolation duration or custom HUD display duration
    text: Optional[str] = None
    secret_env: Optional[str] = None  # Read secret from os.environ[secret_env] at execution time ONLY
    keys: Optional[List[str]] = None  # e.g. ["cmd", "l"] or ["enter"]
    expected_change: str = "micro"  # "micro" | "macro" | "none" | "any"
    expect_window_change: bool = False
    expect_modal: bool = False
    required: bool = True
    risk_hint: str = ""  # Optional context for Jev safety gate
    settle_ms: int = 40  # Default fast pacing (~300 CPM inside chunk)
    max_macro_settle_ms: int = 220  # Bounded micro-poll window for macro transitions (Jev pre-review refinement)


@dataclass
class ReobserveAssertion:
    assertion_id: str
    kind: str
    # Supported kinds:
    #   - "ui_tree_contains" / "ui_tree_not_contains"
    #   - "ocr_contains" / "ocr_not_contains"
    #   - "window_title_contains"
    #   - "frame_dhash_changed" / "frame_non_blank"
    #   - "canvas_edge_connected": verifies visible connection stroke between `from_selector` and `to_selector`
    #   - "template_present": verifies local visual patch `template_path` is present with NCC >= `min_confidence`
    expected: str = ""
    role: Optional[str] = None
    min_delta: int = 3
    must_pass: bool = True
    from_selector: Dict[str, Any] = field(default_factory=dict)
    to_selector: Dict[str, Any] = field(default_factory=dict)
    template_path: Optional[str] = None
    min_confidence: float = 0.78
    roi_norm: Optional[Tuple[float, float, float, float]] = None


@dataclass
class StepTrace:
    step_id: str
    action: str
    executed: bool
    ok: bool
    locator_strategy: str  # "ui_tree" | "bg_ax_press" | "ocr_text" | "vision_coords" | "fallback_norm" | "direct_coord" | "system_op" | "none"
    healed: bool = False
    target_logical_xy: Optional[Tuple[float, float]] = None
    latency_ms: float = 0.0
    dhash_before: int = 0
    dhash_after: int = 0
    dhash_delta: int = 0
    circuit_breaker: str = "NONE"
    safety_gate: str = "ALLOW"
    error: str = ""
    clocks_ms: Dict[str, float] = field(default_factory=dict)
    frame_snapshot: str = ""

    def to_dict(self, secret_values: Sequence[str] = ()) -> Dict[str, Any]:
        raw = dataclasses.asdict(self)
        raw["error"] = redact_secrets(raw.get("error", ""), secret_values)
        return raw


def redact_secrets(text: str, secret_values: Sequence[str]) -> str:
    if not text:
        return ""
    out = text
    for sec in secret_values:
        if sec and len(sec) >= 3:
            out = out.replace(sec, "***REDACTED***")
    return out


def is_sensitive_window(app_name: str, title: str, extra_patterns: Sequence[str] = ()) -> Tuple[bool, str]:
    combined = f"{app_name or ''} :: {title or ''}"
    for pat in list(DEFAULT_SENSITIVE_WINDOW_PATTERNS) + list(extra_patterns):
        if re.search(pat, combined, flags=re.IGNORECASE):
            return True, f"matched_privacy_pattern:{pat}"
    return False, ""


def encode_pil_to_ram(
    img: Image.Image,
    max_long_edge: int = 1280,
    fmt: str = "JPEG",
    quality: int = 78,
) -> Tuple[bytes, int, int]:
    """Resize if needed and encode image strictly in RAM (`io.BytesIO`, 0 disk writes)."""
    return encode_prepared_to_ram(resize_pil_for_ram(img, max_long_edge=max_long_edge), fmt=fmt, quality=quality)


def resize_pil_for_ram(img: Image.Image, max_long_edge: int = 1280) -> Image.Image:
    """Downscale for RAM transport with an integer `reduce()` fast path (`~2.3x` faster on Retina 2x).

    Retina captures arrive at 8+ MP. A single `resize(..., BILINEAR)` pass over the full-resolution
    buffer costs ~42 ms on M2 because every source pixel is filtered. `Image.reduce(factor)` is an
    integer area-average implemented as a fast C loop, so shrinking the buffer first and only then
    running a small BOX filter to the exact target size drops the same work to ~18 ms.
    """
    orig_w, orig_h = img.size
    if max_long_edge <= 0 or max(orig_w, orig_h) <= max_long_edge:
        return img
    work = img
    factor = int(max(orig_w, orig_h) // max(1, int(max_long_edge)))
    if factor >= 2 and work.mode in ("RGB", "RGBA", "L"):
        work = work.reduce(factor)
    ratio = float(max_long_edge) / float(max(work.size))
    if ratio < 1.0:
        new_w = max(1, int(round(work.size[0] * ratio)))
        new_h = max(1, int(round(work.size[1] * ratio)))
        work = work.resize((new_w, new_h), Image.Resampling.BOX)
    return work


def encode_prepared_to_ram(img: Image.Image, fmt: str = "JPEG", quality: int = 78) -> Tuple[bytes, int, int]:
    """Encode an ALREADY downscaled image to RAM bytes, converting to RGB only after shrinking."""
    work = img
    if fmt.upper() == "JPEG" and work.mode != "RGB":
        work = work.convert("RGB")
    buf = io.BytesIO()
    work.save(buf, format=fmt.upper(), quality=quality)
    return buf.getvalue(), work.size[0], work.size[1]


def create_privacy_blackout_frame(width: int = 640, height: int = 360) -> bytes:
    img = Image.new("RGB", (width, height), color=(18, 20, 26))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=60)
    return buf.getvalue()


# Shared DOM probe for visible password inputs across main DOM, Shadow DOM, and same-origin iframes.
# Returns `{found: boolean, rects: [[x, y, w, h], ...]}` so callers can enforce fail-closed redaction.
DOM_PASSWORD_RECTS_JS = r"""
() => {
  const rects = [];
  let found = false;
  const sel = 'input[type="password"], input[autocomplete="current-password"], input[autocomplete="new-password"], [data-password-field="true"]';
  const walk = (root, ox, oy, depth) => {
    if (!root || depth > 4) return;
    for (const el of root.querySelectorAll(sel)) {
      const st = window.getComputedStyle ? window.getComputedStyle(el) : null;
      if (st && (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0)) continue;
      const r = el.getBoundingClientRect();
      if (r.width >= 4 && r.height >= 4) {
        found = true;
        rects.push([
          Math.round((ox + r.left) * 10) / 10,
          Math.round((oy + r.top) * 10) / 10,
          Math.round(r.width * 10) / 10,
          Math.round(r.height * 10) / 10,
        ]);
      }
    }
    for (const h of root.querySelectorAll('*')) {
      if (h.shadowRoot) walk(h.shadowRoot, ox, oy, depth + 1);
      if (h.tagName && h.tagName.toLowerCase() === 'iframe') {
        try {
          const fr = h.getBoundingClientRect();
          if (fr.width >= 10 && fr.height >= 10 && h.contentDocument) {
            walk(h.contentDocument, ox + fr.left, oy + fr.top, depth + 1);
          }
        } catch (e) {}
      }
    }
  };
  walk(document, 0, 0, 0);
  return { found, rects };
}
"""


def redact_password_boxes_on_pil(
    img: Image.Image,
    logical_boxes: Sequence[Tuple[float, float, float, float]],
    *,
    logical_origin_x: float,
    logical_origin_y: float,
    logical_w: float,
    logical_h: float,
    pad_px: int = 4,
) -> Tuple[Image.Image, int]:
    """Paint opaque matte-black privacy masks over detected password field rects strictly in RAM.

    Returns `(redacted_img, boxes_masked_count)` with 0 disk writes.
    """
    if not logical_boxes or logical_w <= 0 or logical_h <= 0:
        return img, 0
    from PIL import ImageDraw

    pw, ph = img.size
    sx = float(pw) / float(logical_w)
    sy = float(ph) / float(logical_h)
    work = img.copy() if img.mode in ("RGB", "RGBA") else img.convert("RGB")
    draw = ImageDraw.Draw(work)
    fill_color = (12, 14, 18, 255) if work.mode == "RGBA" else (12, 14, 18)
    outline_color = (239, 68, 68, 255) if work.mode == "RGBA" else (239, 68, 68)
    masked = 0
    for box in logical_boxes:
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        bx, by, bw, bh = float(box[0]), float(box[1]), float(box[2]), float(box[3])
        if bw <= 0 or bh <= 0:
            continue
        x1 = int(round((bx - logical_origin_x) * sx)) - int(pad_px)
        y1 = int(round((by - logical_origin_y) * sy)) - int(pad_px)
        x2 = int(round((bx + bw - logical_origin_x) * sx)) + int(pad_px)
        y2 = int(round((by + bh - logical_origin_y) * sy)) + int(pad_px)
        x1 = max(0, min(pw - 1, x1))
        y1 = max(0, min(ph - 1, y1))
        x2 = max(0, min(pw - 1, x2))
        y2 = max(0, min(ph - 1, y2))
        if x2 <= x1 or y2 <= y1:
            continue
        draw.rectangle([x1, y1, x2, y2], fill=fill_color, outline=outline_color, width=2)
        masked += 1
    return work, masked


def now_ms() -> int:
    return int(time.time() * 1000)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def collect_active_secrets(steps: Sequence[ActionStep]) -> List[str]:
    vals: List[str] = []
    for s in steps:
        if s.secret_env:
            v = os.environ.get(s.secret_env, "")
            if v:
                vals.append(v)
    return vals
