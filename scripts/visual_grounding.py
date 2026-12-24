#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-Resident-RAM Pure-Vision Grounding Engine for Unlabeled Canvas & Creative Apps.

Closes the zero-shot visual manipulation gap on pure-canvas / custom-rendered software
(video editors, image editors, mind-maps, games, custom Qt/Skia/WebGL canvases) where
accessibility trees and text OCR return 0 nodes:

  1. `detect_pure_vision_marks`: <15ms pure-RAM 2D gradient connected-component & IoU NMS
     detector finding unlabeled tool icons, timeline playheads, color swatches, and canvas
     handles (`#1..#N`) with 0 MB model weights and 0 disk writes.
  2. `render_som_annotated_frame`: overlays high-contrast `#1..#N` Set-of-Marks badges
     onto an in-memory JPEG copy for VLM action planning (`selector: {"som_id": N}`).
  3. `crop_zoom_micro_grid` + `resolve_grid_cell_to_logical`: 2-stage Coarse-to-Fine 4x
     Lanczos ROI zoom with translucent `A1..H8` (`8x8`) micro-grid & sub-cell `[0..1]`
     crosshairs, shrinking VLM coordinate error from `+-25px` down to `+-1.5px`.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import io
import re
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFilter

from protocol import FramePacket, flat_image_data


@dataclass
class VisualMark:
    mark_id: int
    frame_bounds: Tuple[int, int, int, int]        # (x, y, w, h) in FramePacket pixels
    logical_bounds: Tuple[float, float, float, float]  # (lx, ly, lw, lh) in OS logical coords
    salience: float

    @property
    def logical_center(self) -> Tuple[float, float]:
        lx, ly, lw, lh = self.logical_bounds
        return round(lx + lw / 2.0, 2), round(ly + lh / 2.0, 2)

    def to_compact_dict(self) -> Dict[str, object]:
        return {
            "som_id": self.mark_id,
            "logical_center": list(self.logical_center),
            "logical_size": [round(self.logical_bounds[2], 1), round(self.logical_bounds[3], 1)],
        }


@dataclass
class ZoomGridCrop:
    image_bytes: bytes
    crop_frame_origin: Tuple[float, float]  # (x0, y0) in original FramePacket pixels
    crop_frame_size: Tuple[float, float]    # (cw, ch) in original FramePacket pixels
    zoomed_size: Tuple[int, int]            # (zw, zh) of upscaled output JPEG
    grid_n: int                             # default 8 -> A..H columns, 1..8 rows


