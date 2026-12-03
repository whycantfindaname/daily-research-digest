"""Precision PDF figure and experimental-table cropping using PyMuPDF layout geometry."""
from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops

CAPTION_START_RE = re.compile(
    r"^(?P<kind>Figure|Fig\.?|Table|Tab\.?)\s*"
    r"(?P<num>(?:\d+[a-zA-Z]?|[IVXLC]+))\s*"
    r"(?P<sep>[:|—–\-]|\.(?!\s*\)))",
)
PROSE_AFTER_NUM_RE = re.compile(
    r"^(?:Figure|Fig\.?|Table|Tab\.?)\s*(?:\d+[a-zA-Z]?|[IVXLC]+)\s+"
    r"(?:shows?|illustrates?|presents?|reports?|compares?|summarizes?|lists?|gives?|provides?|demonstrates?|tests?|evaluates?|contrasts?|groups?|depicts?|displays?|is|are|was|were|and|in|on|of|for|to|with)\b",
    re.I,
)
REFERENCES_HEADING_RE = re.compile(
    r"^(?:\d+\.?\s+)?(?:REFERENCES|References|BIBLIOGRAPHY|Bibliography|APPENDIX|Appendix|Supplementary\s+Material)\s*$"
)


def _is_two_column_page(lines: list[dict], page_w: float) -> bool:
    """Detect whether a page uses a two-column body layout."""
    mid = page_w * 0.5
    left_only = 0
    right_only = 0
    spanning = 0
    for ln in lines:
        w = ln["x1"] - ln["x0"]
        if w < page_w * 0.18 or len(ln["text"]) < 20:
            continue
        if ln["x1"] <= mid + 6:
            left_only += 1
        elif ln["x0"] >= mid - 6:
            right_only += 1
        elif ln["x0"] < page_w * 0.40 and ln["x1"] > page_w * 0.60:
            spanning += 1
    return left_only >= 6 and right_only >= 6 and (left_only + right_only) >= spanning * 1.4


def _estimate_body_font_size(doc: Any) -> float:
    """Estimate the modal body prose font size across main pages."""
    sizes: Counter[float] = Counter()
    for pno in range(min(len(doc), 10)):
        page = doc[pno]
        for block in page.get_text("dict").get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    txt = span.get("text", "").strip()
                    if len(txt) >= 15:
                        sz = round(float(span.get("size", 10.0)) * 2) / 2
                        if 7.5 <= sz <= 13.0:
                            sizes[sz] += len(txt)
    if not sizes:
        return 10.0
    return sizes.most_common(1)[0][0]


def _extract_lines(page: Any) -> list[dict]:
    """Extract sorted text lines with bbox, font size, bold flag, and text."""
    lines: list[dict] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            text = "".join(s.get("text", "") for s in spans).strip()
            if not text:
                continue
            x0, y0, x1, y1 = line["bbox"]
            # Weighted modal font size for the line
            max_span = max(spans, key=lambda s: len(s.get("text", "")))
            first_span = next((s for s in spans if s.get("text", "").strip()), spans[0])
            size = float(max_span.get("size", 10.0))
            first_bold = bool(int(first_span.get("flags", 0)) & 16) or ("bold" in str(first_span.get("font", "")).lower())
            lines.append({
                "x0": float(x0), "y0": float(y0), "x1": float(x1), "y1": float(y1),
                "text": text, "size": size, "first_bold": first_bold,
            })
    lines.sort(key=lambda ln: (round(ln["y0"], 1), round(ln["x0"], 1)))
    return lines


def _extract_hrules(page: Any, lines: list[dict], page_w: float, page_h: float) -> list[dict]:
    """Extract horizontal rule segments, filtering out running header/footer rules."""
    rules: list[dict] = []
    # Check if there is running header text near the very top
    top_text_y = [ln["y1"] for ln in lines if ln["y1"] < 66.0]
    for d in page.get_drawings():
        r = d.get("rect")
        if r is None:
            continue
        h = r.height
        w = r.width
        if h <= 4.0 and w >= 50.0:
            # Skip running page header rule (rule near top with header text right above it, or < 52pt)
            if r.y0 < 52.0:
                continue
            if r.y0 < 68.0 and any(ty <= r.y0 + 2.0 and r.y0 - ty <= 18.0 for ty in top_text_y):
                continue
            # Skip footer rule
            if r.y0 > page_h - 48.0:
                continue
            rules.append({"x0": float(r.x0), "y0": float(r.y0), "x1": float(r.x1), "y1": float(r.y1)})
    # Deduplicate near-identical overlapping rules
    rules.sort(key=lambda r: (round(r["y0"], 1), round(r["x0"], 1)))
    dedup: list[dict] = []
    for r in rules:
        if dedup and abs(r["y0"] - dedup[-1]["y0"]) < 1.5 and abs(r["x0"] - dedup[-1]["x0"]) < 3.0 and abs(r["x1"] - dedup[-1]["x1"]) < 3.0:
            dedup[-1]["x0"] = min(dedup[-1]["x0"], r["x0"])
            dedup[-1]["x1"] = max(dedup[-1]["x1"], r["x1"])
            dedup[-1]["y1"] = max(dedup[-1]["y1"], r["y1"])
        else:
            dedup.append(r)
    return dedup


