#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Universal Controller-Side RAM Frame Neural OCR & 1D Input-Box Geometric Snapping Engine.

Provides zero-disk-churn `OCRBox` extraction, spaced-Chinese character-range center matching
(e.g. `"登录"` matching `"登 录"`), and 1D input-box border snapping (`ocr_input_below` / `ocr_input_right`)
for ANY `FramePacket` streamed from macOS, Windows, Linux/Xinchang, HarmonyOS NEXT, or Tabbit!

Engine Cascade:
  1. Apple Silicon Neural Engine (`Vision.VNRecognizeTextRequest` on `NSData` in RAM, `< 35 ms`, 0 install)
     when controller runs on macOS.
  2. Local `tesseract` CLI (`stdin -> stdout TSV`, 0 temp files) when controller runs on Linux/Windows.
"""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import subprocess
import sys
from typing import Any, List, Optional, Sequence, Tuple

from PIL import Image

from protocol import FramePacket, OCRBox, UINode

try:
    import Foundation
    import Vision
    HAS_APPLE_VISION = True
except ImportError:
    Foundation = None  # type: ignore
    Vision = None  # type: ignore
    HAS_APPLE_VISION = False


def normalize_ocr_token(s: str) -> str:
    return "".join(ch for ch in (s or "") if ch not in " \t\n\r_•*·:：").lower()


def _run_apple_vision_on_bytes(image_bytes: bytes) -> List[Any]:
    if not HAS_APPLE_VISION or not image_bytes or Vision is None or Foundation is None:
        return []
    ns_data = Foundation.NSData.dataWithBytes_length_(image_bytes, len(image_bytes))
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLanguages_(["zh-Hans", "en-US"])
    req.setRecognitionLevel_(getattr(Vision, "VNRequestTextRecognitionLevelAccurate", 0))
    req.setUsesLanguageCorrection_(False)
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(ns_data, None)
    ok, _ = handler.performRequests_error_([req], None)
    if not ok:
        return []
    return list(req.results() or [])


_WINRT_OCR_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await-WinRT($op, $resType) {
  $m = $asTaskGeneric.MakeGenericMethod($resType)
  $t = $m.Invoke($null, @($op))
  $t.Wait(-1) | Out-Null
  return $t.Result
}
[Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine,Windows.Foundation.UniversalApiContract,ContentType=WindowsRuntime] | Out-Null

$b64 = [Console]::In.ReadToEnd().Trim()
if (-not $b64) { Write-Output '[]'; exit 0 }
$bytes = [Convert]::FromBase64String($b64)
$mem = New-Object System.IO.MemoryStream(,$bytes)
$ras = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($mem)
$dec = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bmp = Await-WinRT ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $eng) { Write-Output '[]'; exit 0 }
$res = Await-WinRT ($eng.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
$out = @()
foreach ($ln in $res.Lines) {
  foreach ($w in $ln.Words) {
    $r = $w.BoundingRect
    $out += @{ t = $w.Text; x = $r.X; y = $r.Y; w = $r.Width; h = $r.Height }
  }
}
$out | ConvertTo-Json -Compress
"""


