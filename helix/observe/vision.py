"""Computer-vision reference analysis.

This module extracts *structured, falsifiable* facts from an image: palette,
light/dark mode, layout skeleton, and component hypotheses with confidence and
the evidence that produced them.  A vision LLM, when configured, refines these
hypotheses — but the geometry below is measured, not imagined, so the platform
degrades to "less insightful" rather than "making things up".

Pipeline
--------
1.  normalise + downscale
2.  background estimation (border-modal colour)
3.  foreground mask  → row/column occupancy profiles
4.  chrome detection (top bar, sidebar, footer) from profile geometry
5.  band segmentation of the content area
6.  per-band classification using fill ratio, run statistics, column clustering,
    vertical-structure energy and colour variety
7.  palette extraction (k-means) and accent selection by saturation × frequency
"""
from __future__ import annotations

import io
import math
from typing import Any

import numpy as np
from PIL import Image

MAX_W = 720


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def load_rgb(data: bytes) -> np.ndarray:
    img = Image.open(io.BytesIO(data)).convert("RGB")
    if img.width > MAX_W:
        img = img.resize((MAX_W, max(1, int(img.height * MAX_W / img.width))), Image.LANCZOS)
    return np.asarray(img).astype(np.float32)


def to_hex(c: np.ndarray) -> str:
    r, g, b = (int(max(0, min(255, round(float(v))))) for v in c[:3])
    return f"#{r:02x}{g:02x}{b:02x}"


def luminance(c: np.ndarray) -> float:
    r, g, b = (float(v) / 255 for v in c[:3])

    def lin(x: float) -> float:
        return x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def saturation(c: np.ndarray) -> float:
    mx, mn = float(max(c[:3])), float(min(c[:3]))
    return 0.0 if mx == 0 else (mx - mn) / mx


def kmeans_palette(arr: np.ndarray, k: int = 6, iters: int = 14, seed: int = 7) -> list[tuple[str, float]]:
    """Deterministic k-means over a pixel sample → [(hex, share), ...]."""
    flat = arr.reshape(-1, 3)
    if flat.shape[0] > 20000:
        rng = np.random.default_rng(seed)
        flat = flat[rng.choice(flat.shape[0], 20000, replace=False)]
    # deterministic init: spread over luminance order
    order = np.argsort(flat[:, 0] * 0.3 + flat[:, 1] * 0.6 + flat[:, 2] * 0.1)
    picks = [flat[order[int(i * (len(order) - 1) / max(1, k - 1))]] for i in range(k)]
    centers = np.stack(picks).astype(np.float32)
    labels = np.zeros(len(flat), dtype=np.int32)
    for _ in range(iters):
        d = ((flat[:, None, :] - centers[None, :, :]) ** 2).sum(axis=2)
        labels = d.argmin(axis=1)
        for i in range(k):
            sel = flat[labels == i]
            if len(sel):
                centers[i] = sel.mean(axis=0)
    counts = np.bincount(labels, minlength=k).astype(np.float32)
    shares = counts / max(1.0, counts.sum())
    pairs = sorted(zip(centers, shares), key=lambda p: -p[1])
    return [(to_hex(c), round(float(s), 4)) for c, s in pairs if s > 0.005]


def _runs(mask_row: np.ndarray) -> list[tuple[int, int]]:
    """Contiguous True runs of a 1-D boolean row."""
    out, start = [], None
    for i, v in enumerate(mask_row):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append((start, i))
            start = None
    if start is not None:
        out.append((start, len(mask_row)))
    return out


def _segments(profile: np.ndarray, threshold: float, min_len: int, gap: int) -> list[tuple[int, int]]:
    active = profile > threshold
    segs = _runs(active)
    merged: list[list[int]] = []
    for s, e in segs:
        if merged and s - merged[-1][1] <= gap:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged if e - s >= min_len]