def _extract_graphic_rects(page: Any, lines: list[dict], page_w: float, page_h: float) -> list[tuple[float, float, float, float]]:
    """Collect image and non-header/non-page-border vector drawing rects."""
    rects: list[tuple[float, float, float, float]] = []
    top_text_y = [ln["y1"] for ln in lines if ln["y1"] < 66.0]
    for info in page.get_image_info():
        x0, y0, x1, y1 = info["bbox"]
        if (x1 - x0) >= 8 and (y1 - y0) >= 8:
            # Ignore tiny top header logos or full-page watermark backgrounds
            if y1 < 55.0:
                continue
            if (x1 - x0) > page_w * 0.96 and (y1 - y0) > page_h * 0.94:
                continue
            rects.append((float(x0), float(y0), float(x1), float(y1)))
    for d in page.get_drawings():
        r = d.get("rect")
        if r is None:
            continue
        w, h = r.width, r.height
        if w < 1.5 and h < 1.5:
            continue
        if w > page_w * 0.95 and h > page_h * 0.92:
            continue
        if r.y1 < 52.0 or r.y0 > page_h - 45.0:
            continue
        if r.y0 < 68.0 and h <= 4.0 and any(ty <= r.y0 + 2.0 and r.y0 - ty <= 18.0 for ty in top_text_y):
            continue
        rects.append((float(r.x0), float(r.y0), float(r.x1), float(r.y1)))
    return rects


def _col_span(x0: float, x1: float, page_w: float, two_col: bool) -> tuple[str, float, float]:
    """Classify a float caption as full-width, left-column, or right-column."""
    if not two_col:
        return ("full", 0.0, page_w)
    mid = page_w * 0.5
    if (x0 < page_w * 0.43 and x1 > page_w * 0.57) or (x1 - x0) > page_w * 0.52:
        return ("full", 0.0, page_w)
    if x1 <= mid + 14.0:
        return ("left", 0.0, mid + 6.0)
    if x0 >= mid - 14.0:
        return ("right", mid - 6.0, page_w)
    return ("full", 0.0, page_w)


def _h_overlaps(a0: float, a1: float, b0: float, b1: float, min_ratio: float = 0.25) -> bool:
    inter = min(a1, b1) - max(a0, b0)
    if inter <= 0:
        return False
    smaller = max(1.0, min(a1 - a0, b1 - b0))
    return (inter / smaller) >= min_ratio