def _extract_winrt_ocr_boxes(frame: FramePacket) -> List[OCRBox]:
    """Zero-install Windows 10/11 built-in WinRT `Windows.Media.Ocr` engine (0 temp files, bounded 8s timeout)."""
    if sys.platform != "win32" or frame.frame_w <= 0 or frame.frame_h <= 0:
        return []
    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
    if not ps_bin:
        return []
    try:
        b64_img = base64.b64encode(frame.image_bytes)
        proc = subprocess.run(
            [ps_bin, "-NoProfile", "-NonInteractive", "-Command", _WINRT_OCR_PS_SCRIPT],
            input=b64_img,
            capture_output=True,
            timeout=8.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return []
        raw = proc.stdout.decode("utf-8", errors="replace").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed = [parsed]
        lx, ly, lw, lh = frame.logical_origin_x, frame.logical_origin_y, frame.logical_w, frame.logical_h
        sx = lw / float(frame.frame_w)
        sy = lh / float(frame.frame_h)
        out: List[OCRBox] = []
        for item in parsed or []:
            txt = str(item.get("t") or "").strip()
            pw, ph = float(item.get("w") or 0.0), float(item.get("h") or 0.0)
            if txt and pw > 1 and ph > 1:
                px, py = float(item.get("x") or 0.0), float(item.get("y") or 0.0)
                out.append(
                    OCRBox(
                        text=txt,
                        logical_bounds=(round(lx + px * sx, 2), round(ly + py * sy, 2), round(pw * sx, 2), round(ph * sy, 2)),
                        confidence=0.92,
                    )
                )
        return out
    except Exception:
        return []


def _extract_rapidocr_boxes(frame: FramePacket) -> List[OCRBox]:
    """Optional `rapidocr_onnxruntime` RAM OCR fallback for Linux/Windows colleagues without tesseract."""
    if frame.frame_w <= 0 or frame.frame_h <= 0:
        return []
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
    except ImportError:
        return []
    try:
        engine = getattr(_extract_rapidocr_boxes, "_cached_engine", None)
        if engine is None:
            engine = RapidOCR()
            setattr(_extract_rapidocr_boxes, "_cached_engine", engine)
        res, _ = engine(frame.image_bytes)
        if not res:
            return []
        lx, ly, lw, lh = frame.logical_origin_x, frame.logical_origin_y, frame.logical_w, frame.logical_h
        sx = lw / float(frame.frame_w)
        sy = lh / float(frame.frame_h)
        out: List[OCRBox] = []
        for quad, txt, conf in res:
            s_txt = str(txt or "").strip()
            if not s_txt or not quad:
                continue
            xs = [float(p[0]) for p in quad]
            ys = [float(p[1]) for p in quad]
            px, py = min(xs), min(ys)
            pw, ph = max(xs) - px, max(ys) - py
            if pw > 1 and ph > 1:
                out.append(
                    OCRBox(
                        text=s_txt,
                        logical_bounds=(round(lx + px * sx, 2), round(ly + py * sy, 2), round(pw * sx, 2), round(ph * sy, 2)),
                        confidence=round(float(conf or 0.85), 3),
                    )
                )
        return out
    except Exception:
        return []


def extract_sidebar_roi_ocr_boxes(
    frame: Optional[FramePacket],
    max_sidebar_logical_w: float = 400.0,
) -> List[OCRBox]:
    """Dedicated high-DPI lossless left-sidebar ROI OCR for messaging search dropdowns (0 disk writes).

    Fixes wide-window (1400pt-1800pt) dark-mode green highlight (`#07C160` on `#252525`) text dropout where
    full-window OCR wastes 75% of neural detector width on the right chat pane and drops 13pt green CJK names.
    """
    if (
        frame is None
        or not getattr(frame, "image_bytes", b"")
        or getattr(frame, "privacy_masked", False)
        or frame.logical_w <= 0
        or frame.logical_h <= 0
    ):
        return []
    try:
        with Image.open(io.BytesIO(frame.image_bytes)) as pil_src:
            rgb = pil_src.convert("RGB")
        lw = float(frame.logical_w)
        lh = float(frame.logical_h)
        crop_w_log = lw if lw <= 520.0 else min(float(max_sidebar_logical_w), lw * 0.38)
        sx = rgb.width / lw
        px_w = max(32, min(rgb.width, int(round(crop_w_log * sx))))
        roi = rgb.crop((0, 0, px_w, rgb.height))
        cur_dpi = roi.width / max(1.0, crop_w_log)
        if cur_dpi < 1.85:
            roi = roi.resize((roi.width * 2, roi.height * 2), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        roi.save(buf, format="PNG")
        roi_fp = FramePacket(
            image_bytes=buf.getvalue(),
            mime_type="image/png",
            frame_w=roi.width,
            frame_h=roi.height,
            logical_origin_x=frame.logical_origin_x,
            logical_origin_y=frame.logical_origin_y,
            logical_w=crop_w_log,
            logical_h=lh,
            scale_factor=round(roi.width / max(1.0, crop_w_log), 3),
            dhash64=0,
            timestamp_ms=frame.timestamp_ms,
        )
        return extract_ocr_boxes_from_frame(roi_fp)
    except Exception:
        return []


def extract_header_roi_ocr_boxes(
    frame: Optional[FramePacket],
    roi_norm: Tuple[float, float, float, float] = (0.16, 0.0, 0.78, 0.12),
) -> List[OCRBox]:
    """Dedicated high-DPI lossless top-header ROI OCR for wide dark-mode chat windows (0 disk writes).

    Prevents full-window Vision OCR on 1500pt+ dark canvases from splitting 2-character CJK chat headers
    (e.g. splitting `'张明'` into `'张'` + `'K'`).
    """
    if (
        frame is None
        or not getattr(frame, "image_bytes", b"")
        or getattr(frame, "privacy_masked", False)
        or frame.logical_w <= 0
        or frame.logical_h <= 0
    ):
        return []
    try:
        with Image.open(io.BytesIO(frame.image_bytes)) as pil_src:
            rgb = pil_src.convert("RGB")
        rx1 = max(0.0, min(0.95, float(roi_norm[0])))
        ry1 = max(0.0, min(0.95, float(roi_norm[1])))
        rx2 = max(rx1 + 0.05, min(1.0, float(roi_norm[2])))
        ry2 = max(ry1 + 0.03, min(1.0, float(roi_norm[3])))
        px1 = int(round(rx1 * rgb.width))
        py1 = int(round(ry1 * rgb.height))
        px2 = max(px1 + 16, int(round(rx2 * rgb.width)))
        py2 = max(py1 + 12, int(round(ry2 * rgb.height)))
        crop = rgb.crop((px1, py1, min(rgb.width, px2), min(rgb.height, py2)))
        sub_lw = max(1.0, (rx2 - rx1) * float(frame.logical_w))
        sub_lh = max(1.0, (ry2 - ry1) * float(frame.logical_h))
        if (crop.width / sub_lw) < 2.8:
            crop = crop.resize((crop.width * 2, crop.height * 2), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        hdr_fp = FramePacket(
            image_bytes=buf.getvalue(),
            mime_type="image/png",
            frame_w=crop.width,
            frame_h=crop.height,
            logical_origin_x=frame.logical_origin_x + rx1 * float(frame.logical_w),
            logical_origin_y=frame.logical_origin_y + ry1 * float(frame.logical_h),
            logical_w=sub_lw,
            logical_h=sub_lh,
            scale_factor=round(crop.width / sub_lw, 3),
            dhash64=0,
            timestamp_ms=frame.timestamp_ms,
        )
        return extract_ocr_boxes_from_frame(hdr_fp)
    except Exception:
        return []


def extract_ocr_boxes_from_frame(
    frame: Optional[FramePacket],
    fallback_ui_nodes: Sequence[UINode] = (),
) -> List[OCRBox]:
    """Extract normalized OS-logical `OCRBox` items from an in-memory `FramePacket` (0 disk writes)."""
    if frame is None or not frame.image_bytes or frame.privacy_masked:
        return [OCRBox(text=n.name, logical_bounds=n.bounds, confidence=0.9) for n in fallback_ui_nodes if n.name]

    lx, ly, lw, lh = frame.logical_origin_x, frame.logical_origin_y, frame.logical_w, frame.logical_h
    boxes: List[OCRBox] = []

    if HAS_APPLE_VISION:
        for obs in _run_apple_vision_on_bytes(frame.image_bytes):
            cands = obs.topCandidates_(3)
            if not cands:
                continue
            txt = str(cands[0].string() or "").strip()
            if not txt:
                continue
            alts = tuple(
                s_alt for c in list(cands)[1:]
                for s_alt in (str(c.string() or "").strip(),)
                if s_alt and s_alt != txt
            )
            bb = obs.boundingBox()
            bx = lx + float(bb.origin.x) * lw
            by = ly + (1.0 - float(bb.origin.y) - float(bb.size.height)) * lh
            bw = float(bb.size.width) * lw
            bh = float(bb.size.height) * lh
            boxes.append(
                OCRBox(
                    text=txt,
                    logical_bounds=(round(bx, 2), round(by, 2), round(bw, 2), round(bh, 2)),
                    confidence=round(float(cands[0].confidence()), 3),
                    alt_texts=alts,
                )
            )

    if not boxes and sys.platform == "win32":
        boxes = _extract_winrt_ocr_boxes(frame)

    if not boxes:
        boxes = _extract_rapidocr_boxes(frame)

    if not boxes:
        tess = shutil.which("tesseract")
        if tess and frame.frame_w > 0 and frame.frame_h > 0:
            proc = subprocess.run(
                [tess, "stdin", "stdout", "-l", "chi_sim+eng", "tsv"],
                input=frame.image_bytes,
                capture_output=True,
                timeout=6.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                sx = lw / float(frame.frame_w)
                sy = lh / float(frame.frame_h)
                for line in proc.stdout.decode("utf-8", errors="replace").splitlines()[1:]:
                    cols = line.split("\t")
                    if len(cols) >= 12 and cols[11].strip():
                        try:
                            px, py, pw, ph = float(cols[6]), float(cols[7]), float(cols[8]), float(cols[9])
                            conf = max(0.0, float(cols[10])) / 100.0
                            if pw > 2 and ph > 2:
                                boxes.append(
                                    OCRBox(
                                        text=cols[11].strip(),
                                        logical_bounds=(
                                            round(lx + px * sx, 2),
                                            round(ly + py * sy, 2),
                                            round(pw * sx, 2),
                                            round(ph * sy, 2),
                                        ),
                                        confidence=round(conf, 3),
                                    )
                                )
                        except ValueError:
                            continue

    # Fuse UI-tree named nodes so controls rendered in accessibility tree are also searchable
    seen = {normalize_ocr_token(b.text) for b in boxes if b.text}
    for n in fallback_ui_nodes:
        tok = normalize_ocr_token(n.name)
        if tok and tok not in seen:
            boxes.append(OCRBox(text=n.name, logical_bounds=n.bounds, confidence=0.95))
            seen.add(tok)

    return boxes


def extract_plain_ocr_text(frame_or_bytes: Any, *, max_chars: int = 2400) -> str:
    """Fast in-RAM Apple Vision / WinRT / RapidOCR plain-text extractor sorted top-to-bottom."""
    if frame_or_bytes is None:
        return ""
    if isinstance(frame_or_bytes, (bytes, bytearray)):
        if HAS_APPLE_VISION:
            items = []
            for obs in _run_apple_vision_on_bytes(bytes(frame_or_bytes)):
                cands = obs.topCandidates_(1)
                if not cands:
                    continue
                t = str(cands[0].string() or "").strip()
                if not t:
                    continue
                bb = obs.boundingBox()
                # Apple Vision y=0 is bottom -> sort descending y (top to bottom), ascending x
                items.append((-round(float(bb.origin.y), 2), float(bb.origin.x), t))
            items.sort(key=lambda x: (x[0], x[1]))
            return "\n".join(x[2] for x in items)[:max_chars]
        return ""
    boxes = extract_ocr_boxes_from_frame(frame_or_bytes)
    if not boxes:
        return ""
    boxes_sorted = sorted(boxes, key=lambda b: (round(b.logical_bounds[1] / 12.0), b.logical_bounds[0]))
    return "\n".join(b.text for b in boxes_sorted if b.text)[:max_chars]


def locate_ocr_text_in_frame(
    frame: Optional[FramePacket],
    query_text: str,
    index: int = 0,
    fallback_ui_nodes: Sequence[UINode] = (),
) -> Optional[Tuple[float, float]]:
    """Character-range sub-box OCR locator on any OS `FramePacket`."""
    q_clean = "".join((query_text or "").split())
    if not q_clean or frame is None or not frame.image_bytes or frame.privacy_masked:
        return None
    lx, ly, lw, lh = frame.logical_origin_x, frame.logical_origin_y, frame.logical_w, frame.logical_h

    if HAS_APPLE_VISION and Foundation is not None:
        pattern = re.compile(r"\s*".join(re.escape(ch) for ch in q_clean), re.IGNORECASE)
        exact_hits: List[Tuple[float, float]] = []
        sub_hits: List[Tuple[float, float]] = []
        for obs in _run_apple_vision_on_bytes(frame.image_bytes):
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            cand = cands[0]
            s = str(cand.string() or "")
            if not s:
                continue
            for m in pattern.finditer(s):
                sub_box_obj, _ = cand.boundingBoxForRange_error_(
                    Foundation.NSMakeRange(m.start(), m.end() - m.start()), None
                )
                bb = sub_box_obj.boundingBox() if sub_box_obj is not None else obs.boundingBox()
                cx = lx + (float(bb.origin.x) + float(bb.size.width) / 2.0) * lw
                cy = ly + (1.0 - float(bb.origin.y) - float(bb.size.height) / 2.0) * lh
                pt = (round(cx, 2), round(cy, 2))
                if normalize_ocr_token(s) == normalize_ocr_token(q_clean):
                    exact_hits.append(pt)
                else:
                    sub_hits.append(pt)
        pool = exact_hits + sub_hits
        if pool:
            return pool[index] if 0 <= index < len(pool) else pool[0]

    boxes = extract_ocr_boxes_from_frame(frame, fallback_ui_nodes=fallback_ui_nodes)
    q_tok = normalize_ocr_token(q_clean)
    exact_b = [b.center for b in boxes if normalize_ocr_token(b.text) == q_tok]
    sub_b = [b.center for b in boxes if q_tok in normalize_ocr_token(b.text)]
    pool_b = exact_b + sub_b
    if not pool_b:
        return None
    return pool_b[index] if 0 <= index < len(pool_b) else pool_b[0]


def locate_input_below_in_frame(
    frame: Optional[FramePacket],
    label_query: str,
    fallback_ui_nodes: Sequence[UINode] = (),
) -> Optional[Tuple[float, float]]:
    """Locate form input box geometrically below `label_query` on any OS `FramePacket`."""
    if frame is None or not frame.image_bytes or frame.privacy_masked:
        return None
    boxes = extract_ocr_boxes_from_frame(frame, fallback_ui_nodes=fallback_ui_nodes)
    want = normalize_ocr_token(label_query)
    if not want:
        return None
    hit: Optional[OCRBox] = None
    for b in boxes:
        if normalize_ocr_token(b.text) == want:
            hit = b
            break
    if hit is None:
        for b in boxes:
            tok = normalize_ocr_token(b.text)
            if want in tok and len(tok) <= len(want) + 6:
                hit = b
                break
    if hit is None:
        return None

    bx, by, bw, bh = hit.logical_bounds
    with Image.open(io.BytesIO(frame.image_bytes)) as raw_im:
        pil_img = raw_im.convert("RGB")
        fw, fh = pil_img.size
        sx = fw / max(1.0, frame.logical_w)
        sy = fh / max(1.0, frame.logical_h)
        label_left_px = int(round((bx - frame.logical_origin_x) * sx))
        label_bot_px = int(round(((by + bh) - frame.logical_origin_y) * sy))
        probe_x = min(fw - 8, max(8, label_left_px + int(round(80.0 * sx))))
        scan_y_start = min(fh - 4, max(1, label_bot_px + int(round(2.0 * sy))))
        scan_y_end = min(fh - 2, label_bot_px + int(round(68.0 * sy)))

        def _lum(y_px: int) -> float:
            r, g, b_c = pil_img.getpixel((probe_x, y_px))
            return (r + g + b_c) / 3.0

        top_y: Optional[int] = None
        bot_y: Optional[int] = None
        for yc in range(scan_y_start, scan_y_end):
            if _lum(yc) < 248.0:
                top_y = yc
                break
        if top_y is not None:
            min_h = max(8, int(round(16.0 * sy)))
            for yi in range(top_y + min_h, scan_y_end):
                if _lum(yi) < 249.0:
                    bot_y = yi
                    break
        center_y_px = (top_y + bot_y) / 2.0 if (top_y is not None and bot_y is not None) else (label_bot_px + 24.0 * sy)
        return (
            round(frame.logical_origin_x + (probe_x / sx), 2),
            round(frame.logical_origin_y + (center_y_px / sy), 2),
        )


def locate_input_right_in_frame(
    frame: Optional[FramePacket],
    label_query: str,
    offset_x_pt: float = 80.0,
    index: int = 0,
    fallback_ui_nodes: Sequence[UINode] = (),
) -> Optional[Tuple[float, float]]:
    if frame is None or not frame.image_bytes or frame.privacy_masked:
        return None
    boxes = extract_ocr_boxes_from_frame(frame, fallback_ui_nodes=fallback_ui_nodes)
    want = normalize_ocr_token(label_query)
    hits: List[Tuple[float, float]] = []
    for b in boxes:
        tok = normalize_ocr_token(b.text)
        if tok == want or want in tok:
            bx, by, bw, bh = b.logical_bounds
            tx = min(frame.logical_origin_x + frame.logical_w - 20.0, bx + bw + offset_x_pt)
            ty = by + bh / 2.0
            hits.append((round(tx, 2), round(ty, 2)))
    if not hits:
        return None
    return hits[index] if 0 <= index < len(hits) else hits[0]