def _merge_repeating(bands: list[tuple[int, int]], tol: float = 0.45
                     ) -> tuple[list[tuple[int, int]], dict[tuple[int, int], int]]:
    """Collapse rhythmically repeating bands (table/list rows) into one region.

    Row-level segmentation is correct but too granular: five table rows are five
    bands.  Detecting the rhythm (similar heights, regular pitch) recovers the
    component the designer actually drew.
    """
    if len(bands) < 3:
        return bands, {}
    out: list[tuple[int, int]] = []
    counts: dict[tuple[int, int], int] = {}
    i = 0
    while i < len(bands):
        group = [bands[i]]
        j = i + 1
        while j < len(bands):
            prev_h = group[-1][1] - group[-1][0]
            cur_h = bands[j][1] - bands[j][0]
            pitch = bands[j][0] - group[-1][0]
            ref_pitch = (group[1][0] - group[0][0]) if len(group) > 1 else pitch
            if (abs(cur_h - prev_h) <= tol * max(prev_h, 1) and ref_pitch > 0
                    and abs(pitch - ref_pitch) <= tol * ref_pitch and pitch < prev_h * 6):
                group.append(bands[j])
                j += 1
            else:
                break
        if len(group) >= 3:
            merged = (group[0][0], group[-1][1])
            out.append(merged)
            counts[merged] = len(group)
            i = j
        else:
            out.append(bands[i])
            i += 1
    return out, counts