def _find_captions(lines: list[dict], hrules: list[dict], page_w: float, page_h: float, two_col: bool, body_size: float) -> list[dict]:
    """Identify Figure and Table caption blocks by merging continuation lines."""
    captions: list[dict] = []
    used: set[int] = set()
    for idx, ln in enumerate(lines):
        if idx in used:
            continue
        txt = ln["text"].strip()
        if ln["y0"] < 48.0 or ln["y0"] > page_h - 40.0:
            continue
        if PROSE_AFTER_NUM_RE.match(txt):
            continue
        m = CAPTION_START_RE.match(txt)
        if not m:
            continue
        # Reject inline sentence continuations like "Fig. 2)." or lowercase-only non-bold prose wraps
        rest = txt[m.end():].strip()
        if rest.startswith(")") or (not rest and not ln["first_bold"]):
            continue
        # If separator is '.', require either bold prefix or capitalized caption title or end of line (centered IEEE caption)
        if m.group("sep") == "." and rest and rest[0].islower() and not ln["first_bold"]:
            continue
        # Check whether immediately preceded by a continuing body prose line with tiny gap (inline wrap false positive)
        if idx > 0 and not ln["first_bold"]:
            prev = lines[idx - 1]
            if (
                abs(prev["x0"] - ln["x0"]) < 12.0
                and 0 <= (ln["y0"] - prev["y1"]) <= 4.5
                and not prev["text"].rstrip().endswith((".", "!", "?", ":"))
                and abs(prev["size"] - body_size) < 0.8
            ):
                continue

        raw_kind = m.group("kind").lower()
        kind = "table" if raw_kind.startswith("tab") else "figure"
        num = m.group("num")
        label = f"{m.group('kind')} {num}"
        col_name, col_x0, col_x1 = _col_span(ln["x0"], ln["x1"], page_w, two_col)

        # Merge continuation lines belonging to this caption
        cap_lines = [ln]
        used.add(idx)
        cap_x0, cap_y0, cap_x1, cap_y1 = ln["x0"], ln["y0"], ln["x1"], ln["y1"]
        cap_size = ln["size"]

        for j in range(idx + 1, len(lines)):
            if j in used:
                continue
            nxt = lines[j]
            # Must be in same column span
            if nxt["x0"] < col_x0 - 8 or nxt["x1"] > col_x1 + 8:
                continue
            gap = nxt["y0"] - cap_y1
            if gap < -2.0:
                continue
            if gap > 6.5:
                break
            # Stop if a horizontal rule sits between cap_y1 and nxt["y0"]
            if any(
                cap_y1 - 1.0 <= r["y0"] <= nxt["y0"] + 1.0 and _h_overlaps(r["x0"], r["x1"], col_x0, col_x1, 0.2)
                for r in hrules
            ):
                break
            # Stop if next line starts a new caption or section heading
            if CAPTION_START_RE.match(nxt["text"].strip()):
                break
            if nxt["size"] > cap_size + 0.9:
                break
            # Must align left with caption (or centered/hanging indent)
            if nxt["x0"] < cap_x0 - 16.0:
                break
            if nxt["x0"] - cap_x0 > (col_x1 - col_x0) * 0.35 and len(cap_lines) >= 1 and (cap_x1 - cap_x0) > (col_x1 - col_x0) * 0.6:
                break
            # Stop if next line looks like an indented new body paragraph of larger font
            if nxt["x0"] - cap_x0 > 8.0 and nxt["size"] >= body_size - 0.1 and cap_size < body_size - 0.4:
                break
            cap_lines.append(nxt)
            used.add(j)
            cap_x0 = min(cap_x0, nxt["x0"])
            cap_x1 = max(cap_x1, nxt["x1"])
            cap_y1 = max(cap_y1, nxt["y1"])

        # Re-evaluate column span after merging full multi-line caption
        col_name, col_x0, col_x1 = _col_span(cap_x0, cap_x1, page_w, two_col)
        captions.append({
            "kind": kind,
            "number": num,
            "label": label,
            "text": " ".join(c["text"] for c in cap_lines),
            "x0": cap_x0, "y0": cap_y0, "x1": cap_x1, "y1": cap_y1,
            "size": cap_size,
            "col": col_name, "col_x0": col_x0, "col_x1": col_x1,
            "line_indices": set(i for i, l in enumerate(lines) if l in cap_lines),
        })
    return captions


def _is_body_prose_line(ln: dict, col_x0: float, col_x1: float, body_size: float, graphic_rects: list[tuple[float, float, float, float]]) -> bool:
    """Return True if a line is clearly normal body prose outside any figure/graphic box."""
    col_w = col_x1 - col_x0
    w = ln["x1"] - ln["x0"]
    if ln["size"] < body_size - 1.1:
        return False
    # Must be reasonably wide and have normal sentence word count
    words = ln["text"].split()
    if w < col_w * 0.48 or len(words) < 6:
        return False
    # Reject lines that look like numeric table rows (many numeric tokens)
    num_tokens = sum(1 for tok in words if re.match(r"^[+\-±]?\d+(?:\.\d+)?%?$", tok.strip("()[]*,")))
    if num_tokens >= max(3, len(words) * 0.35):
        return False
    # Reject if vertically & horizontally inside a graphic/diagram container
    for gx0, gy0, gx1, gy1 in graphic_rects:
        if (gx1 - gx0) > 25 and (gy1 - gy0) > 15:
            if ln["x0"] >= gx0 - 4 and ln["x1"] <= gx1 + 4 and ln["y0"] >= gy0 - 3 and ln["y1"] <= gy1 + 3:
                return False
    return True


