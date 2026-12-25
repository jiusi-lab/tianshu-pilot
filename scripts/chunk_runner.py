#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""300 CPM Speculative Action Chunking Executor, <12ms 3-Signal Circuit Breaker & QA Anti-False-Green Verifier.

Implements:
  - 3-Signal Local Circuit Breaker (<12ms):
      1) Hardware mouse takeover (`ABORT_HUMAN_TAKEOVER`)
      2) Unexpected foreground window hijack (`TRIP_WINDOW_HIJACK`)
      3) Bounded micro-poll dHash64 visual delta guard (`TRIP_DEAD_CLICK` / `TRIP_UNEXPECTED_MACRO_JUMP`)
  - 4 Hard Anti-False-Green QA Gates (QA-1..QA-4) aligned with 5-State & 6-Class Attribution.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image

from hud_overlay import show_hud_ring
from jev_safety_gate import evaluate_action_safety, has_chunk_boundary_verb, resolve_permission_mode
from live_steer import LiveSteerChannel, SteerDirective
from ocr_engine import (
    extract_ocr_boxes_from_frame,
    locate_input_below_in_frame,
    locate_input_right_in_frame,
    locate_ocr_text_in_frame,
)
from visual_grounding import (
    VisualMark,
    crop_zoom_micro_grid,
    detect_pure_vision_marks,
    match_template_patch,
    resolve_from_visual_lexicon,
    resolve_grid_cell_to_logical,
    verify_canvas_edge_connected,
)
from protocol import (
    ActionStep,
    FramePacket,
    ReobserveAssertion,
    StepTrace,
    UINode,
    collect_active_secrets,
    flat_image_data,
    hamming_distance64,
    now_ms,
    redact_secrets,
)


NON_AX_APP_RE = re.compile(
    r"(wechat|微信|weixin|wecom|wxwork|\bqq\b|dingtalk|钉钉|feishu|飞书|lark|wps|telegram|我的安卓|mumu|playcover|bluestacks|steam)",
    flags=re.IGNORECASE,
)


_EDITABLE_UI_ROLES = frozenset({"textfield", "searchfield", "password", "combobox", "textarea"})
_CLICKABLE_ROLE_ALIASES = frozenset({"button", "tab", "radio", "menuitem", "link"})
_INTERACTIVE_UI_ROLES = frozenset(
    {"button", "tab", "menuitem", "link", "checkbox", "radio", "combobox", "textfield", "searchfield", "password", "slider", "row", "outlinerow", "cell"}
)


def _extract_field_base_title(label: str) -> str:
    """Extract clean form-field base title before required markers (`*`), parenthetical rules (`（2~20 字符）`), or `/` clauses."""
    s = (label or "").strip()
    if not s:
        return ""
    head = re.split(r"\s*[*＊（(/|:：]", s, maxsplit=1)[0].strip()
    return head


def match_ui_node(nodes: Sequence[UINode], selector: Dict[str, Any], action: str = "") -> Optional[UINode]:
    role_want = str(selector.get("role", "") or "").strip().lower()
    name_exact = str(selector.get("name", "") or "").strip()
    name_sub = str(selector.get("name_contains", "") or "").strip().lower()
    index = int(selector.get("index", 0))

    if not (role_want or name_exact or name_sub):
        return None

    act_low = (action or "").strip().lower()
    prefer_editable = (not role_want) and act_low in ("type_text", "paste_text")
    prefer_interactive = (not role_want) and act_low in ("click", "double_click", "right_click")

    candidates: List[UINode] = []
    for n in nodes:
        if not n.enabled:
            continue
        if role_want and n.role.lower() != role_want:
            continue
        if name_exact and n.name.strip() != name_exact:
            continue
        if name_sub and name_sub not in n.name.lower():
            continue
        candidates.append(n)

    # Clickable sibling role fallback: e.g. WebKit/HTML `<button class="tab">环境体检</button>` exposes
    # `role="button"` while a VLM emits `{"role": "tab", "name": "环境体检"}`. Accept ONLY when an
    # exact-name clickable sibling is unique (preserves strict QA-1 anti-false-green invariant).
    if not candidates and name_exact and not name_sub and role_want in _CLICKABLE_ROLE_ALIASES:
        sibs = [
            n for n in nodes
            if n.enabled and n.role.lower() in _CLICKABLE_ROLE_ALIASES and n.name.strip() == name_exact
        ]
        if len(sibs) == 1:
            candidates = sibs

    # Form-field base-title fallback: e.g. selector `{"name": "资产名称"}` or `{"name": "搜索订单号"}`
    # matching `<input>` labeled `"资产名称 *（2~20 字符）"` or `"搜索订单号 / 责任人（...）"`.
    if not candidates and name_exact and not name_sub:
        want_base = name_exact.lower()
        for n in nodes:
            if not n.enabled:
                continue
            r_low = n.role.lower()
            if role_want and r_low != role_want:
                continue
            if not role_want and r_low not in _EDITABLE_UI_ROLES:
                continue
            if _extract_field_base_title(n.name).lower() == want_base:
                candidates.append(n)

    if not candidates:
        return None
    if prefer_editable:
        ed = [n for n in candidates if n.role.lower() in _EDITABLE_UI_ROLES]
        if ed:
            candidates = ed
    elif prefer_interactive:
        ia = [n for n in candidates if n.role.lower() in _INTERACTIVE_UI_ROLES]
        if ia:
            candidates = ia
    if 0 <= index < len(candidates):
        return candidates[index]
    return candidates[0]


def _normalize_ocr_token(s: str) -> str:
    return "".join(ch for ch in (s or "") if ch not in " \t\n\r_•*·:：").lower()


def _roi_max_pixel_diff(frame_a: Optional[FramePacket], frame_b: Optional[FramePacket], lx: float, ly: float) -> int:
    """Measure max RGB pixel intensity change inside a tight local ROI around logical `(lx, ly)`.

    Detects input focus-ring activation (e.g. AntD #1890ff blue focus border or blinking text caret).
    """
    if frame_a is None or frame_b is None or not frame_a.image_bytes or not frame_b.image_bytes:
        return 255
    if frame_a.logical_w <= 0 or frame_a.logical_h <= 0 or frame_b.logical_w <= 0 or frame_b.logical_h <= 0:
        return 255
    try:
        with Image.open(io.BytesIO(frame_a.image_bytes)) as ia, Image.open(io.BytesIO(frame_b.image_bytes)) as ib:
            ra = ia.convert("RGB")
            rb = ib.convert("RGB")
            if ra.size != rb.size:
                return 255
            fw, fh = ra.size
            cx = int(round((lx - frame_a.logical_origin_x) * (fw / frame_a.logical_w)))
            cy = int(round((ly - frame_a.logical_origin_y) * (fh / frame_a.logical_h)))
            rx = max(24, int(round(90.0 * (fw / frame_a.logical_w))))
            ry = max(12, int(round(22.0 * (fh / frame_a.logical_h))))
            box = (max(0, cx - rx), max(0, cy - ry), min(fw, cx + rx), min(fh, cy + ry))
            if box[2] - box[0] < 6 or box[3] - box[1] < 6:
                return 0  # Target coordinate fell outside captured window bounds -> zero focus change!
            ca = flat_image_data(ra.crop(box))
            cb = flat_image_data(rb.crop(box))
            max_d = 0
            for pa, pb in zip(ca, cb):
                d = max(abs(pa[0] - pb[0]), abs(pa[1] - pb[1]), abs(pa[2] - pb[2]))
                if d > max_d:
                    max_d = d
            return max_d
    except Exception:
        return 255


def _frame_small_region_pixel_diff(frame_a: Optional[FramePacket], frame_b: Optional[FramePacket]) -> int:
    """<1.5ms 160x100 grayscale changed-pixel count (|a-b|>=18): immune to 1px JPEG noise, catches small UI updates."""
    if frame_a is None or frame_b is None or not frame_a.image_bytes or not frame_b.image_bytes:
        return 0
    if frame_a.image_bytes == frame_b.image_bytes:
        return 0
    try:
        with Image.open(io.BytesIO(frame_a.image_bytes)) as ia, Image.open(io.BytesIO(frame_b.image_bytes)) as ib:
            ga = flat_image_data(ia.convert("L").resize((160, 100), Image.Resampling.BILINEAR))
            gb = flat_image_data(ib.convert("L").resize((160, 100), Image.Resampling.BILINEAR))
            return sum(1 for a, b in zip(ga, gb) if abs(a - b) >= 18)
    except Exception:
        return 0