# --------------------------------------------------------------------------- #
# main analysis
# --------------------------------------------------------------------------- #
def analyse_image(data: bytes) -> dict[str, Any]:
    arr = load_rgb(data)
    h, w, _ = arr.shape
    notes: list[str] = []

    border = np.concatenate([arr[0:3].reshape(-1, 3), arr[-3:].reshape(-1, 3),
                             arr[:, 0:3].reshape(-1, 3), arr[:, -3:].reshape(-1, 3)])
    bg = np.median(border, axis=0)
    mode = "dark" if luminance(bg) < 0.4 else "light"

    dist = np.sqrt(((arr - bg[None, None, :]) ** 2).sum(axis=2))
    mask = dist > 26.0
    row_p = mask.mean(axis=1)
    col_p = mask.mean(axis=0)

    palette_pairs = kmeans_palette(arr)
    palette = [c for c, _ in palette_pairs]
    accent, accent_score = None, 0.0
    for hexv, share in palette_pairs:
        c = np.array([int(hexv[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)
        sat = saturation(c)
        lum = luminance(c)
        score = sat * (0.25 + min(share, 0.25)) * (1.0 if 0.12 < lum < 0.88 else 0.4)
        if score > accent_score:
            accent, accent_score = hexv, score
    if accent_score < 0.02:
        accent = None
        notes.append("No saturated accent colour detected — reference appears monochrome.")

    regions: list[dict[str, Any]] = []

    # ---- sidebar: find a vertical colour *step* in the left third of the image.
    # A fixed-width strip test fails whenever the rail is narrower or wider than the
    # guess, so instead locate the strongest column-median discontinuity.
    # Colour alone is unreliable (cards and rails are often both white), so look for a
    # *vertical whitespace corridor*: a column no content crosses, with substantial
    # content on both sides and a left region that runs most of the page height.
    body_top = int(h * 0.09)                      # skip the header band
    body = mask[body_top:]
    col_fill = body.mean(axis=0)
    col_med = np.median(arr[body_top:], axis=0)
    sidebar = None
    best: tuple[float, int] | None = None
    for x in range(int(w * 0.07), int(w * 0.36)):
        corridor = float(col_fill[max(0, x - 2):x + 3].max())
        if corridor > 0.015:
            continue
        left_fill = float(body[:, :x].mean())
        right_fill = float(body[:, x:].mean())
        if left_fill < 0.02 or right_fill < 0.03:
            continue
        left_rows = np.where(body[:, :x].any(axis=1))[0]
        if len(left_rows) < 4:
            continue
        # A rail is sparse but *tall*: measure the vertical span it occupies, not density.
        left_span = float((left_rows[-1] - left_rows[0]) / max(1, body.shape[0]))
        rows_with_left_content = float(len(left_rows) / max(1, body.shape[0]))
        if left_span < 0.3 or rows_with_left_content < 0.05:
            continue
        step = float(np.sqrt(((np.median(col_med[max(0, x - 24):x], axis=0) -
                               np.median(col_med[x:x + 24], axis=0)) ** 2).sum()))
        score = left_span * 0.55 + min(step / 20.0, 1.0) * 0.25 + min(left_fill * 8, 1.0) * 0.2
        if not best or score > best[0]:
            best = (score, x)
            sidebar = {"hypothesis": "sidebar", "area": "left",
                       "bbox": [0, 0, int(x), int(h)],
                       "confidence": round(min(0.45 + score * 0.5, 0.92), 2),
                       "evidence": (f"content-free vertical corridor at x={x}px with content on both "
                                    f"sides; the left column carries content across "
                                    f"{left_span * 100:.0f}% of the page height "
                                    f"(colour step ΔRGB {step:.0f})")}
    if sidebar:
        regions.append(sidebar)

    content_x0 = sidebar["bbox"][2] if sidebar else 0
    content = mask[:, content_x0:]
    content_arr = arr[:, content_x0:]
    cw = max(1, content.shape[1])
    crow_p = content.mean(axis=1)

    raw_bands = _segments(crow_p, threshold=0.012, min_len=max(3, int(h * 0.008)),
                          gap=max(3, int(h * 0.008)))
    bands, repeating = _merge_repeating(raw_bands)
    if not bands:
        notes.append("Reference contains little detectable structure (mostly flat colour).")

    for idx, (y0, y1) in enumerate(bands):
        rows_in_band = repeating.get((y0, y1), 1)
        band = content[y0:y1]
        band_rgb = content_arr[y0:y1]
        bh = y1 - y0
        fill = float(band.mean())
        rel_h = bh / h
        rel_y = y0 / h

        row_runs = [_runs(band[r]) for r in range(0, bh, max(1, bh // 24))]
        run_counts = [len(r) for r in row_runs] or [0]
        avg_runs = sum(run_counts) / len(run_counts)
        all_runs = [r for rr in row_runs for r in rr]
        avg_run_w = (sum(e - s for s, e in all_runs) / len(all_runs) / cw) if all_runs else 0.0

        band_row_groups = _segments(band.mean(axis=1), threshold=0.01,
                                    min_len=2, gap=max(2, int(h * 0.004)))
        band_col = band.mean(axis=0)
        col_groups = _segments(band_col, threshold=max(0.08, float(band_col.mean()) * 0.45),
                               min_len=max(6, int(cw * 0.03)), gap=max(3, int(cw * 0.012)))
        widths = [e - s for s, e in col_groups]
        uniform = False
        if len(widths) >= 3:
            mean_w = sum(widths) / len(widths)
            spread = max(abs(x - mean_w) for x in widths) / max(1.0, mean_w)
            uniform = spread < 0.42

        # Chart signature: plotted data has a *ragged top edge* — the first filled row
        # varies strongly across columns (bars of different heights, a rising line),
        # whereas text and table rows start at an almost constant y.
        colsum = band.sum(axis=0) / max(1, bh)
        vert_var = float(np.var(colsum))
        filled_cols = np.where(band.any(axis=0))[0]
        top_edge_std = 0.0
        col_coverage = 0.0
        if len(filled_cols) > 8:
            tops = np.array([float(np.argmax(band[:, c])) / max(1, bh) for c in filled_cols])
            top_edge_std = float(np.std(tops))
            col_coverage = len(filled_cols) / cw
        chart_score = 0.0
        if rel_h > 0.09 and 0.03 < fill < 0.8:
            chart_score = (min(top_edge_std / 0.22, 1.0) * 0.55
                           + min(col_coverage / 0.75, 1.0) * 0.2
                           + min(vert_var / 0.05, 1.0) * 0.25)
        quant = (band_rgb // 48).astype(np.int32)
        colour_variety = len(np.unique(quant.reshape(-1, 3), axis=0))
        top_band = rel_y < 0.06 and rel_h < 0.16
        bottom_band = (y1 / h) > 0.9 and rel_h < 0.18

        hyp, conf, why = None, 0.4, ""
        if top_band and idx == 0:
            hyp, conf = "navbar", 0.82
            why = f"thin band at the very top (height {rel_h * 100:.0f}% of the image)"
        elif bottom_band and idx == len(bands) - 1:
            hyp, conf = "footer", 0.74
            why = f"thin band at the bottom edge (height {rel_h * 100:.0f}%)"
        elif chart_score > 0.62 and top_edge_std > 0.08:
            hyp = "chart"
            conf = round(min(0.5 + chart_score * 0.45, 0.93), 2)
            why = (f"ragged top edge across the band (σ {top_edge_std:.2f} of band height) over "
                   f"{col_coverage * 100:.0f}% of the width — plotted data, not text rows")
        elif max(rows_in_band, len(band_row_groups)) >= 4 and avg_runs >= 2.2:
            rows_n = max(rows_in_band, len(band_row_groups))
            hyp = "table" if avg_runs >= 2.8 else "activity_feed"
            conf = round(min(0.55 + 0.05 * rows_n, 0.88), 2)
            why = (f"{rows_n} evenly repeating horizontal rows with {avg_runs:.1f} aligned text "
                   f"runs each — {'tabular data' if hyp == 'table' else 'a repeating feed/list'}")
        elif uniform and len(widths) >= 3 and rel_h < 0.22:
            hyp = "stat_cards"
            conf = round(min(0.6 + 0.08 * len(widths), 0.92), 2)
            why = f"{len(widths)} equal-width blocks (±42%) in a short band"
        elif uniform and len(widths) >= 2 and rel_h >= 0.22:
            hyp, conf = "card_grid", 0.68
            why = f"{len(widths)} equal-width blocks in a tall band"
        elif avg_runs >= 3 and avg_run_w < 0.3 and rel_h > 0.1:
            hyp, conf = "table", 0.63
            why = f"{avg_runs:.1f} short text runs per row across {rel_h * 100:.0f}% of the height"
        elif avg_runs >= 1.5 and avg_run_w < 0.55 and rel_h > 0.06:
            hyp, conf = "activity_feed", 0.52
            why = f"repeating short rows ({avg_runs:.1f} runs/row) in a medium band"
        elif rel_y < 0.4 and rel_h > 0.14 and avg_run_w > 0.35 and fill < 0.4:
            hyp, conf = "hero", 0.58
            why = "large sparse band near the top with wide centred content"
        elif fill > 0.12 and rel_h > 0.08:
            hyp, conf = "text_block", 0.42
            why = f"generic content band (fill {fill:.2f}, height {rel_h * 100:.0f}%)"

        if hyp:
            regions.append({
                "hypothesis": hyp, "area": "top" if hyp == "navbar" else
                ("bottom" if hyp == "footer" else "main"),
                "bbox": [int(content_x0), int(y0), int(w), int(y1)],
                "confidence": round(float(conf), 2), "evidence": why,
                "metrics": {"fill": round(fill, 3), "rel_h": round(rel_h, 3),
                            "avg_runs": round(avg_runs, 2), "avg_run_w": round(avg_run_w, 3),
                            "vert_var": round(vert_var, 4), "colours": int(colour_variety),
                            "blocks": len(widths)},
            })

    # typography estimate: spacing between text-like rows
    text_rows = [i for i, v in enumerate(row_p) if v > 0.02]
    gaps = [b - a for a, b in zip(text_rows, text_rows[1:]) if 1 < b - a < 60]
    line_gap = float(np.median(gaps)) if gaps else 0.0
    density = "compact" if line_gap and line_gap < 14 else ("spacious" if line_gap > 30 else "regular")

    confidence = round(min(0.35 + 0.08 * len(regions) + (0.1 if accent else 0), 0.9), 2)
    return {
        "width": int(w), "height": int(h), "mode": mode, "palette": palette[:6],
        "accent": accent, "regions": regions,
        "typography": {"line_gap_px": round(line_gap, 1), "estimated_base_font_px":
                       round(line_gap * 0.62, 1) if line_gap else None},
        "density": density, "confidence": confidence, "notes": notes,
        "background": to_hex(bg),
    }


# --------------------------------------------------------------------------- #
# image-to-image comparison (reference vs screenshot)
# --------------------------------------------------------------------------- #
def _gray(arr: np.ndarray) -> np.ndarray:
    return arr[:, :, 0] * 0.299 + arr[:, :, 1] * 0.587 + arr[:, :, 2] * 0.114


def _resize_gray(arr: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    img = Image.fromarray(_gray(arr).astype(np.uint8))
    return np.asarray(img.resize(size, Image.BILINEAR)).astype(np.float32)


def perceptual_similarity(ref: bytes, actual: bytes) -> dict[str, Any]:
    """Structural + chromatic similarity between two renderings.

    Returns a global SSIM-style score, a 3×3 cell map of where they diverge,
    and palette overlap — enough for the comparator to localise differences.
    """
    a, b = load_rgb(ref), load_rgb(actual)
    size = (256, 256)
    ga, gb = _resize_gray(a, size), _resize_gray(b, size)

    def ssim(x: np.ndarray, y: np.ndarray) -> float:
        mu_x, mu_y = x.mean(), y.mean()
        vx, vy = x.var(), y.var()
        cov = ((x - mu_x) * (y - mu_y)).mean()
        c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
        return float(((2 * mu_x * mu_y + c1) * (2 * cov + c2)) /
                     ((mu_x ** 2 + mu_y ** 2 + c1) * (vx + vy + c2)))

    global_ssim = ssim(ga, gb)
    cells = []
    step = size[0] // 3
    for r in range(3):
        row = []
        for c in range(3):
            sa = ga[r * step:(r + 1) * step, c * step:(c + 1) * step]
            sb = gb[r * step:(r + 1) * step, c * step:(c + 1) * step]
            row.append(round(ssim(sa, sb), 3))
        cells.append(row)

    pa = {h for h, _ in kmeans_palette(a, k=5)}
    pb = {h for h, _ in kmeans_palette(b, k=5)}

    def nearest_delta(h1: str, pool: set[str]) -> float:
        c1 = np.array([int(h1[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)
        best = 442.0
        for h2 in pool:
            c2 = np.array([int(h2[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.float32)
            best = min(best, float(np.sqrt(((c1 - c2) ** 2).sum())))
        return best

    deltas = [nearest_delta(h, pb) for h in pa] or [442.0]
    palette_score = max(0.0, 1.0 - (sum(deltas) / len(deltas)) / 180.0)

    return {
        "ssim": round(max(0.0, min(1.0, global_ssim)), 3),
        "cells": cells,
        "palette_score": round(palette_score, 3),
        "reference_palette": sorted(pa),
        "actual_palette": sorted(pb),
        "aspect_ratio_delta": round(abs((a.shape[1] / a.shape[0]) - (b.shape[1] / b.shape[0])), 3),
    }


def contrast_ratio_hex(a: str, b: str) -> float:
    def lum(hexv: str) -> float:
        c = np.array([int(hexv.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)], dtype=np.float32)
        return luminance(c)
    la, lb = lum(a), lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def colour_distance(a: str, b: str) -> float:
    try:
        ca = np.array([int(a.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)], dtype=np.float32)
        cb = np.array([int(b.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)], dtype=np.float32)
    except Exception:
        return 442.0
    return float(math.sqrt(((ca - cb) ** 2).sum()))