def _crop_table_bbox(
    cap: dict,
    all_caps: list[dict],
    lines: list[dict],
    hrules: list[dict],
    page_tables: list[tuple[float, float, float, float]],
    page_w: float,
    page_h: float,
    body_size: float,
) -> tuple[float, float, float, float] | None:
    """Compute tight bounding box for a Table (supports both caption-above and caption-below)."""
    col_x0, col_x1 = cap["col_x0"], cap["col_x1"]
    col_w = col_x1 - col_x0

    # Determine vertical bounds from sibling captions that overlap horizontally
    upper_limit = 54.0
    lower_limit = page_h - 42.0
    for other in all_caps:
        if other is cap:
            continue
        if not _h_overlaps(other["col_x0"], other["col_x1"], col_x0, col_x1, 0.2):
            continue
        if other["y1"] <= cap["y0"] + 2:
            upper_limit = max(upper_limit, other["y1"] + 4.0)
        elif other["y0"] >= cap["y1"] - 2:
            lower_limit = min(lower_limit, other["y0"] - 4.0)

    col_rules = [
        r for r in hrules
        if r["x0"] >= col_x0 - 12 and r["x1"] <= col_x1 + 12 and (r["x1"] - r["x0"]) >= col_w * 0.22
    ]

    def _scan_below() -> tuple[float, float, float, float, float] | None:
        below_rules = [r for r in col_rules if cap["y1"] - 2.0 <= r["y0"] <= lower_limit]
        # Must start with a toprule fairly close below the caption
        if not below_rules or (below_rules[0]["y0"] - cap["y1"]) > 42.0:
            # Check PyMuPDF detected tables below caption as fallback
            below_tabs = [t for t in page_tables if t[1] >= cap["y1"] - 4 and t[1] - cap["y1"] <= 42 and t[3] <= lower_limit + 6 and _h_overlaps(t[0], t[2], col_x0, col_x1, 0.3)]
            if below_tabs:
                t = below_tabs[0]
                return (min(cap["x0"], t[0]), cap["y0"], max(cap["x1"], t[2]), t[3], t[1] - cap["y1"])
            return None
        # Walk through rules belonging to this table; stop if a prose paragraph block intervenes before the next rule
        selected_rules = [below_rules[0]]
        for r in below_rules[1:]:
            prev_y = selected_rules[-1]["y1"]
            # Check for non-table body prose lines strictly between prev_y and r["y0"]
            prose_between = [
                ln for ln in lines
                if prev_y + 6.0 <= ln["y0"] and ln["y1"] <= r["y0"] - 4.0
                and ln["x0"] >= col_x0 - 8 and ln["x1"] <= col_x1 + 8
                and _is_body_prose_line(ln, col_x0, col_x1, body_size, [])
            ]
            # Two or more consecutive body prose lines indicate the table already ended at prev_y
            if len(prose_between) >= 2:
                break
            # Huge whitespace gap (> 95pt) with text probably means a separate table
            if (r["y0"] - prev_y) > 220.0:
                break
            selected_rules.append(r)

        y_top = cap["y0"]
        y_bot = selected_rules[-1]["y1"]
        # Include any table lines slightly outside bottomrule (e.g., footnote within 14pt of smaller font)
        for ln in lines:
            if y_bot < ln["y0"] <= min(lower_limit, y_bot + 14.0) and ln["x0"] >= col_x0 - 8 and ln["x1"] <= col_x1 + 8:
                if ln["size"] <= body_size - 0.8 and not _is_body_prose_line(ln, col_x0, col_x1, body_size, []):
                    y_bot = max(y_bot, ln["y1"])
        # Compute tight horizontal span from rules + overlapping table lines + caption
        xs0 = [cap["x0"]] + [r["x0"] for r in selected_rules]
        xs1 = [cap["x1"]] + [r["x1"] for r in selected_rules]
        for ln in lines:
            if y_top - 2 <= ln["y0"] and ln["y1"] <= y_bot + 3 and ln["x0"] >= col_x0 - 8 and ln["x1"] <= col_x1 + 8:
                xs0.append(ln["x0"])
                xs1.append(ln["x1"])
        return (min(xs0), y_top, max(xs1), y_bot, below_rules[0]["y0"] - cap["y1"])

    def _scan_above() -> tuple[float, float, float, float, float] | None:
        above_rules = [r for r in col_rules if upper_limit <= r["y1"] <= cap["y0"] + 2.0]
        if not above_rules or (cap["y0"] - above_rules[-1]["y1"]) > 42.0:
            above_tabs = [t for t in page_tables if t[3] <= cap["y0"] + 4 and cap["y0"] - t[3] <= 42 and t[1] >= upper_limit - 6 and _h_overlaps(t[0], t[2], col_x0, col_x1, 0.3)]
            if above_tabs:
                t = above_tabs[-1]
                return (min(cap["x0"], t[0]), t[1], max(cap["x1"], t[2]), cap["y1"], cap["y0"] - t[3])
            return None
        selected_rules = [above_rules[-1]]
        for r in reversed(above_rules[:-1]):
            next_y = selected_rules[-1]["y0"]
            prose_between = [
                ln for ln in lines
                if r["y1"] + 4.0 <= ln["y0"] and ln["y1"] <= next_y - 6.0
                and ln["x0"] >= col_x0 - 8 and ln["x1"] <= col_x1 + 8
                and _is_body_prose_line(ln, col_x0, col_x1, body_size, [])
            ]
            if len(prose_between) >= 2:
                break
            if (next_y - r["y1"]) > 220.0:
                break
            selected_rules.append(r)
        y_top = selected_rules[-1]["y0"]
        y_bot = cap["y1"]
        xs0 = [cap["x0"]] + [r["x0"] for r in selected_rules]
        xs1 = [cap["x1"]] + [r["x1"] for r in selected_rules]
        for ln in lines:
            if y_top - 3 <= ln["y0"] and ln["y1"] <= y_bot + 2 and ln["x0"] >= col_x0 - 8 and ln["x1"] <= col_x1 + 8:
                xs0.append(ln["x0"])
                xs1.append(ln["x1"])
        return (min(xs0), y_top, max(xs1), y_bot, cap["y0"] - above_rules[-1]["y1"])

    below = _scan_below()
    above = _scan_above()
    if below and above:
        # Prefer side with smaller gap to caption (or taller table if tied)
        best = below if below[4] <= above[4] + 4.0 else above
    else:
        best = below or above
    if not best:
        return None
    x0, y0, x1, y1, _ = best
    if (y1 - y0) < 38.0 or (x1 - x0) < 70.0:
        return None
    return (x0, y0, x1, y1)