def _input_divider_y_norm(frame: Optional[FramePacket], x_norm: float = 0.55) -> Optional[float]:
    """Dynamically locate the lower chat/editor input pane below the horizontal divider line in split-pane apps."""
    if frame is None or not frame.image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(frame.image_bytes)) as img:
            gray = img.convert("L")
            w, h = gray.size
            x0 = max(2, int(w * max(0.25, x_norm - 0.18)))
            x1 = min(w - 2, int(w * min(0.95, x_norm + 0.18)))
            div_y = None
            for y in range(int(h * 0.55), int(h * 0.85)):
                edge_hits = sum(
                    1 for x in range(x0, x1, 4)
                    if abs(int(gray.getpixel((x, y))) - int(gray.getpixel((x, y - 1)))) >= 6
                )
                if edge_hits > max(6, (x1 - x0) // 8):
                    div_y = y
            return div_y / h if div_y is not None else None
    except Exception:
        return None


def _detect_input_below_divider(frame: Optional[FramePacket], x_norm: float = 0.55) -> Optional[Tuple[float, float]]:
    divider = _input_divider_y_norm(frame, x_norm)
    if frame is None or divider is None:
        return None
    h = frame.frame_h
    div_y = round(divider * h)
    target_y = min(h - 16, div_y + max(36, int((h - div_y) * 0.42)))
    target_x = int(frame.frame_w * max(0.05, min(0.95, x_norm)))
    return frame.frame_px_to_logical(float(target_x), float(target_y))


def resolve_step_target(
    step: ActionStep,
    ui_nodes: Sequence[UINode],
    frame: Optional[FramePacket],
    driver: Any = None,
    target_app: Optional[str] = None,
    som_cache: Optional[Dict[int, List[VisualMark]]] = None,
) -> Tuple[Optional[Tuple[float, float]], str, bool, str]:
    """Resolve action target coordinates with 4-tier precision hierarchy:
      Tier 1: Native Accessibility / UIA / AT-SPI / ArkUI semantic tree (`0.0 px` error)
      Tier 2a: Lossless Neural OCR + 1D Geometric Input-Box Border Snapping (`ocr_input_below`, `< 1.0 px` error)
      Tier 2b: Lossless Neural OCR Text Center (`ocr_text`, `< 1.5 px` error)
      Tier 3: Explicit coordinate (`coord_space`) or self-healed `fallback_window_norm`
    """
    sel = step.selector or {}
    has_semantic = any(bool(sel.get(k)) for k in ("role", "name", "name_contains"))
    label = str(
        sel.get("name")
        or sel.get("name_contains")
        or sel.get("ocr_input_below")
        or sel.get("ocr_text")
        or sel.get("label")
        or step.step_id
    )

    if has_semantic:
        matched = match_ui_node(ui_nodes, sel, action=step.action)
        if matched is not None:
            return matched.center, "ui_tree", False, matched.name or label

    # Tier 2a: Lossless Neural OCR label -> geometric input-box center snapping (below or right of label)
    if sel.get("ocr_input_below"):
        q_lbl = str(sel["ocr_input_below"])
        if driver is not None and hasattr(driver, "locate_input_below_label"):
            snapped = driver.locate_input_below_label(q_lbl, app_name=target_app)
            if snapped is not None:
                return snapped, "ocr_input_snapped", False, q_lbl
        snapped_fb = locate_input_below_in_frame(frame, q_lbl, fallback_ui_nodes=ui_nodes)
        if snapped_fb is not None:
            return snapped_fb, "ocr_input_snapped", False, q_lbl

    if sel.get("ocr_input_right"):
        q_lbl = str(sel["ocr_input_right"])
        off_x = float(sel.get("offset_x_pt", 80.0))
        r_idx = int(sel.get("index", 0))
        if driver is not None and hasattr(driver, "locate_input_right_of_label"):
            snapped_r = driver.locate_input_right_of_label(q_lbl, offset_x_pt=off_x, index=r_idx, app_name=target_app)
            if snapped_r is not None:
                return snapped_r, "ocr_input_right_snapped", False, q_lbl
        snapped_rfb = locate_input_right_in_frame(frame, q_lbl, offset_x_pt=off_x, index=r_idx, fallback_ui_nodes=ui_nodes)
        if snapped_rfb is not None:
            return snapped_rfb, "ocr_input_right_snapped", False, q_lbl

    # Tier 2b: Lossless Neural OCR character-range sub-box center (supports `roi_norm` 5-28x speedup!)
    if sel.get("ocr_text"):
        raw_q = str(sel["ocr_text"])
        ocr_idx = int(sel.get("index", 0))
        roi_raw = sel.get("roi_norm")
        roi_norm = tuple(float(v) for v in roi_raw) if isinstance(roi_raw, (list, tuple)) and len(roi_raw) == 4 else None
        if driver is not None and hasattr(driver, "locate_ocr_text"):
            try:
                pt_sub = driver.locate_ocr_text(raw_q, index=ocr_idx, app_name=target_app, roi_norm=roi_norm)
            except TypeError:
                pt_sub = driver.locate_ocr_text(raw_q, index=ocr_idx, app_name=target_app)
            if pt_sub is not None:
                return pt_sub, ("ocr_roi_exact" if roi_norm else "ocr_char_range_exact"), False, raw_q
        if driver is not None and hasattr(driver, "dump_ocr_boxes"):
            q_txt = _normalize_ocr_token(raw_q)
            try:
                boxes = driver.dump_ocr_boxes(app_name=target_app, roi_norm=roi_norm)
            except TypeError:
                boxes = driver.dump_ocr_boxes(app_name=target_app)
            exact_hits = [b for b in boxes if _normalize_ocr_token(b.text) == q_txt]
            sub_hits = [b for b in boxes if q_txt in _normalize_ocr_token(b.text)]
            pool = exact_hits if exact_hits else sub_hits
            if pool:
                chosen = pool[ocr_idx] if 0 <= ocr_idx < len(pool) else pool[0]
                return chosen.center, "ocr_neural_exact", False, chosen.text
        pt_frame = locate_ocr_text_in_frame(frame, raw_q, index=ocr_idx, fallback_ui_nodes=ui_nodes)
        if pt_frame is not None:
            return pt_frame, "ocr_controller_neural", False, raw_q

    # Tier 2b+: Pure-vision dynamic split-pane input box detector (`{"below_divider_x_norm": 0.55}`)
    if "below_divider_x_norm" in sel and sel["below_divider_x_norm"] is not None and frame is not None:
        div_pt = _detect_input_below_divider(frame, x_norm=float(sel["below_divider_x_norm"]))
        if div_pt is not None:
            return div_pt, "vision_below_divider", False, label

    # Tier 2c: Pure-Vision Set-of-Marks (`{"som_id": 14}`) for unlabeled canvas icons/handles/swatches
    if "som_id" in sel and sel["som_id"] is not None and frame is not None:
        want_id = int(sel["som_id"])
        cache = som_cache if som_cache is not None else {}
        marks = cache.get(frame.dhash64)
        if marks is None:
            marks = detect_pure_vision_marks(frame)
            cache[frame.dhash64] = marks
        for m in marks:
            if m.mark_id == want_id:
                return m.logical_center, "pure_vision_som", False, f"som#{want_id}"
        return None, "none", False, f"som#{want_id}"

    # Tier 2d: Coarse-to-Fine 4x Zoom Micro-Grid (`{"zoom_roi": [cx, cy, w, h], "grid_cell": "D5", "sub_u": 0.5, "sub_v": 0.5}`)
    if sel.get("zoom_roi") and sel.get("grid_cell") and frame is not None:
        zroi = list(sel["zoom_roi"])
        if len(zroi) == 4:
            crop_meta = crop_zoom_micro_grid(
                frame,
                roi_norm_cx=float(zroi[0]),
                roi_norm_cy=float(zroi[1]),
                roi_norm_w=float(zroi[2]),
                roi_norm_h=float(zroi[3]),
                grid_n=int(sel.get("grid_n", 8)),
            )
            g_pt = resolve_grid_cell_to_logical(
                frame,
                crop_meta,
                cell=str(sel["grid_cell"]),
                sub_u=float(sel.get("sub_u", 0.5)),
                sub_v=float(sel.get("sub_v", 0.5)),
            )
            return g_pt, "zoom_micro_grid", False, f"grid@{sel['grid_cell']}"

    # Tier 2e: Learned Hover-Tooltip Visual Lexicon (`{"lexicon_label": "排他网关", "lexicon_file": "..."}`)
    if sel.get("lexicon_label") and sel.get("lexicon_file") and frame is not None:
        lex_hit = resolve_from_visual_lexicon(
            frame,
            lexicon_path=str(sel["lexicon_file"]),
            label_query=str(sel["lexicon_label"]),
            min_ncc=float(sel.get("min_confidence", 0.76)),
        )
        if lex_hit is not None:
            return (lex_hit[0], lex_hit[1]), "visual_lexicon", False, lex_hit[3]
        return None, "none", False, str(sel["lexicon_label"])

    # Tier 2f: Zero-RAM Local Template Patch NCC (`{"template_path": "/path/to/icon_patch.png", "min_confidence": 0.78}`)
    if sel.get("template_path") and frame is not None:
        tpl_hit = match_template_patch(
            frame,
            template_source=str(sel["template_path"]),
            min_ncc=float(sel.get("min_confidence", 0.78)),
        )
        if tpl_hit is not None:
            return (tpl_hit[0], tpl_hit[1]), "template_ncc", False, f"tpl@{Path(str(sel['template_path'])).name}"
        return None, "none", False, f"tpl@{sel['template_path']}"

    # Direct coordinate mode (supports {"norm_1000":[nx,ny]} 0..1000 on screenshot, {"frame_px":[px,py]}, {"logical_desktop":[x,y]}, and {"x":..,"y":..})
    if isinstance(sel.get("norm_1000"), (list, tuple)) and len(sel["norm_1000"]) == 2:
        if frame is None:
            return None, "none", False, label
        nx = max(0.0, min(1000.0, float(sel["norm_1000"][0])))
        ny = max(0.0, min(1000.0, float(sel["norm_1000"][1])))
        lx = round(frame.logical_origin_x + (nx / 1000.0) * max(1.0, frame.logical_w), 2)
        ly = round(frame.logical_origin_y + (ny / 1000.0) * max(1.0, frame.logical_h), 2)
        return (lx, ly), ("vision_coords" if has_semantic else "norm_1000"), has_semantic, label
    if isinstance(sel.get("logical_desktop"), (list, tuple)) and len(sel["logical_desktop"]) == 2:
        lx, ly = float(sel["logical_desktop"][0]), float(sel["logical_desktop"][1])
        return (lx, ly), ("vision_coords" if has_semantic else "direct_coord"), has_semantic, label
    if isinstance(sel.get("frame_px"), (list, tuple)) and len(sel["frame_px"]) == 2:
        if frame is None:
            return None, "none", False, label
        lx, ly = frame.frame_px_to_logical(float(sel["frame_px"][0]), float(sel["frame_px"][1]))
        return (lx, ly), ("vision_coords" if has_semantic else "direct_coord"), has_semantic, label
    if "x" in sel and "y" in sel:
        raw_x, raw_y = float(sel["x"]), float(sel["y"])
        cspace = str(sel.get("coord_space", "logical_desktop")).strip().lower()
        if cspace == "frame_px":
            if frame is None:
                return None, "none", False, label
            lx, ly = frame.frame_px_to_logical(raw_x, raw_y)
        elif cspace == "window_norm":
            if frame is None:
                return None, "none", False, label
            lx, ly = frame.window_norm_to_logical(raw_x, raw_y)
        else:
            lx, ly = raw_x, raw_y
        strategy = "vision_coords" if has_semantic else "direct_coord"
        return (lx, ly), strategy, has_semantic, label

    # Self-healing fallback normalized window coordinates when semantic UI tree lookup failed
    if "fallback_window_norm" in sel and frame is not None:
        nx, ny = sel["fallback_window_norm"]
        lx, ly = frame.window_norm_to_logical(float(nx), float(ny))
        return (lx, ly), "fallback_norm", True, label

    return None, "none", False, label


def frame_is_non_blank(image_bytes: bytes) -> Tuple[bool, str]:
    """Detect all-black / all-white / Session-0 blank frames."""
    if not image_bytes:
        return False, "empty_image_bytes"
    with Image.open(io.BytesIO(image_bytes)) as img:
        gray = img.convert("L").resize((64, 64), Image.Resampling.BILINEAR)
        mn, mx = gray.getextrema()
        if (mx - mn) < 8:
            return False, f"uniform_blank_frame(min={mn},max={mx})"
        return True, f"valid_luminance_spread(min={mn},max={mx})"


class ChunkRunner:
    """Executes ActionSteps in high-speed chunks with <12ms local safety & visual circuit breakers."""

    def __init__(
        self,
        driver: Any,
        qa_mode: bool = True,
        strict_qa: bool = True,
        allow_test_mutations: bool = False,
        enable_jev_gate: bool = True,
        target_app: Optional[str] = None,
        aim_overlay: bool = False,
        teach_mode: bool = False,
        steer_channel: Optional[LiveSteerChannel] = None,
        scene_profile: str = "office_qa",
        human_authorized_actions: Optional[Sequence[str]] = None,
        auto_escalate_focus: bool = False,
        permission_mode: Optional[str] = None,
        local_confirm_interactive: bool = False,
    ) -> None:
        self.driver = driver
        self.qa_mode = qa_mode
        self.strict_qa = strict_qa
        self.allow_test_mutations = allow_test_mutations
        self.enable_jev_gate = enable_jev_gate
        self.target_app = target_app
        self.aim_overlay = aim_overlay
        self.teach_mode = teach_mode
        self.local_confirm_interactive = bool(local_confirm_interactive)
        self.steer_channel = steer_channel
        self.scene_profile = (scene_profile or "office_qa").strip().lower()
        eff_perm, clean_auth = resolve_permission_mode(permission_mode, human_authorized_actions)
        self.permission_mode: str = eff_perm
        self.human_authorized_actions: Tuple[str, ...] = tuple(clean_auth)
        self.ax_only = bool(getattr(driver, 'strict_background', False))
        self.single_step_replan = self.ax_only or bool(
            getattr(driver, 'atomic_restore_fallback', False))
        self.auto_escalate_focus = bool(auto_escalate_focus) and not self.ax_only
        self.last_steer_directive: Optional[SteerDirective] = None
        self.last_observed_frame: Optional[FramePacket] = None
        self._in_atomic_lease: bool = False
        from cua_hardening import AppConsentStore, HeldInputsTracker, WindowActivityWatch, WindowGeometryGuard

        self.geometry_guard = WindowGeometryGuard()
        self.activity_watch = WindowActivityWatch(ttl_sec=30.0)
        self.app_consent_store = AppConsentStore()
        self.held_inputs = HeldInputsTracker()

    @contextmanager
    def atomic_foreground_lease(self):
        """Hold ONE foreground focus+restore lease across a tightly-coupled multi-step combo (e.g. Cmd+F -> paste -> dropdown click)."""
        use_lease = (
            not self._in_atomic_lease
            and not self.ax_only
            and bool(getattr(self.driver, "background_mode", False))
            and bool(getattr(self.driver, "atomic_restore_fallback", False))
            and hasattr(self.driver, "snapshot_user_desktop_state")
        )
        if not use_lease:
            yield False
            return
        if hasattr(self.driver, "wait_for_user_hid_idle"):
            self.driver.wait_for_user_hid_idle()
        snap = self.driver.snapshot_user_desktop_state()
        self._in_atomic_lease = True
        try:
            self.driver.background_mode = False
            if self.target_app and hasattr(self.driver, "focus_app"):
                self.driver.focus_app(self.target_app)
            yield True
        finally:
            self._in_atomic_lease = False
            self.driver.background_mode = True
            if snap is not None and hasattr(self.driver, "restore_user_desktop_state"):
                self.driver.restore_user_desktop_state(snap)

    def execute_steps(
        self,
        steps: Sequence[ActionStep],
        assertions: Sequence[ReobserveAssertion] = (),
        evidence_dir: Optional[Path] = None,
        prefetched_frame: Optional[FramePacket] = None,
        prefetched_ui_nodes: Optional[Sequence[UINode]] = None,
    ) -> Dict[str, Any]:
        secrets = collect_active_secrets(steps)
        t_start = time.perf_counter()
        traces: List[StepTrace] = []
        circuit_events: List[str] = []
        som_cache: Dict[int, List[VisualMark]] = {}
        active_lock_path: Optional[Path] = None
        if self.steer_channel is not None and self.steer_channel.steer_file is not None:
            active_lock_path = self.steer_channel.steer_file.parent / "omni_active_run.lock"
            active_lock_path.parent.mkdir(parents=True, exist_ok=True)
            active_lock_path.write_text(str(os.getpid()), encoding="utf-8")

        try:
            if len(steps) > 1:
                try:
                    with self.atomic_foreground_lease():
                        return self._execute_steps_inner(
                            steps, assertions, evidence_dir, secrets, t_start, traces, circuit_events, som_cache,
                            prefetched_frame=prefetched_frame, prefetched_ui_nodes=prefetched_ui_nodes,
                        )
                except RuntimeError as lease_exc:
                    err_safe = redact_secrets(str(lease_exc), secrets)
                    if "ERR_BG_FOCUS_NOT_ACQUIRED" not in err_safe:
                        raise
                    first_step = steps[0]
                    circuit_events.append(f"{err_safe}@{first_step.step_id}")
                    traces.append(
                        StepTrace(
                            step_id=first_step.step_id,
                            action=first_step.action,
                            executed=False,
                            ok=False,
                            locator_strategy="hid_idle_guard",
                            latency_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                            error=err_safe,
                        )
                    )
                    dur_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
                    raw_abort = {
                        "platform": getattr(self.driver, "platform_name", "unknown"),
                        "background_mode": bool(getattr(self.driver, "background_mode", False)),
                        "permission_mode": self.permission_mode,
                        "scene_profile": self.scene_profile,
                        "qa_mode": self.qa_mode,
                        "strict_qa": self.strict_qa,
                        "window_logical_bounds": [0.0, 0.0, 0.0, 0.0],
                        "required_step_count": sum(1 for s in steps if s.required),
                        "total_step_count": len(steps),
                        "executed_step_count": 0,
                        "duration_ms": dur_ms,
                        "effective_actions_per_min": 0.0,
                        "six_clocks_ms": {"capture_ms": 0.0, "grounding_ms": 0.0, "safety_ms": 0.0, "dispatch_ms": 0.0, "app_settle_ms": 0.0, "verify_ms": 0.0},
                        "circuit_breaker_events": circuit_events,
                        "step_trace": [tr.to_dict(secrets) for tr in traces],
                        "assertions": [],
                        "evidence": {},
                    }
                    raw_abort.update(verify_execution_record(raw_abort))
                    if evidence_dir is not None:
                        evidence_dir.mkdir(parents=True, exist_ok=True)
                        trace_p = evidence_dir / "execution_record.json"
                        trace_p.write_text(json.dumps(raw_abort, ensure_ascii=False, indent=2), encoding="utf-8")
                        raw_abort["evidence"]["execution_record"] = f"file://{trace_p.resolve()}"
                    return raw_abort
            return self._execute_steps_inner(
                steps, assertions, evidence_dir, secrets, t_start, traces, circuit_events, som_cache,
                prefetched_frame=prefetched_frame, prefetched_ui_nodes=prefetched_ui_nodes,
            )
        finally:
            if active_lock_path is not None:
                try:
                    active_lock_path.unlink()
                except OSError:
                    pass

    def _assert_target_frontmost_before_keyboard(self, allow_system_overlay: bool = False) -> None:
        """Prevent cross-window keystroke leaks when posting HID keyboard events in foreground / Qt归还 leases."""
        if allow_system_overlay:
            return
        if (
            not bool(getattr(self.driver, "background_mode", False))
            and getattr(self.driver, "platform_name", "") == "macos"
            and self.target_app
            and hasattr(self.driver, "verify_frontmost_matches")
        ):
            ok_fm, reason_fm = self.driver.verify_frontmost_matches(self.target_app)
            if not ok_fm and hasattr(self.driver, "focus_app"):
                # A single activation attempt can lose the race against our own
                # floating panel or a slow Qt app. Re-activate once and re-check
                # instead of aborting a run that is otherwise fully verified.
                try:
                    self.driver.focus_app(self.target_app)
                except Exception:
                    pass
                ok_fm, reason_fm = self.driver.verify_frontmost_matches(self.target_app)
            if not ok_fm:
                raise RuntimeError(
                    f"ERR_BG_FOCUS_NOT_ACQUIRED: refused to inject keyboard input because target is not frontmost ({reason_fm})"
                )

    def _execute_steps_inner(
        self,
        steps: Sequence[ActionStep],
        assertions: Sequence[ReobserveAssertion],
        evidence_dir: Optional[Path],
        secrets: List[str],
        t_start: float,
        traces: List[StepTrace],
        circuit_events: List[str],
        som_cache: Dict[int, List[VisualMark]],
        prefetched_frame: Optional[FramePacket] = None,
        prefetched_ui_nodes: Optional[Sequence[UINode]] = None,
    ) -> Dict[str, Any]:

        if not self._in_atomic_lease and hasattr(self.driver, "wait_for_human_idle"):
            self.driver.wait_for_human_idle(min_idle_sec=1.6, timeout_sec=8.0)
        if hasattr(self.driver, "reset_takeover_baseline"):
            self.driver.reset_takeover_baseline()

        # Proactive foreground promotion for non-AX Qt/Canvas/Emulator apps (WeChat/DingTalk/Feishu/Android)
        # so hotkey (Cmd+F) and dropdown clicks never get silently dropped by macOS background CGEventPostToPid!
        if (
            self.auto_escalate_focus
            and bool(getattr(self.driver, "background_mode", False))
            and not bool(getattr(self.driver, "atomic_restore_fallback", False))
            and getattr(self.driver, "platform_name", "") == "macos"
            and self.target_app
            and NON_AX_APP_RE.search(self.target_app)
            and hasattr(self.driver, "focus_app")
        ):
            self.driver.background_mode = False
            self.driver.focus_app(self.target_app)
            time.sleep(0.08)

        # Initial pre-run observation (reuse caller-prefetched RAM frame/UI tree in non-QA streaming to avoid redundant captures!)
        pure_ax_declarative = (
            bool(steps)
            and all(s.action in ("read_text", "assert_exists", "select_text", "fill_form") for s in steps)
            and (not self.qa_mode)
            and (evidence_dir is None)
            and (not assertions)
        )
        t_cap0 = time.perf_counter()
        try:
            if pure_ax_declarative:
                initial_frame: Optional[FramePacket] = prefetched_frame
            elif prefetched_frame is not None and (not self.qa_mode) and evidence_dir is None:
                initial_frame = prefetched_frame
            else:
                initial_frame = self.driver.capture_frame(app_name=self.target_app)
        except Exception as exc:
            err_msg = redact_secrets(str(exc), secrets)
            abort_rec = self._build_abort_report(
                status="ERROR",
                attribution="ENV_UNSTABLE",
                reason=f"initial_frame_capture_failed:{err_msg}",
                traces=traces,
                assertions=[],
                duration_ms=(time.perf_counter() - t_start) * 1000.0,
                evidence_paths={},
            )
            if evidence_dir is not None:
                evidence_dir.mkdir(parents=True, exist_ok=True)
                trace_p = evidence_dir / "execution_record.json"
                trace_p.write_text(json.dumps(abort_rec, ensure_ascii=False, indent=2), encoding="utf-8")
                abort_rec["evidence"]["execution_record"] = f"file://{trace_p.resolve()}"
            return abort_rec

        init_capture_ms = round((time.perf_counter() - t_cap0) * 1000.0, 2)
        evidence_paths: Dict[str, str] = {}
        if evidence_dir is not None and initial_frame is not None and not initial_frame.privacy_masked:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            before_p = evidence_dir / "frame_before.png"
            with Image.open(io.BytesIO(initial_frame.image_bytes)) as _im_b:
                _im_b.save(before_p, format="PNG")
            evidence_paths["frame_before"] = f"file://{before_p.resolve()}"

        cur_frame = initial_frame
        ui_nodes: List[UINode] = []
        needs_tree_initially = any(
            s.action in ("read_text", "assert_exists", "select_text", "fill_form")
            or any(bool((s.selector or {}).get(k)) for k in ("role", "name", "name_contains"))
            for s in steps
        )
        if needs_tree_initially:
            if prefetched_ui_nodes is not None and (not self.qa_mode) and evidence_dir is None:
                ui_nodes = list(prefetched_ui_nodes)
            else:
                ui_nodes = self.driver.dump_ui_tree(app_name=self.target_app)
        ui_tree_fresh = bool(needs_tree_initially)

        baseline_state = self.driver.read_pointer_and_active_window()
        expected_active_app = baseline_state.active_app
        spotlight_opened_in_chunk = False

        # Snapshot baseline window geometry for pre-click WINDOW_CHANGED / WINDOW_OBSCURED guards
        bound_win_id = ""
        bound_win_pid = int(getattr(baseline_state, "active_pid", 0) or 0)
        if hasattr(self.driver, "list_windows"):
            try:
                _wins_init = self.driver.list_windows() or []
                _tgt_low = (self.target_app or baseline_state.active_app or "").strip().lower()
                for _w in _wins_init:
                    _w_app = str(getattr(_w, "app_name", "") or "").lower()
                    if (_tgt_low and (_tgt_low in _w_app or _w_app in _tgt_low)) or (
                        bound_win_pid > 0 and int(getattr(_w, "pid", 0) or 0) == bound_win_pid
                    ):
                        bound_win_id = str(getattr(_w, "window_id", "") or "")
                        bound_win_pid = int(getattr(_w, "pid", 0) or bound_win_pid)
                        self.geometry_guard.record(bound_win_id, bound_win_pid, tuple(getattr(_w, "bounds", (0, 0, 0, 0))))
                        self.activity_watch.arm(bound_win_id)
                        break
            except Exception:
                pass

        # Per-app Bundle-ID consent check before dispatching any actions to the target application
        eff_bundle_id = ""
        if bound_win_pid > 0 and hasattr(self.driver, "get_bundle_id_for_pid"):
            try:
                eff_bundle_id = str(self.driver.get_bundle_id_for_pid(bound_win_pid) or "")
            except Exception:
                eff_bundle_id = ""
        consent_res = self.app_consent_store.evaluate(
            bundle_id=eff_bundle_id,
            app_name=str(self.target_app or baseline_state.active_app or ""),
            permission_mode=self.permission_mode,
        )
        if not consent_res.get("allowed", True):
            deny_reason = str(consent_res.get("reason") or "APP_CONSENT_DENIED")
            abort_rec = self._build_abort_report(
                status="REVIEW",
                attribution="APP_OR_GATE_STOP",
                reason=deny_reason,
                traces=traces,
                assertions=[],
                duration_ms=(time.perf_counter() - t_start) * 1000.0,
                evidence_paths=evidence_paths,
            )
            return abort_rec

        for idx, step in enumerate(steps):
            step_t0 = time.perf_counter()

            # Signal 0: <0.5ms Live Voice/Text Mid-Execution Steer Check (Skydive Capability #5)
            if self.steer_channel is not None:
                directive = self.steer_channel.poll()
                if directive is not None and directive.command != "continue":
                    self.last_steer_directive = directive
                    if directive.command == "teach_only":
                        self.teach_mode = True
                    else:
                        cb_tag = f"LIVE_STEER_{directive.command.upper()}"
                        circuit_events.append(f"{cb_tag}@{step.step_id}:{directive.new_goal or directive.raw_text}")
                        traces.append(
                            StepTrace(
                                step_id=step.step_id,
                                action=step.action,
                                executed=False,
                                ok=False,
                                locator_strategy="none",
                                circuit_breaker=cb_tag,
                                error=directive.new_goal or directive.raw_text,
                            )
                        )
                        break

            # Signal 1: <5ms Physical Human Mouse Override Kill-Switch
            took_over, takeover_reason = self.driver.check_human_takeover()
            if took_over:
                if bound_win_id:
                    self.activity_watch.record_external_activity(bound_win_id, source="human_mouse_takeover")
                if hasattr(self.driver, "release_held_input"):
                    self.held_inputs.release_all(self.driver.release_held_input)
                circuit_events.append(f"ABORT_HUMAN_TAKEOVER@{step.step_id}:{takeover_reason}")
                traces.append(
                    StepTrace(
                        step_id=step.step_id,
                        action=step.action,
                        executed=False,
                        ok=False,
                        locator_strategy="none",
                        circuit_breaker="ABORT_HUMAN_TAKEOVER",
                        error=takeover_reason,
                    )
                )
                break

            # Lightweight declarative readback / assertion / surgical text / multi-field form batch actions
            if step.action in ("read_text", "assert_exists", "select_text", "fill_form"):
                if not ui_tree_fresh:
                    ui_nodes = self.driver.dump_ui_tree(app_name=self.target_app)
                    ui_tree_fresh = True
                if step.action in ("read_text", "assert_exists"):
                    m_nd = match_ui_node(ui_nodes, step.selector or {}, action=step.action)
                    if m_nd is None:
                        err_nf = f"{step.action.upper()}_NOT_FOUND:{json.dumps(step.selector or {}, ensure_ascii=False)[:120]}"
                        circuit_events.append(f"{err_nf}@{step.step_id}")
                        traces.append(
                            StepTrace(
                                step_id=step.step_id,
                                action=step.action,
                                executed=True,
                                ok=False,
                                locator_strategy="ui_tree",
                                latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                                circuit_breaker="ASSERT_EXISTS_FAILED" if step.action == "assert_exists" else "READ_TEXT_NOT_FOUND",
                                error=err_nf,
                            )
                        )
                        break
                    read_val = ""
                    if step.action == "read_text":
                        if hasattr(self.driver, "read_node_text"):
                            rv = self.driver.read_node_text(m_nd.node_id)
                            read_val = str(rv) if rv is not None else (m_nd.value_preview or m_nd.name)
                        else:
                            read_val = m_nd.value_preview or m_nd.name
                    traces.append(
                        StepTrace(
                            step_id=step.step_id,
                            action=step.action,
                            executed=True,
                            ok=True,
                            locator_strategy="ui_tree",
                            target_logical_xy=m_nd.center,
                            latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                            circuit_breaker="NONE",
                            safety_gate="ALLOW",
                            error=f"read_text:{read_val[:160]}" if step.action == "read_text" else "",
                        )
                    )
                    continue

                if step.action == "select_text":
                    sel_d = dict(step.selector or {})
                    target_txt = str(sel_d.get("target_text") or step.text or "")
                    sel_mode = str(sel_d.get("mode") or "select")
                    before_ctx = str(sel_d.get("before_context") or "")
                    after_ctx = str(sel_d.get("after_context") or "")
                    m_nd = match_ui_node(ui_nodes, sel_d, action="paste_text")
                    if m_nd is None or not hasattr(self.driver, "select_text_in_node"):
                        err_st = "SELECT_TEXT_UNSUPPORTED_OR_NODE_NOT_FOUND"
                        circuit_events.append(f"{err_st}@{step.step_id}")
                        traces.append(
                            StepTrace(
                                step_id=step.step_id,
                                action="select_text",
                                executed=False,
                                ok=False,
                                locator_strategy="ui_tree",
                                latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                                circuit_breaker="SELECT_TEXT_FAILED",
                                error=err_st,
                            )
                        )
                        break
                    ok_sel, sel_reason = self.driver.select_text_in_node(
                        m_nd.node_id,
                        target_txt,
                        mode=sel_mode,
                        before_context=before_ctx,
                        after_context=after_ctx,
                    )
                    rep_strategy = "bg_ax_select_text"
                    if ok_sel and sel_d.get("replace_with") is not None:
                        rep_val = str(sel_d.get("replace_with"))
                        replaced_via_ax = False
                        if hasattr(self.driver, "replace_selected_text_in_node"):
                            ax_rep_ok, ax_rep_rsn = self.driver.replace_selected_text_in_node(m_nd.node_id, rep_val)
                            if ax_rep_ok:
                                replaced_via_ax = True
                                rep_strategy = "bg_ax_select_replace"
                        if not replaced_via_ax:
                            if self.ax_only:
                                ok_sel = False
                                sel_reason = "ERR_BG_FOCUS_NOT_ACQUIRED: select_text replace_with requires AXSelectedText in ax_only mode"
                            else:
                                try:
                                    self._assert_target_frontmost_before_keyboard()
                                    self.driver.paste_unicode_text(rep_val, verify_consumed=True)
                                except TypeError:
                                    self.driver.paste_unicode_text(rep_val)
                                except Exception as exc_rep:
                                    ok_sel = False
                                    sel_reason = f"SELECT_TEXT_REPLACE_FAILED:{str(exc_rep)[:120]}"
                        if ok_sel and replaced_via_ax and rep_val and hasattr(self.driver, "read_node_text") and m_nd.role != "password":
                            rb_after = self.driver.read_node_text(m_nd.node_id)
                            if rb_after is not None and rep_val[:24] not in rb_after:
                                ok_sel = False
                                sel_reason = f"SELECT_TEXT_REPLACE_READBACK_MISMATCH:expected={rep_val[:24]} got={rb_after[:24]}"
                    traces.append(
                        StepTrace(
                            step_id=step.step_id,
                            action="select_text",
                            executed=ok_sel,
                            ok=ok_sel,
                            locator_strategy=rep_strategy,
                            target_logical_xy=m_nd.center,
                            latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                            circuit_breaker="NONE" if ok_sel else "SELECT_TEXT_FAILED",
                            safety_gate="ALLOW",
                            error="" if ok_sel else sel_reason,
                        )
                    )
                    if not ok_sel:
                        circuit_events.append(f"SELECT_TEXT_FAILED@{step.step_id}:{sel_reason}")
                        break
                    ui_tree_fresh = False
                    continue

                if step.action == "fill_form":
                    fields = list((step.selector or {}).get("fields") or [])
                    verify_rb = bool((step.selector or {}).get("verify_readback", True))
                    eff_app_ff = self.target_app or baseline_state.active_app
                    ff_safety = evaluate_action_safety(
                        action="paste_text",
                        target_label=f"fill_form:{len(fields)}_fields",
                        window_title=baseline_state.active_title,
                        app_name=eff_app_ff,
                        risk_hint=step.risk_hint,
                        allow_test_mutations=self.allow_test_mutations,
                        enable_jev_l2=self.enable_jev_gate,
                        human_authorized_actions=self.human_authorized_actions,
                        permission_mode=self.permission_mode,
                    )
                    if ff_safety.decision == "BLOCK_REQUIRE_CONFIRM":
                        circuit_events.append(f"SAFETY_BLOCK@{step.step_id}:{ff_safety.reason}")
                        traces.append(
                            StepTrace(
                                step_id=step.step_id,
                                action="fill_form",
                                executed=False,
                                ok=False,
                                locator_strategy="ui_tree",
                                latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                                safety_gate=ff_safety.decision,
                                circuit_breaker="SAFETY_GATE_BLOCKED",
                                error=ff_safety.reason,
                            )
                        )
                        break
                    filled_ok = 0
                    ff_err = ""
                    for f_idx, fld in enumerate(fields):
                        f_sel = dict((fld or {}).get("selector") or {})
                        f_txt = str((fld or {}).get("text") or "")
                        nd_f = match_ui_node(ui_nodes, f_sel, action="paste_text")
                        if nd_f is None:
                            ff_err = f"FILL_FORM_FIELD_NOT_FOUND[{f_idx}]:{json.dumps(f_sel, ensure_ascii=False)[:80]}"
                            break
                        if nd_f.value_writable is False:
                            ff_err = f"FILL_FORM_FIELD_READONLY[{f_idx}]:{nd_f.name}"
                            break
                        set_ok = False
                        if hasattr(self.driver, "perform_background_ax_set_value"):
                            set_ok = bool(self.driver.perform_background_ax_set_value(nd_f.node_id, f_txt))
                        if not set_ok:
                            if self.ax_only:
                                ff_err = f"ERR_BG_FOCUS_NOT_ACQUIRED: fill_form field[{f_idx}] requires AXSetValue"
                                break
                            cx_f, cy_f = nd_f.center
                            self.driver.inject_click(cx_f, cy_f, button="left", click_count=1)
                            time.sleep(0.05)
                            self.driver.paste_unicode_text(f_txt)
                        if verify_rb and hasattr(self.driver, "read_node_text") and nd_f.role != "password":
                            rb_txt = self.driver.read_node_text(nd_f.node_id)
                            if rb_txt is not None and f_txt and f_txt[:24] not in rb_txt:
                                ff_err = f"FILL_FORM_READBACK_MISMATCH[{f_idx}]:expected={f_txt[:24]} got={rb_txt[:24]}"
                                break
                        filled_ok += 1
                    all_ok = (not ff_err) and filled_ok == len(fields) and len(fields) > 0
                    traces.append(
                        StepTrace(
                            step_id=step.step_id,
                            action="fill_form",
                            executed=(filled_ok > 0),
                            ok=all_ok,
                            locator_strategy="bg_ax_fill_form",
                            latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                            circuit_breaker="NONE" if all_ok else "FILL_FORM_FAILED",
                            safety_gate=ff_safety.decision,
                            error=ff_err,
                        )
                    )
                    if not all_ok:
                        circuit_events.append(f"FILL_FORM_FAILED@{step.step_id}:{ff_err or 'empty_fields'}")
                        break
                    ui_tree_fresh = False
                    continue

            if self.ax_only:
                reject_reasons = []
                if not self.driver.background_mode:
                    reject_reasons.append('driver-left-background')
                if self.driver.background_target_app != self.target_app:
                    reject_reasons.append('target-mismatch')
                if not self.target_app:
                    reject_reasons.append('missing-target')
                if getattr(cur_frame, 'privacy_masked', False):
                    reject_reasons.append('privacy-masked')
                if step.action not in ('click', 'type_text', 'paste_text', 'wait'):
                    reject_reasons.append(f'action={step.action}')
                elif step.action != 'wait' and not (step.selector or {}).get('name'):
                    sel_role = str((step.selector or {}).get('role') or '')
                    if sel_role not in ('textfield', 'searchfield'):
                        selector_brief = json.dumps(step.selector or {}, ensure_ascii=False)[:180]
                        reject_reasons.append(f'missing-name:{step.action}:{selector_brief}')
                if reject_reasons:
                    reason = ','.join(reject_reasons)
                    circuit_events.append(f'ERR_BG_FOCUS_NOT_ACQUIRED@{step.step_id}: strict rejection {reason}')
                    traces.append(
                        StepTrace(
                            step_id=step.step_id,
                            action=step.action,
                            executed=False,
                            ok=False,
                            locator_strategy='none',
                            circuit_breaker='ERR_BG_FOCUS_NOT_ACQUIRED_POST_ACTION',
                            error=f'strict background rejected: {reason}',
                        )
                    )
                    break

            # Refresh UI tree before step if previous step was a macro transition or app switch
            if idx > 0 and steps[idx - 1].expected_change == "macro":
                if any(bool((step.selector or {}).get(k)) for k in ("role", "name", "name_contains")):
                    ui_nodes = self.driver.dump_ui_tree(app_name=self.target_app)

            # System-level operations that do not require coordinate lookup
            if step.action in ("focus_app", "open_url", "wait", "hotkey", "upload_file"):
                keys_desc = "+".join(str(k) for k in (step.keys or []))
                target_label = keys_desc if step.action == "hotkey" else str(step.text or (step.selector or {}).get("file_path") or (step.selector or {}).get("app") or step.step_id)
                eff_app = self.target_app or baseline_state.active_app
                t_sys_saf0 = time.perf_counter()
                safety = evaluate_action_safety(
                    action=step.action,
                    target_label=target_label,
                    window_title=baseline_state.active_title,
                    app_name=eff_app,
                    risk_hint=step.risk_hint,
                    allow_test_mutations=self.allow_test_mutations,
                    enable_jev_l2=self.enable_jev_gate,
                    human_authorized_actions=self.human_authorized_actions,
                    permission_mode=self.permission_mode,
                )
                sys_safety_ms = round((time.perf_counter() - t_sys_saf0) * 1000.0, 2)
                if safety.decision == "BLOCK_REQUIRE_CONFIRM":
                    circuit_events.append(f"SAFETY_BLOCK@{step.step_id}:{safety.reason}")
                    traces.append(
                        StepTrace(
                            step_id=step.step_id,
                            action=step.action,
                            executed=False,
                            ok=False,
                            locator_strategy="system_op",
                            latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                            safety_gate=safety.decision,
                            circuit_breaker="SAFETY_GATE_BLOCKED",
                            error=safety.reason,
                            clocks_ms={"grounding_ms": 0.0, "safety_ms": sys_safety_ms, "dispatch_ms": 0.0, "app_settle_ms": 0.0},
                        )
                    )
                    break

                d_before = cur_frame.dhash64 if cur_frame else 0
                t_sys_disp0 = time.perf_counter()
                try:
                    if step.action == "focus_app":
                        app_to_focus = str((step.selector or {}).get("app") or step.text or self.target_app or "")
                        self.driver.focus_app(app_to_focus)
                        expected_active_app = app_to_focus
                    elif step.action == "open_url":
                        url = str(step.text or (step.selector or {}).get("url") or "")
                        app_for_url = (step.selector or {}).get("app") or self.target_app
                        self.driver.open_url(url, app_name=app_for_url)
                        if app_for_url:
                            expected_active_app = str(app_for_url)
                    elif step.action == "wait":
                        time.sleep(max(0.01, step.settle_ms / 1000.0))
                    elif step.action == "upload_file":
                        file_p = str(step.text or (step.selector or {}).get("file_path") or (step.selector or {}).get("path") or "").strip()
                        trig_h = str((step.selector or {}).get("trigger_hint") or (step.selector or {}).get("name") or "").strip()
                        if not hasattr(self.driver, "upload_file"):
                            raise RuntimeError(f"driver_does_not_support_upload_file:{getattr(self.driver, 'platform_name', 'unknown')}")
                        self.driver.upload_file(file_p, trigger_hint=trig_h)
                    elif step.action == "hotkey":
                        use_atomic_hk = (
                            bool(getattr(self.driver, "background_mode", False))
                            and bool(getattr(self.driver, "atomic_restore_fallback", False))
                            and hasattr(self.driver, "snapshot_user_desktop_state")
                        )
                        if use_atomic_hk:
                            if hasattr(self.driver, "wait_for_user_hid_idle"):
                                self.driver.wait_for_user_hid_idle()
                            snap = self.driver.snapshot_user_desktop_state()
                            try:
                                self.driver.background_mode = False
                                if self.target_app:
                                    self.driver.focus_app(self.target_app)
                                self._assert_target_frontmost_before_keyboard(allow_system_overlay=spotlight_opened_in_chunk)
                                self.driver.send_hotkey(step.keys or [])
                            finally:
                                self.driver.background_mode = True
                                self.driver.restore_user_desktop_state(snap)
                        else:
                            self._assert_target_frontmost_before_keyboard(allow_system_overlay=spotlight_opened_in_chunk)
                            self.driver.send_hotkey(step.keys or [])
                    sys_dispatch_ms = round((time.perf_counter() - t_sys_disp0) * 1000.0, 2)

                    if step.action == "hotkey" and step.keys:
                        norm_hk = {str(k).strip().lower() for k in step.keys}
                        if ("command" in norm_hk or "cmd" in norm_hk) and "space" in norm_hk:
                            spotlight_opened_in_chunk = True
                    t_sys_settle0 = time.perf_counter()
                    pre_sys_frame = cur_frame
                    cur_frame, d_after, delta, cb = self._settle_and_measure_delta(step, d_before, prev_frame=cur_frame)
                    if (
                        step.action == "hotkey"
                        and self.auto_escalate_focus
                        and bool(getattr(self.driver, "background_mode", False))
                        and not use_atomic_hk
                        and getattr(self.driver, "platform_name", "") == "macos"
                        and step.expected_change not in ("none", "")
                        and delta == 0
                        and _frame_small_region_pixel_diff(pre_sys_frame, cur_frame) < 4
                        and hasattr(self.driver, "focus_app")
                    ):
                        self.driver.background_mode = False
                        if self.target_app:
                            self.driver.focus_app(self.target_app)
                            time.sleep(0.08)
                        baseline_state = self.driver.read_pointer_and_active_window()
                        expected_active_app = baseline_state.active_app
                        self.driver.send_hotkey(step.keys or [])
                        cur_frame, d_after, delta, cb = self._settle_and_measure_delta(step, d_before, prev_frame=pre_sys_frame)
                    sys_settle_ms = round((time.perf_counter() - t_sys_settle0) * 1000.0, 2)
                    step_snap = ""
                    if evidence_dir is not None and cur_frame is not None and not cur_frame.privacy_masked:
                        steps_dir = evidence_dir / "steps"
                        steps_dir.mkdir(parents=True, exist_ok=True)
                        sp = steps_dir / f"{idx + 1:02d}_{step.step_id}.jpg"
                        sp.write_bytes(cur_frame.image_bytes)
                        step_snap = f"steps/{sp.name}"
                    if step.action in ("focus_app", "open_url"):
                        baseline_state = self.driver.read_pointer_and_active_window()
                        expected_active_app = baseline_state.active_app
                        if needs_tree_initially:
                            ui_nodes = self.driver.dump_ui_tree(app_name=self.target_app)
                            ui_tree_fresh = True
                    elif delta > 0:
                        ui_tree_fresh = False

                    traces.append(
                        StepTrace(
                            step_id=step.step_id,
                            action=step.action,
                            executed=True,
                            ok=(cb == "NONE"),
                            locator_strategy="system_op",
                            latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                            dhash_before=d_before,
                            dhash_after=d_after,
                            dhash_delta=delta,
                            circuit_breaker=cb,
                            safety_gate=safety.decision,
                            frame_snapshot=step_snap,
                            clocks_ms={
                                "grounding_ms": 0.0,
                                "safety_ms": sys_safety_ms,
                                "dispatch_ms": sys_dispatch_ms,
                                "app_settle_ms": sys_settle_ms,
                            },
                        )
                    )
                    if cb != "NONE":
                        circuit_events.append(f"{cb}@{step.step_id}")
                        break
                except Exception as exc:
                    err_sys = redact_secrets(str(exc), secrets)
                    if "ERR_BG_FOCUS_NOT_ACQUIRED" in err_sys:
                        circuit_events.append(f"{err_sys}@{step.step_id}")
                    traces.append(
                        StepTrace(
                            step_id=step.step_id,
                            action=step.action,
                            executed=False,
                            ok=False,
                            locator_strategy="system_op",
                            latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                            error=err_sys,
                        )
                    )
                    break
                continue

            # Coordinate / Element targeted actions (`click`, `double_click`, `right_click`, `hover`, `scroll`, `drag`, `servo_drag`, `type_text`, `paste_text`)
            t_gnd0 = time.perf_counter()
            xy, strategy, healed, target_label = resolve_step_target(
                step, ui_nodes, cur_frame, driver=self.driver, target_app=self.target_app, som_cache=som_cache
            )
            if (
                xy is None
                and not ui_tree_fresh
                and any(bool((step.selector or {}).get(k)) for k in ("role", "name", "name_contains"))
            ):
                ui_nodes = self.driver.dump_ui_tree(app_name=self.target_app)
                ui_tree_fresh = True
                xy, strategy, healed, target_label = resolve_step_target(
                    step, ui_nodes, cur_frame, driver=self.driver, target_app=self.target_app, som_cache=som_cache
                )
            grounding_ms = round((time.perf_counter() - t_gnd0) * 1000.0, 2)

            # Allow typing into already-focused element (including modifier-only selectors like {"clear_before_type": True}),
            # or scrolling at window center when no coordinate/element selector was provided
            _sel_keys = set((step.selector or {}).keys()) if isinstance(step.selector, dict) else set()
            _is_focus_only_sel = (not step.selector) or (
                bool(_sel_keys)
                and _sel_keys.issubset({"focused", "clear_before_type"})
                and (step.selector or {}).get("focused", True) is not False
            )
            if xy is None and step.action in ("type_text", "paste_text") and _is_focus_only_sel:
                strategy = "focused_active_element"
                healed = False
            elif xy is None and step.action == "scroll" and not step.selector and cur_frame is not None:
                xy = cur_frame.window_norm_to_logical(0.5, 0.5)
                strategy = "window_center_scroll"
                healed = False
            elif xy is None:
                # Gate QA-1: Unmatched element NEVER silently passes!
                traces.append(
                    StepTrace(
                        step_id=step.step_id,
                        action=step.action,
                        executed=False,
                        ok=False,
                        locator_strategy="none",
                        latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                        circuit_breaker="TRIP_LOCATOR_NOT_FOUND",
                        error=f"target_not_found:{json.dumps(step.selector, ensure_ascii=False)}",
                    )
                )
                circuit_events.append(f"TRIP_LOCATOR_NOT_FOUND@{step.step_id}")
                break

            t_saf0 = time.perf_counter()
            eff_app = self.target_app or baseline_state.active_app
            safety = evaluate_action_safety(
                action=step.action,
                target_label=target_label,
                window_title=baseline_state.active_title,
                app_name=eff_app,
                risk_hint=step.risk_hint,
                allow_test_mutations=self.allow_test_mutations,
                enable_jev_l2=self.enable_jev_gate,
                human_authorized_actions=self.human_authorized_actions,
                permission_mode=self.permission_mode,
            )
            safety_ms = round((time.perf_counter() - t_saf0) * 1000.0, 2)
            if safety.decision == "BLOCK_REQUIRE_CONFIRM":
                local_approved = False
                if self.local_confirm_interactive and not self.teach_mode:
                    try:
                        from local_confirm_gate import request_local_human_confirmation

                        lc = request_local_human_confirmation(
                            action=step.action,
                            target_label=target_label,
                            app_name=eff_app,
                            window_title=baseline_state.active_title,
                            safety_reason=safety.reason,
                            safety_tier=safety.tier,
                        )
                        if lc.approved:
                            local_approved = True
                            circuit_events.append(f"LOCAL_CONFIRM_APPROVED@{step.step_id}:{lc.grant_id}")
                            safety = SafetyDecision("FORCE_CHUNK_BOUNDARY", "LOCAL_HUMAN_CONFIRMED", 0.05, lc.reason)
                    except Exception:
                        local_approved = False
                if not local_approved:
                    circuit_events.append(f"SAFETY_BLOCK@{step.step_id}:{safety.reason}")
                    traces.append(
                        StepTrace(
                            step_id=step.step_id,
                            action=step.action,
                            executed=False,
                            ok=False,
                            locator_strategy=strategy,
                            healed=healed,
                            target_logical_xy=xy,
                            safety_gate=safety.decision,
                            circuit_breaker="SAFETY_GATE_BLOCKED",
                            error=safety.reason,
                        )
                    )
                    break

            # Pre-dispatch WINDOW_CHANGED & foreground WINDOW_OBSCURED guards (zero blind clicks on resized/covered windows!)
            if xy is not None and bound_win_id and step.action in ("click", "double_click", "right_click", "drag", "servo_drag"):
                if hasattr(self.driver, "get_window_bounds_by_id"):
                    try:
                        cur_wb = self.driver.get_window_bounds_by_id(bound_win_id)
                        if cur_wb is not None:
                            ok_geom, geom_reason = self.geometry_guard.check_unchanged(bound_win_id, cur_wb)
                            if not ok_geom:
                                circuit_events.append(f"WINDOW_CHANGED@{step.step_id}:{geom_reason}")
                                traces.append(
                                    StepTrace(
                                        step_id=step.step_id,
                                        action=step.action,
                                        executed=False,
                                        ok=False,
                                        locator_strategy=strategy,
                                        target_logical_xy=xy,
                                        latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                                        circuit_breaker="WINDOW_CHANGED",
                                        error=geom_reason,
                                    )
                                )
                                break
                    except Exception:
                        pass
                if (
                    not bool(getattr(self.driver, "background_mode", False))
                    and not self.teach_mode
                    and hasattr(self.driver, "check_point_obscured")
                ):
                    try:
                        is_obs, obs_reason = self.driver.check_point_obscured(xy[0], xy[1], bound_win_id, bound_win_pid)
                        if is_obs:
                            circuit_events.append(f"WINDOW_OBSCURED@{step.step_id}:{obs_reason}")
                            traces.append(
                                StepTrace(
                                    step_id=step.step_id,
                                    action=step.action,
                                    executed=False,
                                    ok=False,
                                    locator_strategy=strategy,
                                    target_logical_xy=xy,
                                    latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                                    circuit_breaker="WINDOW_OBSCURED",
                                    error=obs_reason,
                                )
                            )
                            break
                    except Exception:
                        pass

            d_before = cur_frame.dhash64 if cur_frame else 0
            t_disp0 = time.perf_counter()
            step_text_already_sent = False
            side_effect_dispatched = False
            try:
                # Skydive Capability #4: Real-Time Teaching Mode (draws glowing click-through circle on screen without clicking)
                if self.teach_mode and xy is not None:
                    show_hud_ring(
                        driver=self.driver,
                        lx=xy[0],
                        ly=xy[1],
                        label=f"请点击: {target_label[:16]}",
                        duration_ms=max(1400, step.settle_ms),
                        radius=24.0,
                        mode="teach",
                        blocking=True,
                    )
                    traces.append(
                        StepTrace(
                            step_id=step.step_id,
                            action=f"teach_{step.action}",
                            executed=True,
                            ok=True,
                            locator_strategy=strategy,
                            healed=healed,
                            target_logical_xy=xy,
                            latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                            dhash_before=d_before,
                            dhash_after=d_before,
                            dhash_delta=0,
                            circuit_breaker="NONE",
                            safety_gate=safety.decision,
                        )
                    )
                    continue

                if xy is not None and step.action == "hover":
                    if self.aim_overlay:
                        show_hud_ring(self.driver, xy[0], xy[1], label=f"悬停: {target_label[:14]}", duration_ms=180, radius=18.0, mode="aim")
                    if hasattr(self.driver, "inject_hover"):
                        self.driver.inject_hover(xy[0], xy[1])

                elif xy is not None and step.action == "scroll":
                    if self.aim_overlay:
                        show_hud_ring(self.driver, xy[0], xy[1], label=f"滚动({int(step.delta_y)})", duration_ms=180, radius=18.0, mode="aim")
                    if hasattr(self.driver, "inject_scroll"):
                        self.driver.inject_scroll(xy[0], xy[1], delta_x=step.delta_x, delta_y=step.delta_y)
                    else:
                        raise RuntimeError(f"Driver '{getattr(self.driver, 'platform_name', '')}' does not implement inject_scroll")

                elif xy is not None and step.action in ("drag", "servo_drag"):
                    end_xy: Optional[Tuple[float, float]] = None
                    if step.to_selector:
                        to_dummy = ActionStep(step_id=f"{step.step_id}-TO", action="hover", selector=step.to_selector)
                        end_xy, to_strat, to_healed, _ = resolve_step_target(
                            to_dummy, ui_nodes, cur_frame, driver=self.driver, target_app=self.target_app, som_cache=som_cache
                        )
                        if end_xy is None:
                            raise RuntimeError(f"TRIP_DRAG_DEST_NOT_FOUND:{json.dumps(step.to_selector, ensure_ascii=False)}")
                        healed = healed or to_healed
                    else:
                        end_xy = (round(xy[0] + step.delta_x, 2), round(xy[1] + step.delta_y, 2))
                    is_closed_loop = (step.action == "servo_drag") or bool((step.selector or {}).get("closed_loop", False))
                    # Jev pre-review guard: NEVER spawn external HUD window during closed-loop drag (prevents focus loss while mouseDown is held!)
                    if self.aim_overlay and not is_closed_loop:
                        show_hud_ring(self.driver, xy[0], xy[1], label="拖拽起点", duration_ms=180, radius=18.0, mode="aim")
                    if hasattr(self.driver, "inject_drag"):
                        self.held_inputs.mark_down("mouse", "left", target=bound_win_id)
                        try:
                            try:
                                self.driver.inject_drag(
                                    xy[0], xy[1], end_xy[0], end_xy[1], duration_ms=step.duration_ms, closed_loop=is_closed_loop
                                )
                            except TypeError:
                                self.driver.inject_drag(xy[0], xy[1], end_xy[0], end_xy[1], duration_ms=step.duration_ms)
                            self.held_inputs.mark_up("mouse", "left")
                        finally:
                            if self.held_inputs.snapshot() and hasattr(self.driver, "release_held_input"):
                                self.held_inputs.release_all(self.driver.release_held_input)
                    else:
                        raise RuntimeError(f"Driver '{getattr(self.driver, 'platform_name', '')}' does not implement inject_drag")

                elif xy is not None and step.action in ("click", "double_click", "right_click", "type_text", "paste_text"):
                    is_bg_drv = bool(getattr(self.driver, "background_mode", False))
                    bg_ax_handled = False
                    matched_ax_node = match_ui_node(ui_nodes, step.selector or {}, action=step.action) if (is_bg_drv and strategy == "ui_tree") else None
                    if self.ax_only:
                        sel_role_l = str(step.selector.get('role') or '').strip().lower()
                        exact = [n for n in ui_nodes if n.name == step.selector.get('name', '') and n.enabled
                                 and n.role == step.selector.get('role')]
                        if not exact and sel_role_l in _CLICKABLE_ROLE_ALIASES and step.selector.get('name'):
                            exact = [
                                n for n in ui_nodes
                                if n.name == step.selector.get('name', '') and n.enabled
                                and n.role.lower() in _CLICKABLE_ROLE_ALIASES
                            ]
                        if (
                            len(exact) > 1
                            and step.action == 'click'
                            and hasattr(self.driver, 'can_perform_background_ax_action')
                        ):
                            actionable = [
                                n for n in exact
                                if self.driver.can_perform_background_ax_action(n.node_id)
                            ]
                            if len(actionable) == 1:
                                exact = actionable
                                matched_ax_node = actionable[0]
                        if len(exact) != 1 or matched_ax_node != exact[0] or healed:
                            raise RuntimeError('ERR_BG_FOCUS_NOT_ACQUIRED: ambiguous AX control')
                        if step.action in ('type_text', 'paste_text'):
                            if (matched_ax_node.role not in ('textfield', 'searchfield') or step.secret_env
                                    or not step.text or not self.driver.perform_background_ax_set_value(
                                        matched_ax_node.node_id, step.text)):
                                raise RuntimeError('ERR_BG_FOCUS_NOT_ACQUIRED: cannot set AX value')
                            side_effect_dispatched = True
                            strategy = 'bg_ax_set_value'
                            bg_ax_handled = True
                            step_text_already_sent = True
                    if (
                        is_bg_drv
                        and matched_ax_node is not None
                        and step.action == "click"
                        and hasattr(self.driver, "perform_background_ax_click")
                    ):
                        if self.driver.perform_background_ax_click(matched_ax_node.node_id):
                            side_effect_dispatched = True
                            strategy = "bg_ax_press"
                            bg_ax_handled = True
                        elif getattr(self.driver, "last_ax_attempted", False):
                            # The API returned non-zero after accepting AXOpen
                            # (Finder observed -25205 with a real navigation).
                            # It is an executed, unverified attempt, not a no-op.
                            side_effect_dispatched = True

                    if self.ax_only and not bg_ax_handled:
                        detail = str(getattr(self.driver, 'last_ax_error', '') or '').replace('\n', ' ')[:180]
                        raise RuntimeError(
                            'ERR_BG_FOCUS_NOT_ACQUIRED: AX action unavailable' + (f' [{detail}]' if detail else '')
                        )
                    if not bg_ax_handled:
                        use_atomic = (
                            is_bg_drv
                            and bool(getattr(self.driver, "atomic_restore_fallback", False))
                            and hasattr(self.driver, "snapshot_user_desktop_state")
                        )
                        if use_atomic and hasattr(self.driver, "wait_for_user_hid_idle"):
                            self.driver.wait_for_user_hid_idle()
                        atomic_snap = self.driver.snapshot_user_desktop_state() if use_atomic else None
                        try:
                            if use_atomic:
                                self.driver.background_mode = False
                                if self.target_app:
                                    self.driver.focus_app(self.target_app)
                            if self.aim_overlay:
                                show_hud_ring(
                                    driver=self.driver,
                                    lx=xy[0],
                                    ly=xy[1],
                                    label=target_label[:16],
                                    duration_ms=220,
                                    radius=20.0,
                                    mode="aim",
                                    blocking=False,
                                )
                            btn = "right" if step.action == "right_click" else "left"
                            cnt = 2 if step.action == "double_click" else 1
                            pre_click_frame = cur_frame
                            self.driver.inject_click(xy[0], xy[1], button=btn, click_count=cnt)
                            if step.action in ("type_text", "paste_text"):
                                need_roi_guard = (
                                    bool(step.secret_env and bool((step.selector or {}).get("require_focus_change", False)))
                                    or (is_bg_drv and not use_atomic and getattr(self.driver, "platform_name", "") == "macos")
                                )
                                if need_roi_guard:
                                    time.sleep(0.045)
                                    post_click_frame = self.driver.capture_frame(app_name=self.target_app)
                                    roi_diff = _roi_max_pixel_diff(pre_click_frame, post_click_frame, xy[0], xy[1])
                                    if roi_diff < 10:
                                        self.driver.inject_click(xy[0], xy[1], button="left", click_count=1)
                                        time.sleep(0.055)
                                        post_click_frame2 = self.driver.capture_frame(app_name=self.target_app)
                                        roi_diff2 = _roi_max_pixel_diff(pre_click_frame, post_click_frame2, xy[0], xy[1])
                                        if roi_diff2 < 6 and step.secret_env and bool((step.selector or {}).get("require_focus_change", False)):
                                            raise RuntimeError(
                                                f"TRIP_INPUT_FOCUS_NOT_ACQUIRED: refused to type secret into unverified field at ({xy[0]},{xy[1]})"
                                            )
                                        # P0 Anti-Mis-Send Guardrail: in pure background_mode (without Qt atomic_restore), if clicking the target
                                        # input box produced ZERO visual focus change (e.g. WeChat Qt6 ignores CGEventPostToPid mouse clicks!),
                                        # NEVER blindly inject keyboard events into whatever previous chat/field had focus!
                                        if roi_diff2 < 6 and is_bg_drv and not use_atomic and getattr(self.driver, "platform_name", "") == "macos":
                                            if self.auto_escalate_focus and hasattr(self.driver, "focus_app"):
                                                # Zero-Config Smart Hybrid Fallback: automatically escalate non-AX/Qt window to foreground focus instead of failing!
                                                self.driver.background_mode = False
                                                if self.target_app:
                                                    self.driver.focus_app(self.target_app)
                                                    time.sleep(0.06)
                                                self.driver.inject_click(xy[0], xy[1], button="left", click_count=1)
                                                time.sleep(0.04)
                                            else:
                                                raise RuntimeError(
                                                    "ERR_BG_FOCUS_NOT_ACQUIRED: 目标窗口（如微信 Qt 应用）未响应纯后台鼠标切焦点，已阻止盲打输入以防误发到当前窗口；请开启「Qt归还」或关闭「后台免抢」后重试"
                                                )
                                else:
                                    time.sleep(0.085)
                                is_auto_clear_app = bool(
                                    step.action == "paste_text"
                                    and not step.secret_env
                                    and self.target_app
                                    and re.search(
                                        r"(wechat|微信|dingtalk|钉钉|feishu|飞书|lark|slack|chrome|safari|edge|arc|brave|firefox|tabbit|页问|chromium)",
                                        self.target_app,
                                        flags=re.IGNORECASE,
                                    )
                                    and (step.selector or {}).get("clear_before_type") is not False
                                )
                                if (
                                    bool((step.selector or {}).get("clear_before_type", False))
                                    or is_auto_clear_app
                                    or "搜索" in str(step.selector or "")
                                    or "search" in str(step.selector or "").lower()
                                ):
                                    import sys as _sys
                                    p_nm = getattr(self.driver, "platform_name", "")
                                    mod = "cmd" if (p_nm == "macos" or (p_nm in ("tabbit", "web") and _sys.platform == "darwin")) else "ctrl"
                                    self._assert_target_frontmost_before_keyboard(allow_system_overlay=spotlight_opened_in_chunk)
                                    self.driver.send_hotkey([mod, "a"])
                                    time.sleep(0.045)
                                    self.driver.send_hotkey(["backspace"])
                                    time.sleep(0.045)
                                payload_val = ""
                                is_secret = False
                                if step.secret_env:
                                    is_secret = True
                                    payload_val = os.environ.get(step.secret_env, "")
                                    if not payload_val:
                                        raise RuntimeError(f"secret_env '{step.secret_env}' is empty or unset")
                                elif step.text is not None:
                                    payload_val = step.text
                                self._assert_target_frontmost_before_keyboard(allow_system_overlay=spotlight_opened_in_chunk)
                                if is_secret or step.action == "type_text":
                                    self.driver.type_unicode_direct(payload_val)
                                else:
                                    self.driver.paste_unicode_text(payload_val)
                                if (
                                    not self.qa_mode
                                    and self.target_app
                                    and cur_frame is not None
                                    and xy[1] <= (cur_frame.logical_origin_y + cur_frame.logical_h * 0.22)
                                    and re.search(r"(wechat|微信|dingtalk|钉钉|feishu|飞书|lark)", self.target_app, flags=re.IGNORECASE)
                                    and step.settle_ms < 420
                                ):
                                    step = dataclasses.replace(step, settle_ms=420)
                                # Mark text already dispatched inside atomic window
                                step_text_already_sent = True
                            else:
                                step_text_already_sent = False
                        finally:
                            # Always hand background_mode back, even when the
                            # snapshot failed: a stuck False silently disables
                            # the no-steal guarantee for the rest of the run.
                            if use_atomic:
                                self.driver.background_mode = True
                                if atomic_snap is not None:
                                    self.driver.restore_user_desktop_state(atomic_snap)

                if step.action in ("type_text", "paste_text") and not step_text_already_sent:
                    if self.ax_only:
                        raise RuntimeError('ERR_BG_FOCUS_NOT_ACQUIRED: refusal to send unbound text')
                    payload_val = ""
                    is_secret = False
                    if step.secret_env:
                        is_secret = True
                        payload_val = os.environ.get(step.secret_env, "")
                        if not payload_val:
                            raise RuntimeError(f"secret_env '{step.secret_env}' is empty or unset")
                    elif step.text is not None:
                        payload_val = step.text

                    ax_val_done = False
                    if (
                        not is_secret
                        and bool(getattr(self.driver, "background_mode", False))
                        and strategy == "ui_tree"
                        and hasattr(self.driver, "perform_background_ax_set_value")
                    ):
                        m_node = match_ui_node(ui_nodes, step.selector or {}, action=step.action)
                        if m_node is not None and self.driver.perform_background_ax_set_value(m_node.node_id, payload_val):
                            strategy = "bg_ax_set_value"
                            ax_val_done = True
                    if not ax_val_done:
                        use_atomic_txt = (
                            bool(getattr(self.driver, "background_mode", False))
                            and bool(getattr(self.driver, "atomic_restore_fallback", False))
                            and hasattr(self.driver, "snapshot_user_desktop_state")
                        )
                        txt_snap = self.driver.snapshot_user_desktop_state() if use_atomic_txt else None
                        try:
                            if use_atomic_txt:
                                self.driver.background_mode = False
                                if self.target_app:
                                    self.driver.focus_app(self.target_app)
                            self._assert_target_frontmost_before_keyboard(allow_system_overlay=spotlight_opened_in_chunk)
                            # When pasting into a focused active element (e.g. after Command+F or Tab into password box), select-all + backspace first so retries NEVER append duplicate text!
                            if strategy == "focused_active_element" and not is_secret and step.action == "paste_text":
                                import sys as _sys
                                p_nm = getattr(self.driver, "platform_name", "")
                                mod = "cmd" if (p_nm == "macos" or (p_nm in ("tabbit", "web") and _sys.platform == "darwin")) else "ctrl"
                                self.driver.send_hotkey([mod, "a"])
                                time.sleep(0.04)
                                self.driver.send_hotkey(["backspace"])
                                time.sleep(0.04)
                            if is_secret or step.action == "type_text":
                                # IME-proof & clipboard-manager-free injection for secrets/ASCII!
                                self.driver.type_unicode_direct(payload_val)
                            else:
                                self.driver.paste_unicode_text(payload_val)
                        finally:
                            if use_atomic_txt:
                                self.driver.background_mode = True
                                if txt_snap is not None:
                                    self.driver.restore_user_desktop_state(txt_snap)
                        # Give local search popovers (WeChat/DingTalk/Feishu) 420ms to populate '联系人' before next frame capture!
                        if not self.qa_mode and self.target_app and re.search(r"(wechat|微信|dingtalk|钉钉|feishu|飞书|lark)", self.target_app, flags=re.IGNORECASE):
                            if strategy == "focused_active_element" or step.settle_ms < 420:
                                step = ActionStep(
                                    step_id=step.step_id, action=step.action, selector=step.selector, to_selector=step.to_selector,
                                    delta_x=step.delta_x, delta_y=step.delta_y, duration_ms=step.duration_ms, text=step.text,
                                    secret_env=step.secret_env, keys=step.keys, expected_change=step.expected_change,
                                    risk_hint=step.risk_hint, settle_ms=max(step.settle_ms, 420), max_macro_settle_ms=step.max_macro_settle_ms,
                                )

                dispatch_ms = round((time.perf_counter() - t_disp0) * 1000.0, 2)
                t_settle0 = time.perf_counter()
                # Signal 2b: Unexpected Foreground Window Hijack Check (skipped when driver runs in background_mode)
                is_bg = bool(getattr(self.driver, "background_mode", False))
                post_state = self.driver.read_pointer_and_active_window()
                post_matches_target = False
                if self.target_app and post_state.active_app:
                    try:
                        from drivers.macos_driver import expand_macos_app_aliases
                        t_aliases = expand_macos_app_aliases(self.target_app)
                    except Exception:
                        t_aliases = (str(self.target_app).lower(),)
                    pa_low = post_state.active_app.lower()
                    post_matches_target = any(al == pa_low or al in pa_low or pa_low in al for al in t_aliases)
                if (
                    not is_bg
                    and not step.expect_window_change
                    and not post_matches_target
                    and expected_active_app
                    and post_state.active_app
                    and expected_active_app.lower() not in post_state.active_app.lower()
                    and post_state.active_app.lower() not in expected_active_app.lower()
                ):
                    cb = f"TRIP_WINDOW_HIJACK({expected_active_app}->{post_state.active_app})"
                    cur_frame = self.driver.capture_frame(app_name=self.target_app)
                    d_after = cur_frame.dhash64
                    delta = hamming_distance64(d_before, d_after)
                else:
                    if post_matches_target and post_state.active_app:
                        expected_active_app = post_state.active_app
                    pre_act_frame = cur_frame
                    cur_frame, d_after, delta, cb = self._settle_and_measure_delta(step, d_before, prev_frame=cur_frame)
                    if self.ax_only and cb.startswith("TRIP_UNEXPECTED_MACRO_JUMP"):
                        # Pixel-change thresholds guard blind coordinate clicks.
                        # An exact named AX control may legitimately navigate a
                        # whole window (dHash changes all 64 bits). The next
                        # observation validates the resulting semantic state.
                        cb = "NONE"
                    if (
                        is_bg and not self.ax_only
                        and step.action in ("click", "double_click")
                        and getattr(self.driver, "platform_name", "") == "macos"
                        and step.expected_change not in ("none", "")
                        and delta == 0
                        and _frame_small_region_pixel_diff(pre_act_frame, cur_frame) < 4
                        and xy is not None
                    ):
                        # If bg_ax_press was a 0-pixel no-op, first try background physical click; if still 0-pixel and auto_escalate_focus, focus & click!
                        if strategy == "bg_ax_press":
                            self.driver.inject_click(xy[0], xy[1], button=("right" if step.action == "right_click" else "left"), click_count=(2 if step.action == "double_click" else 1))
                            cur_frame, d_after, delta, cb = self._settle_and_measure_delta(step, d_before, prev_frame=pre_act_frame)
                        if (
                            self.auto_escalate_focus
                            and delta == 0
                            and _frame_small_region_pixel_diff(pre_act_frame, cur_frame) < 4
                            and hasattr(self.driver, "focus_app")
                        ):
                            self.driver.background_mode = False
                            if self.target_app:
                                self.driver.focus_app(self.target_app)
                                time.sleep(0.08)
                            baseline_state = self.driver.read_pointer_and_active_window()
                            expected_active_app = baseline_state.active_app
                            self.driver.inject_click(xy[0], xy[1], button=("right" if step.action == "right_click" else "left"), click_count=(2 if step.action == "double_click" else 1))
                            cur_frame, d_after, delta, cb = self._settle_and_measure_delta(step, d_before, prev_frame=pre_act_frame)
                    if step.expect_window_change and post_state.active_app:
                        expected_active_app = post_state.active_app
                app_settle_ms = round((time.perf_counter() - t_settle0) * 1000.0, 2)

                step_snap = ""
                if evidence_dir is not None and cur_frame is not None and not cur_frame.privacy_masked:
                    steps_dir = evidence_dir / "steps"
                    steps_dir.mkdir(parents=True, exist_ok=True)
                    sp = steps_dir / f"{idx + 1:02d}_{step.step_id}.jpg"
                    sp.write_bytes(cur_frame.image_bytes)
                    step_snap = f"steps/{sp.name}"

                if (
                    step.expect_modal
                    or (step.expected_change == "macro" and delta > 0)
                    or safety.decision == "FORCE_CHUNK_BOUNDARY"
                    or has_chunk_boundary_verb(target_label, step.risk_hint)
                ):
                    ui_nodes = self.driver.dump_ui_tree(app_name=self.target_app)
                    ui_tree_fresh = True
                elif delta > 0:
                    ui_tree_fresh = False

                traces.append(
                    StepTrace(
                        step_id=step.step_id,
                        action=step.action,
                        executed=True,
                        ok=(cb == "NONE"),
                        locator_strategy=strategy,
                        healed=healed,
                        target_logical_xy=xy,
                        latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                        dhash_before=d_before,
                        dhash_after=d_after,
                        dhash_delta=delta,
                        circuit_breaker=cb,
                        safety_gate=safety.decision,
                        clocks_ms={
                            "grounding_ms": grounding_ms,
                            "safety_ms": safety_ms,
                            "dispatch_ms": dispatch_ms,
                            "app_settle_ms": app_settle_ms,
                        },
                        frame_snapshot=step_snap,
                    )
                )
                if cb != "NONE":
                    circuit_events.append(f"{cb}@{step.step_id}")
                    break

            except Exception as exc:
                err_safe = redact_secrets(str(exc), secrets)
                if "ERR_BG_FOCUS_NOT_ACQUIRED" in err_safe:
                    circuit_events.append(f"{err_safe}@{step.step_id}")
                if self.ax_only and side_effect_dispatched:
                    # The AX action was already delivered. Never downgrade it to
                    # executed=False: callers might retry a non-idempotent action
                    # after a transient post-action capture/readback error.
                    circuit_events.append(
                        f"ERR_BG_FOCUS_NOT_ACQUIRED:post_action_unverified@{step.step_id}"
                    )
                traces.append(
                    StepTrace(
                        step_id=step.step_id,
                        action=step.action,
                        executed=bool(self.ax_only and side_effect_dispatched),
                        ok=False,
                        locator_strategy=strategy,
                        healed=healed,
                        target_logical_xy=xy,
                        latency_ms=round((time.perf_counter() - step_t0) * 1000.0, 2),
                        circuit_breaker=("ERR_BG_FOCUS_NOT_ACQUIRED_POST_ACTION" if self.ax_only and side_effect_dispatched else ""),
                        error=err_safe,
                    )
                )
                break

        # Final terminal re-observation (Gate QA-2)
        t_ver_cap0 = time.perf_counter()
        reuse_post = (
            pure_ax_declarative
            or (
                not self.qa_mode
                and not assertions
                and evidence_dir is None
                and traces
                and traces[-1].executed
                and traces[-1].ok
                and cur_frame is not None
            )
        )
        final_frame: Optional[FramePacket] = cur_frame if reuse_post else self.driver.capture_frame(app_name=self.target_app)
        if final_frame is not None:
            self.last_observed_frame = final_frame
        final_cap_ms = round((time.perf_counter() - t_ver_cap0) * 1000.0, 2)
        if evidence_dir is not None and final_frame is not None and not final_frame.privacy_masked:
            after_p = evidence_dir / "frame_after.png"
            with Image.open(io.BytesIO(final_frame.image_bytes)) as _im_a:
                _im_a.save(after_p, format="PNG")
            evidence_paths["frame_after"] = f"file://{after_p.resolve()}"

        t_ver0 = time.perf_counter()
        assertion_results = self.evaluate_reobserve_assertions(
            assertions=assertions,
            initial_frame=initial_frame,
            final_frame=final_frame,
        )
        verify_ms = round((time.perf_counter() - t_ver0) * 1000.0, 2)

        duration_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        executed_count = sum(1 for tr in traces if tr.executed)
        effective_cpm = round((executed_count / max(0.001, duration_ms / 1000.0)) * 60.0, 1) if executed_count else 0.0
        six_clocks = {
            "capture_ms": round(init_capture_ms + final_cap_ms, 2),
            "grounding_ms": round(sum(float(tr.clocks_ms.get("grounding_ms", 0.0)) for tr in traces), 2),
            "safety_ms": round(sum(float(tr.clocks_ms.get("safety_ms", 0.0)) for tr in traces), 2),
            "dispatch_ms": round(sum(float(tr.clocks_ms.get("dispatch_ms", 0.0)) for tr in traces), 2),
            "app_settle_ms": round(sum(float(tr.clocks_ms.get("app_settle_ms", 0.0)) for tr in traces), 2),
            "verify_ms": verify_ms,
        }

        raw_record = {
            "platform": getattr(self.driver, "platform_name", "unknown"),
            "background_mode": bool(getattr(self.driver, "background_mode", False)),
            "permission_mode": self.permission_mode,
            "scene_profile": self.scene_profile,
            "qa_mode": self.qa_mode,
            "strict_qa": self.strict_qa,
            "window_logical_bounds": (
                [
                    round(final_frame.logical_origin_x, 2),
                    round(final_frame.logical_origin_y, 2),
                    round(final_frame.logical_w, 2),
                    round(final_frame.logical_h, 2),
                ]
                if final_frame is not None
                else [0.0, 0.0, 0.0, 0.0]
            ),
            "required_step_count": sum(1 for s in steps if s.required),
            "total_step_count": len(steps),
            "executed_step_count": executed_count,
            "duration_ms": duration_ms,
            "effective_actions_per_min": effective_cpm,
            "six_clocks_ms": six_clocks,
            "circuit_breaker_events": circuit_events,
            "step_trace": [tr.to_dict(secrets) for tr in traces],
            "assertions": assertion_results,
            "evidence": evidence_paths,
        }
        verdict = verify_execution_record(raw_record)
        raw_record.update(verdict)

        if evidence_dir is not None:
            trace_p = evidence_dir / "execution_record.json"
            trace_p.write_text(json.dumps(raw_record, ensure_ascii=False, indent=2), encoding="utf-8")
            raw_record["evidence"]["execution_record"] = f"file://{trace_p.resolve()}"

        return raw_record

    def _settle_and_measure_delta(
        self,
        step: ActionStep,
        d_before: int,
        prev_frame: Optional[FramePacket] = None,
    ) -> Tuple[FramePacket, int, int, str]:
        """Bounded micro-poll visual guard (combines dHash64 + small-region pixel max-diff to avoid false dead-click trips)."""
        is_dynamic = self.scene_profile in ("dynamic_canvas_60fps", "dynamic", "game_qa", "game_pilot")
        if step.expected_change == "macro" and self.qa_mode and not is_dynamic:
            deadline = time.perf_counter() + max(0.05, step.max_macro_settle_ms / 1000.0)
            poll_s = 0.025
            frame = self.driver.capture_frame(app_name=self.target_app)
            delta = hamming_distance64(d_before, frame.dhash64)
            changed_px = _frame_small_region_pixel_diff(prev_frame, frame) if delta == 0 else 999
            while delta < 1 and changed_px < 12 and time.perf_counter() < deadline:
                time.sleep(poll_s)
                frame = self.driver.capture_frame(app_name=self.target_app)
                delta = hamming_distance64(d_before, frame.dhash64)
                changed_px = _frame_small_region_pixel_diff(prev_frame, frame) if delta == 0 else 999
            if delta == 0 and changed_px < 12 and step.action in ("click", "double_click"):
                return frame, frame.dhash64, delta, "TRIP_DEAD_CLICK"
            return frame, frame.dhash64, max(delta, 1 if changed_px >= 12 else 0), "NONE"

        time.sleep(max(0.015, step.settle_ms / 1000.0))
        frame = self.driver.capture_frame(app_name=self.target_app)
        delta = hamming_distance64(d_before, frame.dhash64)
        changed_px = _frame_small_region_pixel_diff(prev_frame, frame) if delta == 0 else 999
        eff_delta = max(delta, 1 if changed_px >= 6 else 0)
        if not is_dynamic and step.expected_change == "micro" and delta > 28:
            return frame, frame.dhash64, eff_delta, f"TRIP_UNEXPECTED_MACRO_JUMP(dhash_delta={delta})"
        return frame, frame.dhash64, eff_delta, "NONE"

    def evaluate_reobserve_assertions(
        self,
        assertions: Sequence[ReobserveAssertion],
        initial_frame: FramePacket,
        final_frame: FramePacket,
    ) -> List[Dict[str, Any]]:
        if not assertions:
            return []
        tree_kinds = ("ui_tree_contains", "ui_tree_not_contains", "ui_text_contains", "ui_text_not_contains")
        needs_tree = any(a.kind in tree_kinds for a in assertions)
        live_tree = self.driver.dump_ui_tree(app_name=self.target_app) if needs_tree else []
        ocr_kinds = ("ocr_contains", "ocr_not_contains", "text_present")
        needs_ocr = any(a.kind in ocr_kinds for a in assertions)
        if needs_ocr and hasattr(self.driver, "invalidate_ocr_cache"):
            self.driver.invalidate_ocr_cache()
        ocr_cache_by_roi: Dict[Any, List[Any]] = {}

        def _get_live_ocr(roi_norm: Optional[Tuple[float, float, float, float]] = None) -> List[Any]:
            key = tuple(round(float(v), 4) for v in roi_norm) if roi_norm and len(roi_norm) == 4 else None
            if key in ocr_cache_by_roi:
                return ocr_cache_by_roi[key]
            if hasattr(self.driver, "dump_ocr_boxes"):
                try:
                    boxes = self.driver.dump_ocr_boxes(app_name=self.target_app, roi_norm=key)
                except TypeError:
                    boxes = self.driver.dump_ocr_boxes(app_name=self.target_app)
            else:
                fb_nodes = live_tree if live_tree else self.driver.dump_ui_tree(app_name=self.target_app)
                boxes = extract_ocr_boxes_from_frame(final_frame, fallback_ui_nodes=fb_nodes)
            ocr_cache_by_roi[key] = boxes
            return boxes

        win_state = self.driver.read_pointer_and_active_window()

        results: List[Dict[str, Any]] = []
        for a in assertions:
            passed = False
            observed = ""
            if a.kind in ("ui_tree_contains", "ui_text_contains"):
                want = a.expected.strip().lower()
                role_f = (a.role or "").strip().lower()
                hits = [
                    n for n in live_tree
                    if (not role_f or n.role.lower() == role_f) and want in n.name.lower()
                ]
                passed = len(hits) > 0
                observed = f"matched_nodes={len(hits)} sample={hits[0].name[:50]}" if hits else f"not_found_in_{len(live_tree)}_nodes"
            elif a.kind in ("ui_tree_not_contains", "ui_text_not_contains"):
                want = a.expected.strip().lower()
                role_f = (a.role or "").strip().lower()
                hits = [
                    n for n in live_tree
                    if (not role_f or n.role.lower() == role_f) and want in n.name.lower()
                ]
                passed = len(hits) == 0
                observed = "absent_as_expected" if passed else f"still_present={hits[0].name[:50]}"
            elif a.kind in ("ocr_contains", "text_present"):
                live_ocr = _get_live_ocr(a.roi_norm)
                q = _normalize_ocr_token(a.expected)
                hits_o = [b for b in live_ocr if q in _normalize_ocr_token(b.text)]
                passed = len(hits_o) > 0
                observed = f"matched_ocr={hits_o[0].text[:50]}" if hits_o else f"not_found_in_{len(live_ocr)}_ocr_boxes"
            elif a.kind == "ocr_not_contains":
                live_ocr = _get_live_ocr(a.roi_norm)
                q = _normalize_ocr_token(a.expected)
                hits_o = [b for b in live_ocr if q in _normalize_ocr_token(b.text)]
                passed = len(hits_o) == 0
                observed = "ocr_absent_as_expected" if passed else f"ocr_still_present={hits_o[0].text[:50]}"
            elif a.kind == "window_title_contains":
                wins = self.driver.list_windows()
                want = a.expected.strip().lower()
                # Anti-false-green: check ONLY the frontmost/active window (or frontmost matching target_app window), NEVER arbitrary background windows!
                scoped_titles: List[str] = []
                if self.target_app:
                    t_low = self.target_app.lower()
                    for w in wins:
                        if t_low in w.app_name.lower() or t_low in w.title.lower():
                            if w.title:
                                scoped_titles.append(w.title)
                            break
                if not scoped_titles and win_state.active_title:
                    scoped_titles.append(win_state.active_title)
                if not scoped_titles:
                    for w in wins:
                        if w.is_frontmost and w.title:
                            scoped_titles.append(w.title)
                            break
                matched_t = [t for t in scoped_titles if want in t.lower()]
                passed = len(matched_t) > 0
                observed = f"matched_active_title={matched_t[0][:60]}" if matched_t else f"active_titles={scoped_titles[:2]}"
            elif a.kind == "frame_dhash_changed":
                delta = hamming_distance64(initial_frame.dhash64, final_frame.dhash64)
                passed = delta >= a.min_delta
                observed = f"dhash_delta={delta}(min={a.min_delta})"
            elif a.kind == "frame_non_blank":
                ok_nb, detail = frame_is_non_blank(final_frame.image_bytes)
                passed = ok_nb and not final_frame.privacy_masked
                observed = detail if not final_frame.privacy_masked else f"privacy_masked:{final_frame.mask_reason}"
            elif a.kind == "canvas_edge_connected":
                s_from = ActionStep("_from", "hover", dict(a.from_selector or {}))
                s_to = ActionStep("_to", "hover", dict(a.to_selector or {}))
                pt_from, st_from, _, _ = resolve_step_target(s_from, live_tree, final_frame, driver=self.driver, target_app=self.target_app)
                pt_to, st_to, _, _ = resolve_step_target(s_to, live_tree, final_frame, driver=self.driver, target_app=self.target_app)
                if pt_from is None or pt_to is None:
                    passed = False
                    observed = f"endpoint_unmatched(from={st_from},to={st_to})"
                else:
                    passed, observed = verify_canvas_edge_connected(final_frame, pt_from, pt_to)
            elif a.kind == "template_present":
                tpl_src = a.template_path or a.expected
                tpl_m = match_template_patch(final_frame, str(tpl_src), min_ncc=float(a.min_confidence or 0.78))
                passed = tpl_m is not None
                observed = f"matched_ncc={tpl_m[2]}@({tpl_m[0]},{tpl_m[1]})" if tpl_m is not None else f"template_not_found(min={a.min_confidence})"
            else:
                passed = False
                observed = f"unsupported_assertion_kind:{a.kind}"

            results.append(
                {
                    "assertion_id": a.assertion_id,
                    "kind": a.kind,
                    "expected": a.expected,
                    "must_pass": a.must_pass,
                    "passed": passed,
                    "observed": observed,
                }
            )
        return results

    @staticmethod
    def _build_abort_report(
        status: str,
        attribution: str,
        reason: str,
        traces: Sequence[StepTrace],
        assertions: Sequence[Dict[str, Any]],
        duration_ms: float,
        evidence_paths: Dict[str, str],
    ) -> Dict[str, Any]:
        return {
            "status": status,
            "attribution": attribution,
            "verdict_reason": reason,
            "duration_ms": round(duration_ms, 2),
            "step_trace": [dataclasses.asdict(t) for t in traces],
            "assertions": list(assertions),
            "evidence": evidence_paths,
        }


def verify_execution_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Gate QA-4: Standalone Zero-Trust Verifier recomputing 5-State Verdict + 6-Class Attribution.

    Never trusts runner-claimed status; audits raw `step_trace` + `assertions` + `circuit_breaker_events`.
    """
    qa_mode = bool(record.get("qa_mode", True))
    strict_qa = bool(record.get("strict_qa", True))
    req_steps = int(record.get("required_step_count", 0))
    traces: List[Dict[str, Any]] = record.get("step_trace") or []
    assertions: List[Dict[str, Any]] = record.get("assertions") or []

    # Check human takeover or safety gate block
    for tr in traces:
        cb = str(tr.get("circuit_breaker", "NONE"))
        if cb == "ABORT_HUMAN_TAKEOVER":
            return {
                "status": "REVIEW",
                "attribution": "REVIEW_REQUIRED",
                "verdict_reason": f"human_mouse_takeover_aborted@{tr.get('step_id')}",
            }
        if cb.startswith("LIVE_STEER_"):
            return {
                "status": "REVIEW",
                "attribution": "REVIEW_REQUIRED",
                "verdict_reason": f"live_steer_interrupted({cb})@{tr.get('step_id')}:{tr.get('error')}",
            }
        if cb == "SAFETY_GATE_BLOCKED":
            return {
                "status": "REVIEW",
                "attribution": "REVIEW_REQUIRED",
                "verdict_reason": f"safety_gate_paused_for_human_confirm@{tr.get('step_id')}:{tr.get('error')}",
            }
        err_txt = str(tr.get("error", ""))
        if "ERR_BG_FOCUS_NOT_ACQUIRED" in err_txt:
            return {
                "status": "REVIEW",
                "attribution": "REVIEW_REQUIRED",
                "verdict_reason": err_txt[:220],
            }
        if "ENV_" in err_txt or "permission" in err_txt.lower() or "not connected" in err_txt.lower():
            return {
                "status": "ERROR",
                "attribution": "ENV_UNSTABLE",
                "verdict_reason": f"environment_or_driver_error@{tr.get('step_id')}:{err_txt[:120]}",
            }

    # Gate QA-1: Every required step MUST have executed=True, ok=True, and locator_strategy != "none"
    if req_steps > 0 and len(traces) < req_steps:
        return {
            "status": "FAIL",
            "attribution": "BUG_UI",
            "verdict_reason": f"incomplete_execution(executed_traces={len(traces)} < required={req_steps})",
        }

    unmatched = [
        tr.get("step_id")
        for tr in traces
        if not tr.get("executed") or tr.get("locator_strategy") == "none" or not tr.get("ok")
    ]
    if unmatched:
        return {
            "status": "FAIL",
            "attribution": "BUG_UI",
            "verdict_reason": f"step_execution_or_circuit_failure:{','.join(str(x) for x in unmatched)}",
        }

    if qa_mode and len(traces) == 0:
        return {
            "status": "FAIL",
            "attribution": "REVIEW_REQUIRED",
            "verdict_reason": "zero_steps_executed_cannot_pass",
        }

    # Gate QA-2: QA mode mandates >= 1 live terminal re-observation assertion, and all must_pass must succeed
    if qa_mode:
        if not assertions:
            return {
                "status": "REVIEW",
                "attribution": "REVIEW_REQUIRED",
                "verdict_reason": "missing_reobserve_assertions_in_qa_mode",
            }
        failed_must = [a.get("assertion_id") for a in assertions if a.get("must_pass", True) and not a.get("passed")]
        if failed_must:
            return {
                "status": "FAIL",
                "attribution": "BUG_UI",
                "verdict_reason": f"reobserve_assertions_failed:{','.join(str(x) for x in failed_must)}",
            }

    # Gate QA-3: Self-healed locator drift visibility
    healed_steps = [tr.get("step_id") for tr in traces if tr.get("healed")]
    if healed_steps and qa_mode and strict_qa:
        return {
            "status": "REVIEW",
            "attribution": "REVIEW_REQUIRED",
            "verdict_reason": f"UI_LOCATOR_DRIFT_HEALED:{','.join(str(x) for x in healed_steps)}",
        }

    return {
        "status": "PASS",
        "attribution": "NONE",
        "verdict_reason": (
            f"verified_pass(steps={len(traces)},assertions={len(assertions)},healed={len(healed_steps)})"
        ),
    }