def _box_iou(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / float(max(1, union))


def detect_pure_vision_marks(
    frame: Optional[FramePacket],
    max_marks: int = 48,
    edge_threshold: int = 34,
    min_center_dist_px: float = 14.0,
) -> List[VisualMark]:
    """Detect distinct unlabeled visual controls/icons/handles on `frame` in pure RAM (<15ms)."""
    if frame is None or not frame.image_bytes or frame.privacy_masked or frame.frame_w < 32 or frame.frame_h < 32:
        return []

    with Image.open(io.BytesIO(frame.image_bytes)) as raw_im:
        gray = raw_im.convert("L")
        fw, fh = gray.size
        # Downsample to ~1/2 grid for fast connected-component edge clustering (<10ms on M2)
        step = 2 if max(fw, fh) <= 1400 else 3
        gw, gh = max(16, fw // step), max(16, fh // step)
        small = gray.resize((gw, gh), Image.Resampling.BILINEAR)
        edges = small.filter(ImageFilter.FIND_EDGES)
        epx = flat_image_data(edges)

    visited = bytearray(gw * gh)
    raw_boxes: List[Tuple[float, Tuple[int, int, int, int]]] = []

    # 8-neighbor BFS over high-gradient cells
    neighbors = ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1))
    for gy in range(1, gh - 1):
        row_off = gy * gw
        for gx in range(1, gw - 1):
            idx = row_off + gx
            if visited[idx] or epx[idx] < edge_threshold:
                continue
            q = deque([(gx, gy)])
            visited[idx] = 1
            min_x = max_x = gx
            min_y = max_y = gy
            energy_sum = 0
            count = 0
            while q:
                cx, cy = q.popleft()
                val = epx[cy * gw + cx]
                energy_sum += val
                count += 1
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy
                for dx, dy in neighbors:
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < gw and 0 <= ny < gh:
                        nidx = ny * gw + nx
                        if not visited[nidx] and epx[nidx] >= edge_threshold:
                            visited[nidx] = 1
                            q.append((nx, ny))

            if count < 4:
                continue
            bx = min_x * step
            by = min_y * step
            bw = (max_x - min_x + 1) * step
            bh = (max_y - min_y + 1) * step
            # Icon / slider handle / swatch / tool-button geometric filter (reject huge background panels & tiny 2px noise)
            if bw < 10 or bh < 10 or bw > int(fw * 0.28) or bh > int(fh * 0.22):
                continue
            aspect = bw / float(max(1, bh))
            if aspect < 0.18 or aspect > 6.5:
                continue
            salience = (energy_sum / float(count)) * min(2.2, (count ** 0.35))
            raw_boxes.append((salience, (bx, by, bw, bh)))

    # IoU NMS + minimum center distance de-cluttering (Jev pre-review safeguard)
    raw_boxes.sort(key=lambda item: item[0], reverse=True)
    kept: List[Tuple[float, Tuple[int, int, int, int]]] = []
    min_d2 = min_center_dist_px * min_center_dist_px
    for sal, box in raw_boxes:
        cx = box[0] + box[2] / 2.0
        cy = box[1] + box[3] / 2.0
        conflict = False
        for _, kbox in kept:
            if _box_iou(box, kbox) > 0.28:
                conflict = True
                break
            kcx = kbox[0] + kbox[2] / 2.0
            kcy = kbox[1] + kbox[3] / 2.0
            if (cx - kcx) ** 2 + (cy - kcy) ** 2 < min_d2:
                conflict = True
                break
        if not conflict:
            kept.append((sal, box))
            if len(kept) >= max_marks:
                break

    # Sort spatially in top-to-bottom bands (32px row quantization), left-to-right for stable human/VLM numbering
    kept.sort(key=lambda item: (item[1][1] // 32, item[1][0]))

    sx = frame.logical_w / float(frame.frame_w)
    sy = frame.logical_h / float(frame.frame_h)
    marks: List[VisualMark] = []
    for i, (sal, (bx, by, bw, bh)) in enumerate(kept, start=1):
        lx_0, ly_0 = frame.frame_px_to_logical(bx, by)
        marks.append(
            VisualMark(
                mark_id=i,
                frame_bounds=(bx, by, bw, bh),
                logical_bounds=(lx_0, ly_0, round(bw * sx, 2), round(bh * sy, 2)),
                salience=round(sal, 2),
            )
        )
    return marks


def render_som_annotated_frame(
    frame: FramePacket,
    marks: Optional[Sequence[VisualMark]] = None,
    quality: int = 84,
) -> Tuple[bytes, List[VisualMark]]:
    """Render `#1..#N` Set-of-Marks badges onto an in-memory JPEG copy (0 disk writes)."""
    resolved_marks = list(marks) if marks is not None else detect_pure_vision_marks(frame)
    with Image.open(io.BytesIO(frame.image_bytes)) as raw_im:
        canvas = raw_im.convert("RGB")
        draw = ImageDraw.Draw(canvas)
        fw, fh = canvas.size
        for m in resolved_marks:
            bx, by, bw, bh = m.frame_bounds
            draw.rectangle([bx, by, bx + bw, by + bh], outline=(10, 214, 166), width=2)
            tag = f"{m.mark_id}"
            tw = max(16, len(tag) * 7 + 6)
            th = 14
            tx = max(0, min(fw - tw, bx))
            ty = by - th if by >= th else min(fh - th, by + bh)
            draw.rectangle([tx, ty, tx + tw, ty + th], fill=(16, 20, 28), outline=(10, 214, 166), width=1)
            draw.text((tx + 3, ty + 1), tag, fill=(255, 230, 80))

        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=quality)
        return buf.getvalue(), resolved_marks


def crop_zoom_micro_grid(
    frame: FramePacket,
    roi_norm_cx: float,
    roi_norm_cy: float,
    roi_norm_w: float = 0.25,
    roi_norm_h: float = 0.25,
    upscale: int = 4,
    grid_n: int = 8,
    quality: int = 88,
) -> ZoomGridCrop:
    """Crop a `[0..1]` normalized ROI from `frame`, upscale `4x`, and overlay an `A1..H8` micro-grid ruler in RAM."""
    grid_n = max(2, min(12, int(grid_n)))
    upscale = max(2, min(8, int(upscale)))
    fw, fh = float(frame.frame_w), float(frame.frame_h)

    cw = max(24.0, min(fw, roi_norm_w * fw))
    ch = max(24.0, min(fh, roi_norm_h * fh))
    cx = max(0.0, min(fw, roi_norm_cx * fw))
    cy = max(0.0, min(fh, roi_norm_cy * fh))

    x0 = max(0.0, min(fw - cw, cx - cw / 2.0))
    y0 = max(0.0, min(fh - ch, cy - ch / 2.0))
    ix0, iy0 = int(round(x0)), int(round(y0))
    ix1, iy1 = min(frame.frame_w, max(ix0 + 8, int(round(x0 + cw)))), min(frame.frame_h, max(iy0 + 8, int(round(y0 + ch))))
    actual_cw = float(ix1 - ix0)
    actual_ch = float(iy1 - iy0)

    with Image.open(io.BytesIO(frame.image_bytes)) as raw_im:
        sub = raw_im.convert("RGB").crop((ix0, iy0, ix1, iy1))
        zw = max(160, int(round(actual_cw * upscale)))
        zh = max(160, int(round(actual_ch * upscale)))
        zoomed = sub.resize((zw, zh), Image.Resampling.LANCZOS).convert("RGBA")

        overlay = Image.new("RGBA", (zw, zh), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        cell_w = zw / float(grid_n)
        cell_h = zh / float(grid_n)

        for i in range(1, grid_n):
            gx = int(round(i * cell_w))
            gy = int(round(i * cell_h))
            odraw.line([(gx, 0), (gx, zh)], fill=(0, 230, 180, 120), width=1)
            odraw.line([(0, gy), (zw, gy)], fill=(0, 230, 180, 120), width=1)

        for r in range(grid_n):
            for c in range(grid_n):
                col_chr = chr(ord("A") + c)
                lbl = f"{col_chr}{r + 1}"
                lx_cell = int(round(c * cell_w)) + 3
                ly_cell = int(round(r * cell_h)) + 2
                odraw.rectangle([lx_cell - 1, ly_cell, lx_cell + len(lbl) * 6 + 3, ly_cell + 11], fill=(12, 16, 24, 155))
                odraw.text((lx_cell + 1, ly_cell), lbl, fill=(255, 238, 120, 235))
                # Sub-cell center crosshair tick (0.5, 0.5)
                mcx = int(round((c + 0.5) * cell_w))
                mcy = int(round((r + 0.5) * cell_h))
                odraw.line([(mcx - 3, mcy), (mcx + 3, mcy)], fill=(255, 90, 60, 140), width=1)
                odraw.line([(mcx, mcy - 3), (mcx, mcy + 3)], fill=(255, 90, 60, 140), width=1)

        composed = Image.alpha_composite(zoomed, overlay).convert("RGB")
        buf = io.BytesIO()
        composed.save(buf, format="JPEG", quality=quality)

    return ZoomGridCrop(
        image_bytes=buf.getvalue(),
        crop_frame_origin=(float(ix0), float(iy0)),
        crop_frame_size=(actual_cw, actual_ch),
        zoomed_size=(zw, zh),
        grid_n=grid_n,
    )


_GRID_CELL_RE = re.compile(r"^([A-Za-z])(\d{1,2})$")


def resolve_grid_cell_to_logical(
    frame: FramePacket,
    crop: ZoomGridCrop,
    cell: str,
    sub_u: float = 0.5,
    sub_v: float = 0.5,
) -> Tuple[float, float]:
    """Map micro-grid cell (e.g. `'D5'` + `sub_u=0.5, sub_v=0.5`) back to exact OS logical coordinates."""
    m = _GRID_CELL_RE.match((cell or "").strip())
    if not m:
        raise ValueError(f"Invalid micro-grid cell '{cell}' (expected e.g. 'A1'..'H8')")
    col_idx = ord(m.group(1).upper()) - ord("A")
    row_idx = int(m.group(2)) - 1
    if not (0 <= col_idx < crop.grid_n and 0 <= row_idx < crop.grid_n):
        raise ValueError(f"Grid cell '{cell}' out of range for {crop.grid_n}x{crop.grid_n} grid")
    u = max(0.0, min(1.0, float(sub_u)))
    v = max(0.0, min(1.0, float(sub_v)))

    x0, y0 = crop.crop_frame_origin
    cw, ch = crop.crop_frame_size
    fx = x0 + ((col_idx + u) / float(crop.grid_n)) * cw
    fy = y0 + ((row_idx + v) / float(crop.grid_n)) * ch
    return frame.frame_px_to_logical(fx, fy)


# Strictly READ-ONLY Web Canvas / SVG Diagram Scene-Graph Introspection Probe (AntV X6/G6, LogicFlow, bpmn-js, Konva, Fabric, SVG)
CANVAS_SCENE_GRAPH_READONLY_JS = r"""
(function collectCanvasSceneNodes(out, maxN) {
  try {
    // 1. SVG / ForeignObject Diagram Nodes (AntV X6, bpmn-js .djs-element, LogicFlow .lf-node-content, JointJS)
    const svgNodes = document.querySelectorAll('.x6-node, .djs-element, .lf-node-content, g[data-cell-id], g[data-element-id], svg g.node');
    for (const gn of svgNodes) {
      if (out.length >= maxN) break;
      const r = gn.getBoundingClientRect();
      if (r.width < 6 || r.height < 6 || r.right <= 0 || r.bottom <= 0 || r.left >= window.innerWidth || r.top >= window.innerHeight) continue;
      const lbl = ((gn.textContent || gn.getAttribute('data-label') || gn.getAttribute('aria-label') || gn.getAttribute('data-element-id') || '') + '').replace(/\s+/g, ' ').trim();
      if (!lbl || lbl.length > 100) continue;
      out.push({
        role: 'canvas_node',
        name: lbl,
        bounds: [Math.round(r.left * 10) / 10, Math.round(r.top * 10) / 10, Math.round(r.width * 10) / 10, Math.round(r.height * 10) / 10],
        enabled: true,
        focused: false
      });
    }
    // 2. SVG Connection Ports (X6 .x6-port-body, LogicFlow .lf-node-anchor, JointJS [port])
    const svgPorts = document.querySelectorAll('.x6-port-body, .lf-node-anchor, [port], circle[data-port]');
    let portIdx = 0;
    for (const pt of svgPorts) {
      if (out.length >= maxN || portIdx >= 40) break;
      const r = pt.getBoundingClientRect();
      if (r.width < 3 || r.height < 3 || r.left < 0 || r.top < 0 || r.right > window.innerWidth || r.bottom > window.innerHeight) continue;
      const host = pt.closest('.x6-node, g[data-cell-id], .djs-element');
      const hostName = host ? ((host.textContent || host.getAttribute('data-cell-id') || '') + '').replace(/\s+/g, ' ').trim().slice(0, 40) : 'node';
      const portAttr = pt.getAttribute('port') || pt.getAttribute('data-port') || pt.getAttribute('port-group') || String(++portIdx);
      out.push({
        role: 'canvas_port',
        name: `${hostName}:${portAttr}`,
        bounds: [Math.round(r.left * 10) / 10, Math.round(r.top * 10) / 10, Math.round(r.width * 10) / 10, Math.round(r.height * 10) / 10],
        enabled: true,
        focused: false
      });
    }
    // 3. Pure HTML5 <canvas> In-Memory Engines (Konva.stages, Fabric.js __canvas, global __OMNI_SCENE_NODES__ hook)
    if (window.Konva && Array.isArray(window.Konva.stages)) {
      for (const st of window.Konva.stages) {
        const cEl = st.container && st.container();
        if (!cEl) continue;
        const cr = cEl.getBoundingClientRect();
        const shapes = st.find ? st.find('Text, Label, Group') : [];
        for (const sh of shapes) {
          if (out.length >= maxN) break;
          const txt = (typeof sh.text === 'function' ? sh.text() : (sh.attrs && (sh.attrs.name || sh.attrs.id))) || '';
          const clean = String(txt).replace(/\s+/g, ' ').trim();
          if (!clean) continue;
          const br = sh.getClientRect ? sh.getClientRect() : null;
          if (!br || br.width < 4 || br.height < 4) continue;
          out.push({
            role: 'canvas_node',
            name: clean.slice(0, 80),
            bounds: [Math.round((cr.left + br.x) * 10) / 10, Math.round((cr.top + br.y) * 10) / 10, Math.round(br.width * 10) / 10, Math.round(br.height * 10) / 10],
            enabled: true,
            focused: false
          });
        }
      }
    }
    for (const cv of document.querySelectorAll('canvas')) {
      const cr = cv.getBoundingClientRect();
      if (cr.width < 20 || cr.height < 20) continue;
      const fab = cv.__canvas;
      if (fab && typeof fab.getObjects === 'function') {
        for (const obj of fab.getObjects()) {
          if (out.length >= maxN) break;
          const nm = String(obj.text || obj.name || obj.id || '').replace(/\s+/g, ' ').trim();
          if (!nm) continue;
          const br = typeof obj.getBoundingRect === 'function' ? obj.getBoundingRect() : null;
          if (!br || br.width < 4) continue;
          out.push({
            role: 'canvas_node',
            name: nm.slice(0, 80),
            bounds: [Math.round((cr.left + br.left) * 10) / 10, Math.round((cr.top + br.top) * 10) / 10, Math.round(br.width * 10) / 10, Math.round(br.height * 10) / 10],
            enabled: true,
            focused: false
          });
        }
      }
    }
  } catch (_) {}
})(out, maxN);
"""


def _ncc_patch_score(
    img_px: Sequence[int],
    img_w: int,
    ox: int,
    oy: int,
    tpl_zero: Sequence[float],
    tpl_norm: float,
    tw: int,
    th: int,
) -> float:
    if tpl_norm <= 1e-6:
        return 0.0
    patch_vals: List[int] = []
    for ty in range(th):
        row_base = (oy + ty) * img_w + ox
        patch_vals.extend(img_px[row_base: row_base + tw])
    n = len(patch_vals)
    mean_p = sum(patch_vals) / float(n)
    num = 0.0
    den_p = 0.0
    for pv, tv in zip(patch_vals, tpl_zero):
        dp = pv - mean_p
        num += dp * tv
        den_p += dp * dp
    if den_p <= 1e-6:
        return 0.0
    return num / ((den_p ** 0.5) * tpl_norm)


def match_template_patch(
    frame: Optional[FramePacket],
    template_source: bytes | str,
    min_ncc: float = 0.78,
) -> Optional[Tuple[float, float, float]]:
    """Pure-RAM 2-stage Coarse-to-Fine Normalized Cross-Correlation (NCC) template locator (0 ML weights).

    Returns `(logical_center_x, logical_center_y, best_ncc_score)` when `best_ncc >= min_ncc`, else `None`.
    """
    import math
    from pathlib import Path

    if frame is None or not frame.image_bytes or frame.privacy_masked:
        return None
    if isinstance(template_source, (str, Path)):
        tp = Path(template_source).expanduser()
        if not tp.is_file():
            return None
        tpl_bytes = tp.read_bytes()
    else:
        tpl_bytes = bytes(template_source)
    if not tpl_bytes:
        return None

    with Image.open(io.BytesIO(frame.image_bytes)) as f_im, Image.open(io.BytesIO(tpl_bytes)) as t_im:
        f_gray = f_im.convert("L")
        t_gray = t_im.convert("L")
        fw, fh = f_gray.size
        tw, th = t_gray.size
        if tw < 6 or th < 6 or tw > fw or th > fh:
            return None

        # Coarse 2x pass when template >= 16x16 for <20ms speed on 8GB M2
        scale = 2 if (tw >= 16 and th >= 16 and fw >= 120 and fh >= 120) else 1
        if scale > 1:
            cf = f_gray.resize((fw // scale, fh // scale), Image.Resampling.BILINEAR)
            ct = t_gray.resize((max(6, tw // scale), max(6, th // scale)), Image.Resampling.BILINEAR)
        else:
            cf, ct = f_gray, t_gray

        cfw, cfh = cf.size
        ctw, cth = ct.size
        cf_px = flat_image_data(cf)
        ct_px = flat_image_data(ct)
        ct_mean = sum(ct_px) / float(len(ct_px))
        ct_zero = [v - ct_mean for v in ct_px]
        ct_norm = math.sqrt(sum(v * v for v in ct_zero))
        if ct_norm <= 1e-6:
            return None

        stride = 2 if (ctw >= 32 and cth >= 32 and cfw - ctw > 80 and cfh - cth > 80) else 1
        peaks: List[Tuple[float, int, int]] = []
        for cy in range(0, cfh - cth + 1, stride):
            for cx in range(0, cfw - ctw + 1, stride):
                sc = _ncc_patch_score(cf_px, cfw, cx, cy, ct_zero, ct_norm, ctw, cth)
                if sc >= min_ncc * 0.45:
                    peaks.append((sc, cx * scale, cy * scale))
        if not peaks:
            return None
        peaks.sort(key=lambda x: x[0], reverse=True)

        # Fine 1x pixel refinement around top-6 coarse peaks
        f_px = flat_image_data(f_gray)
        t_px = flat_image_data(t_gray)
        t_mean = sum(t_px) / float(len(t_px))
        t_zero = [v - t_mean for v in t_px]
        t_norm = math.sqrt(sum(v * v for v in t_zero))

        best_sc = -1.0
        best_xy = (0, 0)
        pad = scale * stride + 2
        for _, px0, py0 in peaks[:6]:
            for fy in range(max(0, py0 - pad), min(fh - th, py0 + pad) + 1):
                for fx in range(max(0, px0 - pad), min(fw - tw, px0 + pad) + 1):
                    sc_f = _ncc_patch_score(f_px, fw, fx, fy, t_zero, t_norm, tw, th)
                    if sc_f > best_sc:
                        best_sc = sc_f
                        best_xy = (fx, fy)

        if best_sc < float(min_ncc):
            return None
        cx_px = best_xy[0] + tw / 2.0
        cy_px = best_xy[1] + th / 2.0
        lx, ly = frame.frame_px_to_logical(cx_px, cy_px)
        return lx, ly, round(best_sc, 4)


def discover_hover_tooltips(
    driver: object,
    out_lexicon_path: object,
    app_name: Optional[str] = None,
    toolbar_roi_norm: Optional[Sequence[float]] = None,
    max_icons: int = 18,
    hover_ms: int = 320,
) -> Dict[str, object]:
    """Non-destructively hover unlabeled `som_id` toolbar icons to build an offline `visual_lexicon.json`.

    Jev Safety Guardrails Enforced:
      1. Strictly 0 clicks and 0 keystrokes (`inject_hover` only).
      2. Checks `not frame.privacy_masked` and `driver.check_human_takeover()` before every hover.
      3. Parks cursor at safe neutral corner `(origin_x + 4, origin_y + 4)` between hovers and in `finally`
         so hover-triggered dropdowns/popovers dismiss cleanly.
    """
    import base64
    import json
    import time
    from pathlib import Path
    from ocr_engine import extract_ocr_boxes_from_frame
    from protocol import compute_dhash64_from_pil

    max_icons = max(1, min(24, int(max_icons)))
    lex_path = Path(str(out_lexicon_path)).expanduser().resolve()
    base_frame: FramePacket = getattr(driver, "capture_frame")(app_name=app_name)
    if base_frame.privacy_masked:
        return {"ok": False, "reason": f"privacy_masked:{base_frame.mask_reason}", "entries": []}

    marks = detect_pure_vision_marks(base_frame, max_marks=64)
    if toolbar_roi_norm and len(toolbar_roi_norm) == 4:
        rx0, ry0, rw, rh = [float(v) for v in toolbar_roi_norm]
        fw, fh = float(base_frame.frame_w), float(base_frame.frame_h)
        marks = [
            m for m in marks
            if (rx0 * fw) <= (m.frame_bounds[0] + m.frame_bounds[2] / 2.0) <= ((rx0 + rw) * fw)
            and (ry0 * fh) <= (m.frame_bounds[1] + m.frame_bounds[3] / 2.0) <= ((ry0 + rh) * fh)
        ]
    marks = marks[:max_icons]

    park_x = round(base_frame.logical_origin_x + 4.0, 2)
    park_y = round(base_frame.logical_origin_y + 4.0, 2)
    entries: List[Dict[str, object]] = []
    aborted_reason = ""

    with Image.open(io.BytesIO(base_frame.image_bytes)) as b_im:
        base_rgb = b_im.convert("RGB")
        base_gray = base_rgb.convert("L")
        base_px = flat_image_data(base_gray)
        fw, fh = base_gray.size

    is_bg_only = bool(getattr(driver, "background_mode", False))

    # Zero-Mouse Background Extraction (AX tree + Local Neural OCR): 0px cursor movement, works on occluded windows!
    if is_bg_only:
        seen_labels: set = set()
        try:
            ax_nodes = getattr(driver, "dump_ui_tree")(app_name=app_name, max_nodes=160) if hasattr(driver, "dump_ui_tree") else []
        except Exception:
            ax_nodes = []

        def _crop_entry_from_logical(lbl: str, lb: Tuple[float, float, float, float], src_tag: str) -> None:
            key = (lbl.strip().lower(), int(round(lb[0] / 12.0)), int(round(lb[1] / 12.0)))
            if not lbl.strip() or key in seen_labels or len(entries) >= max_icons * 3:
                return
            seen_labels.add(key)
            rel_x = (lb[0] - base_frame.logical_origin_x) / max(1.0, base_frame.logical_w)
            rel_y = (lb[1] - base_frame.logical_origin_y) / max(1.0, base_frame.logical_h)
            rel_w = lb[2] / max(1.0, base_frame.logical_w)
            rel_h = lb[3] / max(1.0, base_frame.logical_h)
            ix0 = max(0, min(fw - 4, int(round(rel_x * fw)) - 2))
            iy0 = max(0, min(fh - 4, int(round(rel_y * fh)) - 2))
            ix1 = max(ix0 + 4, min(fw, int(round((rel_x + rel_w) * fw)) + 2))
            iy1 = max(iy0 + 4, min(fh, int(round((rel_y + rel_h) * fh)) + 2))
            icon_crop = base_rgb.crop((ix0, iy0, ix1, iy1))
            pbuf = io.BytesIO()
            icon_crop.save(pbuf, format="PNG")
            entries.append(
                {
                    "label": lbl.strip()[:80],
                    "source": src_tag,
                    "dhash64_hex": f"{compute_dhash64_from_pil(icon_crop):016x}",
                    "logical_bounds_at_discovery": [round(float(v), 1) for v in lb],
                    "patch_size": list(icon_crop.size),
                    "patch_png_b64": base64.b64encode(pbuf.getvalue()).decode("ascii"),
                }
            )

        for n in ax_nodes:
            if getattr(n, "role", "") in ("window", "sheet"):
                continue
            nm = str(getattr(n, "name", "") or "").strip()
            nb = getattr(n, "bounds", None)
            if nm and nb and len(nb) == 4 and nb[2] >= 6 and nb[3] >= 6:
                _crop_entry_from_logical(nm, tuple(nb), f"ax:{getattr(n, 'role', 'node')}")

        if len(entries) < 8:
            try:
                ocr_boxes = extract_ocr_boxes_from_frame(base_frame, driver=driver, app_name=app_name)
            except TypeError:
                ocr_boxes = extract_ocr_boxes_from_frame(base_frame)
            except Exception:
                ocr_boxes = []
            for ob in ocr_boxes:
                if ob.text and ob.text.strip():
                    _crop_entry_from_logical(ob.text.strip(), ob.logical_bounds, "vision_ocr")

        payload = {
            "schema": "omni-ui-pilot.visual-lexicon.v1",
            "mode": "zero_mouse_background_ax_ocr",
            "target_app": app_name or "frontmost",
            "entry_count": len(entries),
            "mouse_moved_px": 0.0,
            "aborted_reason": "" if entries else "ZERO_LEXICON_ENTRIES: 未在目标窗口提取到有效控件或文本词条",
            "entries": entries,
        }
        lex_path.parent.mkdir(parents=True, exist_ok=True)
        lex_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "ok": len(entries) > 0,
            "mode": "zero_mouse_background_ax_ocr",
            "mouse_moved_px": 0.0,
            "entry_count": len(entries),
            "learned_count": len(entries),
            "reason": "" if entries else "ZERO_LEXICON_ENTRIES: 未在目标窗口提取到有效控件或文本词条",
            "lexicon_path": f"file://{lex_path}",
            "entries": [{"label": e["label"], "source": e["source"], "bounds": e["logical_bounds_at_discovery"]} for e in entries[:30]],
        }

    try:
        for m in marks:
            if hasattr(driver, "check_human_takeover"):
                took, reason = getattr(driver, "check_human_takeover")()
                if took:
                    aborted_reason = f"ABORT_HUMAN_TAKEOVER:{reason}"
                    break
            lx, ly = m.logical_center
            if hasattr(driver, "inject_hover"):
                getattr(driver, "inject_hover")(lx, ly)
            time.sleep(max(0.05, float(hover_ms) / 1000.0))

            hov_frame: FramePacket = getattr(driver, "capture_frame")(app_name=app_name)
            if hov_frame.privacy_masked:
                aborted_reason = f"privacy_masked_mid_sweep:{hov_frame.mask_reason}"
                break

            # Detect newly appeared Tooltip diff bounding box (ignoring tiny 6px cursor region around icon center)
            with Image.open(io.BytesIO(hov_frame.image_bytes)) as h_im:
                hov_rgb = h_im.convert("RGB")
                hov_gray = hov_rgb.convert("L")
                if hov_gray.size != (fw, fh):
                    hov_gray = hov_gray.resize((fw, fh), Image.Resampling.BILINEAR)
                    hov_rgb = hov_rgb.resize((fw, fh), Image.Resampling.BILINEAR)
                hov_px = flat_image_data(hov_gray)

            icx = m.frame_bounds[0] + m.frame_bounds[2] // 2
            icy = m.frame_bounds[1] + m.frame_bounds[3] // 2
            dmin_x, dmin_y, dmax_x, dmax_y = fw, fh, -1, -1
            changed_cnt = 0
            for py in range(0, fh, 2):
                roff = py * fw
                for px in range(0, fw, 2):
                    if abs(px - icx) <= 8 and abs(py - icy) <= 8:
                        continue
                    if abs(hov_px[roff + px] - base_px[roff + px]) >= 26:
                        changed_cnt += 1
                        if px < dmin_x:
                            dmin_x = px
                        if px > dmax_x:
                            dmax_x = px
                        if py < dmin_y:
                            dmin_y = py
                        if py > dmax_y:
                            dmax_y = py

            tooltip_text = ""
            if changed_cnt >= 12 and dmax_x > dmin_x and dmax_y > dmin_y:
                cx0 = max(0, dmin_x - 10)
                cy0 = max(0, dmin_y - 10)
                cx1 = min(fw, dmax_x + 12)
                cy1 = min(fh, dmax_y + 12)
                tip_crop = hov_rgb.crop((cx0, cy0, cx1, cy1))
                tbuf = io.BytesIO()
                tip_crop.save(tbuf, format="PNG")
                tip_fp = FramePacket(
                    image_bytes=tbuf.getvalue(),
                    mime_type="image/png",
                    frame_w=tip_crop.size[0],
                    frame_h=tip_crop.size[1],
                    logical_origin_x=0.0,
                    logical_origin_y=0.0,
                    logical_w=float(tip_crop.size[0]),
                    logical_h=float(tip_crop.size[1]),
                    scale_factor=1.0,
                    dhash64=compute_dhash64_from_pil(tip_crop),
                    timestamp_ms=hov_frame.timestamp_ms,
                )
                ocr_boxes = extract_ocr_boxes_from_frame(tip_fp)
                tooltip_text = " ".join(b.text.strip() for b in ocr_boxes if b.text.strip()).strip()

            if tooltip_text:
                bx, by, bw, bh = m.frame_bounds
                ix0, iy0 = max(0, bx - 2), max(0, by - 2)
                ix1, iy1 = min(fw, bx + bw + 2), min(fh, by + bh + 2)
                icon_crop = base_rgb.crop((ix0, iy0, ix1, iy1))
                pbuf = io.BytesIO()
                icon_crop.save(pbuf, format="PNG")
                entries.append(
                    {
                        "label": tooltip_text,
                        "som_id_at_discovery": m.mark_id,
                        "dhash64_hex": f"{compute_dhash64_from_pil(icon_crop):016x}",
                        "logical_bounds_at_discovery": list(m.logical_bounds),
                        "patch_size": list(icon_crop.size),
                        "patch_png_b64": base64.b64encode(pbuf.getvalue()).decode("ascii"),
                    }
                )

            # Park pointer to neutral safe corner so popover/tooltip dismisses before next icon
            if hasattr(driver, "inject_hover"):
                getattr(driver, "inject_hover")(park_x, park_y)
            time.sleep(0.08)
    finally:
        if hasattr(driver, "inject_hover"):
            try:
                getattr(driver, "inject_hover")(park_x, park_y)
            except Exception:
                pass

    if not aborted_reason and len(entries) == 0:
        aborted_reason = "ZERO_LEXICON_ENTRIES: 悬停扫面完成但未发现任何工具栏提示词条"

    payload = {
        "schema": "omni-ui-pilot.visual-lexicon.v1",
        "mode": "foreground_hover_sweep",
        "target_app": app_name or "frontmost",
        "entry_count": len(entries),
        "aborted_reason": aborted_reason,
        "entries": entries,
    }
    lex_path.parent.mkdir(parents=True, exist_ok=True)
    lex_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "ok": (not bool(aborted_reason)) and len(entries) > 0,
        "entry_count": len(entries),
        "learned_count": len(entries),
        "reason": aborted_reason,
        "aborted_reason": aborted_reason,
        "lexicon_file": f"file://{lex_path}",
        "labels": [e["label"] for e in entries],
    }


def resolve_from_visual_lexicon(
    frame: Optional[FramePacket],
    lexicon_path: object,
    label_query: str,
    min_ncc: float = 0.76,
) -> Optional[Tuple[float, float, float, str]]:
    """Locate a learned unlabeled icon on `frame` using its saved `visual_lexicon.json` template patch."""
    import base64
    import json
    from pathlib import Path

    if frame is None or not label_query:
        return None
    lp = Path(str(lexicon_path)).expanduser()
    if not lp.is_file():
        return None
    data = json.loads(lp.read_text(encoding="utf-8"))
    q = label_query.strip().lower()
    candidates = []
    for ent in data.get("entries") or []:
        lbl = str(ent.get("label") or "")
        if lbl.lower() == q:
            candidates.insert(0, ent)
        elif q in lbl.lower():
            candidates.append(ent)

    for ent in candidates:
        b64 = ent.get("patch_png_b64")
        if not b64:
            continue
        hit = match_template_patch(frame, base64.b64decode(str(b64)), min_ncc=min_ncc)
        if hit is not None:
            return hit[0], hit[1], hit[2], str(ent.get("label") or label_query)
    return None


def verify_canvas_edge_connected(
    frame: Optional[FramePacket],
    from_logical_xy: Tuple[float, float],
    to_logical_xy: Tuple[float, float],
    node_pad_ratio: float = 0.18,
    min_corridor_contrast: float = 8.0,
) -> Tuple[bool, str]:
    """Verify a visible connection wire/stroke exists along the corridor between two canvas nodes.

    Catches 'snap-back' false greens where a dragged wire missed the target port by 2px and disappeared!
    """
    import math

    if frame is None or not frame.image_bytes or frame.privacy_masked or frame.logical_w <= 0 or frame.logical_h <= 0:
        return False, "invalid_or_masked_frame"

    sx = frame.frame_w / float(frame.logical_w)
    sy = frame.frame_h / float(frame.logical_h)
    x1 = (from_logical_xy[0] - frame.logical_origin_x) * sx
    y1 = (from_logical_xy[1] - frame.logical_origin_y) * sy
    x2 = (to_logical_xy[0] - frame.logical_origin_x) * sx
    y2 = (to_logical_xy[1] - frame.logical_origin_y) * sy

    dx, dy = x2 - x1, y2 - y1
    dist = math.hypot(dx, dy)
    if dist < 16.0:
        return False, f"endpoints_too_close({dist:.1f}px)"

    ux, uy = dx / dist, dy / dist
    nx, ny = -uy, ux  # Unit normal perpendicular to wire corridor

    with Image.open(io.BytesIO(frame.image_bytes)) as raw_im:
        gray = raw_im.convert("L")
        fw, fh = gray.size
        px = flat_image_data(gray)

    samples = max(16, int(dist * (1.0 - 2.0 * node_pad_ratio) / 3.0))
    active_segments = 0
    total_segments = 0
    contrast_acc = 0.0

    for i in range(samples):
        t = node_pad_ratio + (1.0 - 2.0 * node_pad_ratio) * (i / float(max(1, samples - 1)))
        cx = x1 + dx * t
        cy = y1 + dy * t

        # Background luminance sampled on parallel flanks +-22..26px outside wire corridor
        flank_vals: List[int] = []
        for off in (-25, -22, 22, 25):
            fx = int(round(cx + nx * off))
            fy = int(round(cy + ny * off))
            if 0 <= fx < fw and 0 <= fy < fh:
                flank_vals.append(px[fy * fw + fx])
        if not flank_vals:
            continue
        bg_med = sorted(flank_vals)[len(flank_vals) // 2]

        # Max pixel contrast inside corridor (+-10px band to accommodate slight Bezier/orthogonal bend)
        best_diff = 0.0
        for boff in range(-10, 11, 2):
            bx = int(round(cx + nx * boff))
            by = int(round(cy + ny * boff))
            if 0 <= bx < fw and 0 <= by < fh:
                diff = abs(float(px[by * fw + bx]) - float(bg_med))
                if diff > best_diff:
                    best_diff = diff

        total_segments += 1
        contrast_acc += best_diff
        if best_diff >= min_corridor_contrast:
            active_segments += 1

    if total_segments == 0:
        return False, "corridor_out_of_bounds"
    continuity = active_segments / float(total_segments)
    mean_contrast = contrast_acc / float(total_segments)
    passed = continuity >= 0.45 and mean_contrast >= min_corridor_contrast
    return passed, f"corridor_continuity={continuity:.2f},mean_contrast={mean_contrast:.1f}(min={min_corridor_contrast})"