def _crop_figure_bbox(
    cap: dict,
    all_caps: list[dict],
    lines: list[dict],
    graphic_rects: list[tuple[float, float, float, float]],
    page_w: float,
    page_h: float,
    body_size: float,
    occupied_boxes: list[tuple[float, float, float, float]] | None = None,
) -> tuple[float, float, float, float] | None:
    """Compute tight bounding box for a Figure (graphics/drawings/labels + caption)."""
    col_x0, col_x1 = cap["col_x0"], cap["col_x1"]

    upper_limit = 54.0
    lower_limit = page_h - 42.0
    for other in all_caps:
        if other is cap:
            continue
        if not _h_overlaps(other["col_x0"], other["col_x1"], col_x0, col_x1, 0.2):
            continue
        if other["y1"] <= cap["y0"] + 2:
            upper_limit = max(upper_limit, other["y1"] + 6.0)
        elif other["y0"] >= cap["y1"] - 2:
            lower_limit = min(lower_limit, other["y0"] - 6.0)
    for ox0, oy0, ox1, oy1 in (occupied_boxes or []):
        if not _h_overlaps(ox0, ox1, col_x0, col_x1, 0.2):
            continue
        if oy1 <= cap["y0"] + 2:
            upper_limit = max(upper_limit, oy1 + 4.0)
        elif oy0 >= cap["y1"] - 2:
            lower_limit = min(lower_limit, oy0 - 4.0)

    # Filter graphics in this column span
    col_graphics = [
        g for g in graphic_rects
        if g[0] >= col_x0 - 12 and g[2] <= col_x1 + 12
    ]

    # Find prose boundary above the caption (walking upward from cap["y0"])
    # Ignore prose lines that lie inside graphics!
    prose_above = [
        ln for idx, ln in enumerate(lines)
        if idx not in cap["line_indices"]
        and upper_limit <= ln["y0"] and ln["y1"] <= cap["y0"] - 2.0
        and ln["x0"] >= col_x0 - 8 and ln["x1"] <= col_x1 + 8
        and _is_body_prose_line(ln, col_x0, col_x1, body_size, col_graphics)
    ]
    # Also treat any Table above this figure (with its bottomrule above cap) as upper bound!
    # Consecutive prose lines above figure define the bottom edge of the preceding body paragraph
    fig_upper = upper_limit
    if prose_above:
        # Take the lowest body-prose line that has at least 1 neighbor prose line OR sits above a clear vertical gap from caption graphics
        for p_ln in reversed(prose_above):
            # Verify there is at least one graphic rect strictly BELOW p_ln["y1"] and above cap["y0"]
            has_graphic_below = any(g[1] >= p_ln["y1"] - 4.0 and g[3] <= cap["y0"] + 6.0 for g in col_graphics)
            if has_graphic_below:
                fig_upper = max(fig_upper, p_ln["y1"] + 3.0)
                break

    matched_g = [g for g in col_graphics if g[1] >= fig_upper and g[3] <= cap["y0"] + 6.0]
    if matched_g:
        gx0 = min(g[0] for g in matched_g)
        gy0 = min(g[1] for g in matched_g)
        gx1 = max(g[2] for g in matched_g)
        gy1 = max(g[3] for g in matched_g)
        # Include figure axis labels, panel titles (a)/(b), and legends inside/around the figure region
        label_lines = [
            ln for idx, ln in enumerate(lines)
            if idx not in cap["line_indices"]
            and fig_upper - 2.0 <= ln["y0"] and ln["y1"] <= cap["y0"] + 2.0
            and ln["x0"] >= col_x0 - 8 and ln["x1"] <= col_x1 + 8
            and not _is_body_prose_line(ln, col_x0, col_x1, body_size, col_graphics)
            and (ln["y1"] >= gy0 - 24.0)
        ]
        xs0 = [cap["x0"], gx0] + [ln["x0"] for ln in label_lines]
        ys0 = [gy0] + [ln["y0"] for ln in label_lines]
        xs1 = [cap["x1"], gx1] + [ln["x1"] for ln in label_lines]
        ys1 = [cap["y1"], gy1]
        x0, y0, x1, y1 = min(xs0), min(ys0), max(xs1), max(ys1)
        if (y1 - y0) >= 60.0 and (x1 - x0) >= 80.0:
            return (x0, y0, x1, y1)

    # Fallback: check below caption (rare top-caption figures)
    matched_below = [g for g in col_graphics if g[1] >= cap["y1"] - 6.0 and g[3] <= lower_limit + 6.0]
    if matched_below and (min(g[1] for g in matched_below) - cap["y1"]) <= 40.0:
        gx0 = min(g[0] for g in matched_below)
        gy0 = min(g[1] for g in matched_below)
        gx1 = max(g[2] for g in matched_below)
        gy1 = max(g[3] for g in matched_below)
        return (min(cap["x0"], gx0), cap["y0"], max(cap["x1"], gx1), max(cap["y1"], gy1))

    return None


def _trim_and_pad_png(img_path: Path, pad: int = 18) -> tuple[int, int]:
    """Trim uniform white borders and add crisp uniform white padding."""
    with Image.open(img_path) as im:
        rgb = im.convert("RGB")
        bg = Image.new("RGB", rgb.size, (255, 255, 255))
        diff = ImageChops.difference(rgb, bg)
        # Treat near-white (>= 248) as background noise
        mask = diff.convert("L").point(lambda p: 255 if p > 8 else 0)
        bbox = mask.getbbox()
        if bbox:
            cropped = rgb.crop(bbox)
        else:
            cropped = rgb
        w, h = cropped.size
        canvas = Image.new("RGB", (w + pad * 2, h + pad * 2), (255, 255, 255))
        canvas.paste(cropped, (pad, pad))
        canvas.save(img_path, format="PNG", optimize=True)
        return canvas.size


def extract_pdf_visuals(
    pdf_path: Path | str,
    out_dir: Path | str,
    *,
    dpi_scale: float = 2.2,
    max_figures: int = 6,
    max_tables: int = 6,
    stop_at_references: bool = True,
) -> list[dict]:
    """Extract tightly cropped main-body figures and experimental tables from a PDF."""
    import fitz

    pdf = Path(pdf_path)
    target_dir = Path(out_dir)
    if not pdf.is_file():
        return []
    target_dir.mkdir(parents=True, exist_ok=True)

    visuals: list[dict] = []
    seen_ids: set[str] = set()
    fig_count = 0
    tab_count = 0

    with fitz.open(pdf) as doc:
        body_size = _estimate_body_font_size(doc)
        in_backmatter = False
        for page_idx in range(len(doc)):
            if fig_count >= max_figures and tab_count >= max_tables:
                break
            page = doc[page_idx]
            page_no = page_idx + 1
            page_w, page_h = float(page.rect.width), float(page.rect.height)
            lines = _extract_lines(page)

            if stop_at_references and page_no >= 4:
                # Check if References or Appendix starts at top of this page
                ref_y = next(
                    (ln["y0"] for ln in lines if REFERENCES_HEADING_RE.match(ln["text"].strip()) and ln["size"] >= body_size - 0.3),
                    None,
                )
                if ref_y is not None and ref_y < page_h * 0.25:
                    in_backmatter = True
                if in_backmatter:
                    break

            two_col = _is_two_column_page(lines, page_w)
            hrules = _extract_hrules(page, lines, page_w, page_h)
            captions = _find_captions(lines, hrules, page_w, page_h, two_col, body_size)
            if not captions:
                if stop_at_references and page_no >= 4 and any(
                    REFERENCES_HEADING_RE.match(ln["text"].strip()) and ln["size"] >= body_size - 0.3 for ln in lines
                ):
                    in_backmatter = True
                continue

            graphic_rects = _extract_graphic_rects(page, lines, page_w, page_h)
            page_tables: list[tuple[float, float, float, float]] = []
            if any(c["kind"] == "table" for c in captions):
                try:
                    found = page.find_tables()
                    page_tables = [tuple(float(v) for v in t.bbox) for t in (found.tables or [])]
                except Exception:
                    page_tables = []

            # Resolve tables first so stacked figures below caption-above tables know the table's exact bottom edge
            table_boxes: dict[int, tuple[float, float, float, float]] = {}
            for ci, cap in enumerate(captions):
                if cap["kind"] == "table":
                    tb = _crop_table_bbox(cap, captions, lines, hrules, page_tables, page_w, page_h, body_size)
                    if tb is not None:
                        table_boxes[ci] = tb
            occupied = list(table_boxes.values())
            for ci, cap in enumerate(captions):
                kind = cap["kind"]
                if kind == "figure" and fig_count >= max_figures:
                    continue
                if kind == "table" and tab_count >= max_tables:
                    continue
                if kind == "table":
                    bbox = table_boxes.get(ci)
                else:
                    bbox = _crop_figure_bbox(cap, captions, lines, graphic_rects, page_w, page_h, body_size, occupied_boxes=occupied)
                if bbox is None:
                    continue
                x0, y0, x1, y1 = bbox
                # Guard against accidentally capturing the entire page
                if (y1 - y0) > page_h * 0.90 and len(lines) > 25:
                    continue
                clip = fitz.Rect(
                    max(0.0, x0 - 4.0),
                    max(0.0, y0 - 4.0),
                    min(page_w, x1 + 4.0),
                    min(page_h, y1 + 4.0),
                )
                if clip.width < 60 or clip.height < 35:
                    continue

                num_slug = re.sub(r"[^a-zA-Z0-9]+", "", cap["number"]).lower() or "x"
                prefix = "tab" if kind == "table" else "fig"
                vid = f"{prefix}-{num_slug}-p{page_no}"
                if vid in seen_ids:
                    continue
                seen_ids.add(vid)
                out_path = target_dir / f"crop-p{page_no}-{prefix}-{num_slug}.png"
                pix = page.get_pixmap(matrix=fitz.Matrix(dpi_scale, dpi_scale), clip=clip, alpha=False)
                pix.save(str(out_path))
                w, h = _trim_and_pad_png(out_path)
                if w < 100 or h < 50:
                    out_path.unlink(missing_ok=True)
                    continue
                visuals.append({
                    "visual_id": vid,
                    "kind": kind,
                    "number": cap["number"],
                    "label": cap["label"],
                    "page": page_no,
                    "pdf_caption": cap["text"][:400],
                    "path": str(out_path),
                    "bbox": [round(clip.x0, 1), round(clip.y0, 1), round(clip.x1, 1), round(clip.y1, 1)],
                    "width": w,
                    "height": h,
                    "cropped": True,
                })
                if kind == "table":
                    tab_count += 1
                else:
                    fig_count += 1

            # Check if references started mid-page (after capturing figures/tables above it)
            if stop_at_references and page_no >= 4 and any(
                REFERENCES_HEADING_RE.match(ln["text"].strip()) and ln["size"] >= body_size - 0.3 for ln in lines
            ):
                in_backmatter = True

    return visuals


def crop_page_visual(
    pdf_path: Path | str,
    out_dir: Path | str,
    *,
    page: int,
    figure_label: str = "",
    dpi_scale: float = 2.2,
) -> dict | None:
    """Extract the best matching cropped visual on a specific 1-indexed PDF page."""
    all_visuals = extract_pdf_visuals(
        pdf_path,
        out_dir,
        dpi_scale=dpi_scale,
        max_figures=20,
        max_tables=20,
        stop_at_references=False,
    )
    on_page = [v for v in all_visuals if v["page"] == page]
    if not on_page:
        return None
    if figure_label:
        m = re.search(r"(Figure|Fig\.?|Table|Tab\.?)\s*(\d+[a-zA-Z]?|[IVXLC]+)", figure_label, re.I)
        if m:
            want_kind = "table" if m.group(1).lower().startswith("tab") else "figure"
            want_num = m.group(2).lower()
            exact = [v for v in on_page if v["kind"] == want_kind and v["number"].lower() == want_num]
            if exact:
                return exact[0]
    figs = [v for v in on_page if v["kind"] == "figure"]
    return figs[0] if figs else on_page[0]


def index_pdf_visuals(
    pdf_path: Path | str,
    *,
    include_appendix: bool = True,
    max_total: int = 40,
) -> list[dict]:
    """Scan the entire PDF (main body + optional appendix) and return a lightweight visual index
    WITHOUT rendering PNGs, so the deep-read model can choose any figure or table autonomously."""
    import fitz

    pdf = Path(pdf_path)
    if not pdf.is_file():
        return []

    items: list[dict] = []
    seen_ids: set[str] = set()

    with fitz.open(pdf) as doc:
        body_size = _estimate_body_font_size(doc)
        in_backmatter = False
        for page_idx in range(len(doc)):
            if len(items) >= max_total:
                break
            page = doc[page_idx]
            page_no = page_idx + 1
            page_w, page_h = float(page.rect.width), float(page.rect.height)
            lines = _extract_lines(page)

            if page_no >= 4:
                ref_y = next(
                    (ln["y0"] for ln in lines if REFERENCES_HEADING_RE.match(ln["text"].strip()) and ln["size"] >= body_size - 0.3),
                    None,
                )
                if ref_y is not None and ref_y < page_h * 0.25:
                    in_backmatter = True
                if in_backmatter and not include_appendix:
                    break

            two_col = _is_two_column_page(lines, page_w)
            hrules = _extract_hrules(page, lines, page_w, page_h)
            captions = _find_captions(lines, hrules, page_w, page_h, two_col, body_size)
            if not captions:
                if page_no >= 4 and any(
                    REFERENCES_HEADING_RE.match(ln["text"].strip()) and ln["size"] >= body_size - 0.3 for ln in lines
                ):
                    in_backmatter = True
                continue

            graphic_rects = _extract_graphic_rects(page, lines, page_w, page_h)
            page_tables: list[tuple[float, float, float, float]] = []
            if any(c["kind"] == "table" for c in captions):
                try:
                    found = page.find_tables()
                    page_tables = [tuple(float(v) for v in t.bbox) for t in (found.tables or [])]
                except Exception:
                    page_tables = []

            table_boxes: dict[int, tuple[float, float, float, float]] = {}
            for ci, cap in enumerate(captions):
                if cap["kind"] == "table":
                    tb = _crop_table_bbox(cap, captions, lines, hrules, page_tables, page_w, page_h, body_size)
                    if tb is not None:
                        table_boxes[ci] = tb
            occupied = list(table_boxes.values())

            for ci, cap in enumerate(captions):
                if len(items) >= max_total:
                    break
                kind = cap["kind"]
                bbox = table_boxes.get(ci) if kind == "table" else _crop_figure_bbox(
                    cap, captions, lines, graphic_rects, page_w, page_h, body_size, occupied_boxes=occupied
                )
                if bbox is None:
                    continue
                x0, y0, x1, y1 = bbox
                if (y1 - y0) > page_h * 0.90 and len(lines) > 25:
                    continue
                clip_x0 = max(0.0, x0 - 4.0)
                clip_y0 = max(0.0, y0 - 4.0)
                clip_x1 = min(page_w, x1 + 4.0)
                clip_y1 = min(page_h, y1 + 4.0)
                if (clip_x1 - clip_x0) < 60 or (clip_y1 - clip_y0) < 35:
                    continue
                num_slug = re.sub(r"[^a-zA-Z0-9]+", "", cap["number"]).lower() or "x"
                prefix = "tab" if kind == "table" else "fig"
                vid = f"{prefix}-{num_slug}-p{page_no}"
                if vid in seen_ids:
                    continue
                seen_ids.add(vid)
                items.append({
                    "visual_id": vid,
                    "kind": kind,
                    "number": cap["number"],
                    "label": cap["label"],
                    "page": page_no,
                    "section": "appendix" if in_backmatter else "main",
                    "pdf_caption": cap["text"][:400],
                    "bbox": [round(clip_x0, 1), round(clip_y0, 1), round(clip_x1, 1), round(clip_y1, 1)],
                })

            if page_no >= 4 and any(
                REFERENCES_HEADING_RE.match(ln["text"].strip()) and ln["size"] >= body_size - 0.3 for ln in lines
            ):
                in_backmatter = True

    return items


def crop_selected_visuals(
    pdf_path: Path | str,
    out_dir: Path | str,
    indexed_visuals: list[dict],
    selected_ids: list[str],
    *,
    dpi_scale: float = 2.2,
) -> list[dict]:
    """Render tightly cropped PNGs ONLY for the visual_ids chosen by the model."""
    import fitz

    pdf = Path(pdf_path)
    target_dir = Path(out_dir)
    if not pdf.is_file() or not selected_ids:
        return []
    target_dir.mkdir(parents=True, exist_ok=True)
    by_id = {v["visual_id"]: v for v in indexed_visuals}
    rendered: list[dict] = []
    seen: set[str] = set()
    with fitz.open(pdf) as doc:
        for vid in selected_ids:
            if vid in seen or vid not in by_id:
                continue
            seen.add(vid)
            entry = by_id[vid]
            page_no = int(entry["page"])
            if page_no < 1 or page_no > len(doc):
                continue
            page = doc[page_no - 1]
            x0, y0, x1, y1 = entry["bbox"]
            clip = fitz.Rect(x0, y0, x1, y1)
            prefix = "tab" if entry["kind"] == "table" else "fig"
            num_slug = re.sub(r"[^a-zA-Z0-9]+", "", str(entry["number"])).lower() or "x"
            out_path = target_dir / f"crop-p{page_no}-{prefix}-{num_slug}.png"
            pix = page.get_pixmap(matrix=fitz.Matrix(dpi_scale, dpi_scale), clip=clip, alpha=False)
            pix.save(str(out_path))
            w, h = _trim_and_pad_png(out_path)
            if w < 100 or h < 50:
                out_path.unlink(missing_ok=True)
                continue
            rendered.append({
                **entry,
                "path": str(out_path),
                "width": w,
                "height": h,
                "cropped": True,
            })
    return rendered
