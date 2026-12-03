"""Read-only Cool Papers style interactive web reader for daily research digests.

Serves historical and live daily digests over localhost (intended for Tailscale HTTPS serve),
with vendored offline KaTeX math rendering, precision-cropped method figures and experimental
tables, two-tier brief (top <=10) + deep-read (top 3) layout, keyword highlight/filter bar,
one-click Markdown copy, image lightbox zoom, and light/dark theme toggle.
"""
from __future__ import annotations

import argparse
import html
import json
import mimetypes
import re
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .daily_research_citations import extract_reference_index, resolve_bare_citations
from .daily_research_digest import load_config
from .daily_research_pdf_crop import extract_pdf_visuals
from .daily_research_report import (
    DEEP_READ_Q6_SECTIONS,
    DEEP_READ_Q_SECTIONS,
    _feishu_clean,
    _friendly_status,
    _max_rerank,
    _paper_visuals,
    _render_rich_html,
    _text,
    _ultra_brief_summary,
    _url,
    brief_rows,
    completed_deep_read,
    deep_read_section_spec,
    featured_rows,
    paper_report_slug,
)
from .daily_research_v2 import _auto_select_deep_read_visuals

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SAFE_ASSET_RE = re.compile(r"^[A-Za-z0-9._-]+$")
STATIC_DIR = Path(__file__).resolve().parent / "static"

_CACHE_LOCK = threading.Lock()
_VISUALS_CACHE: dict[tuple[str, str], list[dict]] = {}
_REFS_CACHE: dict[str, dict[int, str]] = {}


def _list_available_dates(report_dir: Path, *, require_deep_read: bool = True) -> list[str]:
    runs_dir = report_dir / ".runs"
    if not runs_dir.is_dir():
        return []
    all_dates: list[str] = []
    deep_dates: list[str] = []
    for child in runs_dir.iterdir():
        state_file = child / "state.json"
        if not (child.is_dir() and DATE_RE.fullmatch(child.name) and state_file.is_file()):
            continue
        all_dates.append(child.name)
        if require_deep_read:
            try:
                st = json.loads(state_file.read_text(encoding="utf-8"))
                cands = st.get("candidates") or {}
                if any(completed_deep_read(st, c) for c in cands.values() if isinstance(c, dict)):
                    deep_dates.append(child.name)
            except Exception:
                continue
    chosen = deep_dates if (require_deep_read and deep_dates) else all_dates
    chosen.sort(reverse=True)
    return chosen


def _load_state(report_dir: Path, day: str) -> dict | None:
    if not DATE_RE.fullmatch(day):
        return None
    p = report_dir / ".runs" / day / "state.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def _get_ref_map(body_path: str) -> dict[int, str]:
    if not body_path:
        return {}
    with _CACHE_LOCK:
        cached = _REFS_CACHE.get(body_path)
    if cached is not None:
        return cached
    p = Path(body_path)
    refs = extract_reference_index(p.read_text(encoding="utf-8", errors="replace")) if p.is_file() else {}
    with _CACHE_LOCK:
        _REFS_CACHE[body_path] = refs
    return refs


def _locate_pdf(candidate: dict, dr: dict) -> Path | None:
    for raw in [
        candidate.get("pdf_path"),
        *(r.get("pdf_path") for r in reversed(candidate.get("reads", []))),
    ]:
        if raw and Path(raw).is_file():
            return Path(raw)
    bp = dr.get("body_path")
    if bp and Path(bp).is_file():
        pdfs = list(Path(bp).parent.glob("*.pdf"))
        if pdfs:
            return pdfs[0]
    return None


def _resolve_web_visuals(
    report_dir: Path,
    day: str,
    key: str,
    candidate: dict,
    item: dict,
    state: dict,
    sections: dict[str, str],
) -> list[dict]:
    """Return tightly cropped method figure + experimental table visuals with web URLs."""
    # 1. If deep_read already has verified cropped visuals, expose them directly
    existing = _paper_visuals(state, key, candidate, item)
    if existing and all(v.get("cropped") for v in existing) and any(v.get("placement") == "experiments" for v in existing):
        out: list[dict] = []
        web_dir = report_dir / ".web-visuals" / day
        web_dir.mkdir(parents=True, exist_ok=True)
        for v in existing:
            src = Path(v["path"])
            slug = paper_report_slug(key, candidate)
            fname = f"{slug}__{src.name}"
            dst = web_dir / fname
            if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
                dst.write_bytes(src.read_bytes())
            out.append({
                "placement": v.get("placement") or "method",
                "kind": v.get("kind") or "figure",
                "label": v.get("label") or "图表",
                "caption": v.get("caption") or "",
                "url": f"/assets/{day}/{fname}",
                "cropped": True,
            })
        return out

    # 2. Retroactive on-demand precision cropping from saved PDF (cached on disk in .web-visuals/<day>/)
    dr = completed_deep_read(state, candidate) or {}
    cache_key = (day, key)
    with _CACHE_LOCK:
        cached = _VISUALS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    pdf_path = _locate_pdf(candidate, dr)
    web_dir = report_dir / ".web-visuals" / day
    slug = paper_report_slug(key, candidate)
    result: list[dict] = []

    if pdf_path is not None:
        paper_vis_dir = web_dir / slug
        meta_file = paper_vis_dir / "manifest.json"
        available: list[dict] = []
        if meta_file.is_file():
            try:
                loaded = json.loads(meta_file.read_text(encoding="utf-8"))
                if isinstance(loaded, list) and all(Path(v["path"]).is_file() for v in loaded):
                    available = loaded
            except (OSError, ValueError, KeyError):
                available = []
        if not available:
            try:
                available = extract_pdf_visuals(pdf_path, paper_vis_dir, max_figures=5, max_tables=5)
                paper_vis_dir.mkdir(parents=True, exist_ok=True)
                meta_file.write_text(json.dumps(available, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                available = []
        chosen = _auto_select_deep_read_visuals(available, sections, dr.get("visuals"))
        for v in chosen:
            src = Path(v["path"])
            if not src.is_file():
                continue
            fname = f"{slug}__{src.name}"
            dst = web_dir / fname
            if not dst.is_file():
                dst.write_bytes(src.read_bytes())
            loc = f"{v['label']} · 第 {v['page']} 页"
            cap = str(v.get("caption_zh") or v.get("pdf_caption") or "").strip()
            result.append({
                "placement": v.get("placement") or ("experiments" if v.get("kind") == "table" else "method"),
                "kind": v.get("kind") or "figure",
                "label": v.get("label") or "图表",
                "caption": cap if cap.startswith(v["label"]) else f"{loc}｜{cap}",
                "url": f"/assets/{day}/{fname}",
                "cropped": True,
            })

    # 3. Fallback to existing bundle asset if PDF is unavailable
    if not result:
        for a in state.get("report_bundle", {}).get("assets", []):
            if a.get("candidate_id") == key:
                fname = Path(a["path"]).name
                result.append({
                    "placement": a.get("placement") or "method",
                    "kind": a.get("kind") or "figure",
                    "label": a.get("label") or "原图",
                    "caption": a.get("caption") or "",
                    "url": f"/assets/{day}/{fname}",
                    "cropped": False,
                })

    with _CACHE_LOCK:
        _VISUALS_CACHE[cache_key] = result
    return result


WEB_CSS = r"""
:root {
  --bg: #f5f5f5;
  --surface: #ffffff;
  --surface-2: #f8faf9;
  --surface-hover: #f0f7f2;
  --text: #2c313a;
  --text-strong: #111827;
  --muted: #666d78;
  --border: #e5e7eb;
  --shadow: 0 2px 10px rgba(15, 23, 42, 0.05);
  --title: #258540;
  --q-red: #c62828;
  --q-border: #f3d4d4;
  --accent: #e67e00;
  --table-head: #f3f4f6;
  --table-stripe: #fafafa;
  --code-bg: #f1f5f9;
  --code-fg: #b91c1c;
  --mark-bg: #fef08a;
  --mark-fg: #111827;
  --bar-bg: rgba(255, 255, 255, 0.94);
}
[data-theme="dark"] {
  --bg: #101318;
  --surface: #181c23;
  --surface-2: #1f2530;
  --surface-hover: #222c28;
  --text: #d8dee9;
  --text-strong: #f3f4f6;
  --muted: #9aa3b2;
  --border: #2c3340;
  --shadow: 0 4px 16px rgba(0, 0, 0, 0.35);
  --title: #4ade80;
  --q-red: #f87171;
  --q-border: #4a2a2d;
  --accent: #fb923c;
  --table-head: #222833;
  --table-stripe: #1c212a;
  --code-bg: #242b38;
  --code-fg: #fca5a5;
  --mark-bg: #854d0e;
  --mark-fg: #fef9c3;
  --bar-bg: rgba(24, 28, 35, 0.94);
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 15.5px/1.82 -apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', 'Noto Sans CJK SC', system-ui, sans-serif;
  padding-bottom: 112px;
}
a:focus-visible, button:focus-visible, select:focus-visible, summary:focus-visible {
  outline: 2px solid var(--title); outline-offset: 2px;
}
.topbar {
  position: sticky; top: 0; z-index: 40;
  background: var(--bar-bg);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border);
}
.topbar-inner {
  max-width: 1020px; margin: auto; padding: 10px 18px;
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
}
.brand {
  display: flex; align-items: center; gap: 8px;
  font-weight: 700; font-size: 16px; color: var(--title); text-decoration: none;
}
.brand-sub { font-weight: 500; font-size: 12.5px; color: var(--muted); }
.date-nav { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.date-select {
  background: var(--surface); color: var(--text-strong); border: 1px solid var(--border);
  border-radius: 8px; padding: 5px 10px; font-size: 13.5px; font-weight: 600; cursor: pointer;
}
.nav-pill {
  font-size: 13px; color: var(--muted); text-decoration: none; padding: 4px 10px;
  border-radius: 999px; border: 1px solid var(--border); background: var(--surface);
}
.nav-pill:hover { color: var(--title); border-color: var(--title); }
main { max-width: 1020px; margin: 20px auto 0; padding: 0 18px; }
.hero {
  background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
  padding: 20px 24px; margin-bottom: 20px; box-shadow: var(--shadow);
}
.hero h1 { margin: 0 0 8px; font-size: 24px; color: var(--text-strong); line-height: 1.3; }
.hero-meta { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; font-size: 13.5px; color: var(--muted); }
.status-pill {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 2px 10px; border-radius: 999px; font-size: 12.5px; font-weight: 600;
  background: #e8f5ec; color: #166534;
}
[data-theme="dark"] .status-pill { background: #143624; color: #86efac; }
.status-pill.partial { background: #fef3c7; color: #92400e; }
[data-theme="dark"] .status-pill.partial { background: #3d2c10; color: #fcd34d; }
.sec-header {
  display: flex; align-items: baseline; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  margin: 28px 0 14px;
}
.sec-header h2 { margin: 0; font-size: 19px; color: var(--text-strong); }
.sec-sub { font-size: 13px; color: var(--muted); }
.topic-legend {
  margin: -4px 0 14px; background: var(--surface); border: 1px solid var(--border);
  border-radius: 10px; padding: 8px 14px; font-size: 12.8px; color: var(--muted);
}
.topic-legend summary {
  cursor: pointer; font-weight: 600; color: var(--text); list-style: none;
  display: inline-flex; align-items: center; gap: 6px; user-select: none;
}
.topic-legend summary::-webkit-details-marker { display: none; }
.topic-legend summary::after { content: "▾"; font-size: 11px; color: var(--muted); transition: transform .15s; }
.topic-legend[open] summary::after { transform: rotate(180deg); }
.topic-legend-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 8px 14px; margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--border);
}
.topic-legend-item { display: flex; align-items: baseline; gap: 7px; line-height: 1.5; }
.topic-legend-item span:last-child { color: var(--text); }
.brief-list { display: flex; flex-direction: column; gap: 11px; }
.brief-item {
  display: flex; align-items: flex-start; gap: 14px;
  background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
  padding: 15px 18px; box-shadow: var(--shadow);
  transition: border-color .15s, box-shadow .15s, background-color .15s;
}
.brief-item.is-deep {
  border-left: 3.5px solid var(--title);
  background: linear-gradient(90deg, rgba(37, 133, 64, 0.035) 0%, var(--surface) 22%);
}
[data-theme="dark"] .brief-item.is-deep {
  background: linear-gradient(90deg, rgba(74, 222, 128, 0.06) 0%, var(--surface) 22%);
}
.brief-item:hover { border-color: var(--title); box-shadow: 0 4px 14px rgba(15, 23, 42, 0.08); }
.brief-rank { flex-shrink: 0; padding-top: 2px; }
.brief-main { flex: 1; min-width: 0; }
.brief-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 14px; }
.brief-actions { display: inline-flex; align-items: center; gap: 6px; flex-shrink: 0; white-space: nowrap; }
.btn-brief {
  display: inline-flex; align-items: center; gap: 3px;
  padding: 3px 9px; border-radius: 7px; border: 1px solid var(--border);
  background: var(--surface-2); color: var(--text); font-size: 12px; font-weight: 600;
  text-decoration: none; line-height: 1.4; transition: border-color .15s, color .15s, background-color .15s;
}
.btn-brief:hover { border-color: var(--title); color: var(--title); background: var(--surface-hover); }
.btn-brief-deep {
  background: #e8f5ec; border-color: #b7e4c7; color: #166534;
}
.btn-brief-deep:hover { background: #dcfce7; border-color: var(--title); color: #14532d; }
[data-theme="dark"] .btn-brief-deep { background: #143624; border-color: #22543d; color: #86efac; }
.brief-meta { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; margin-top: 7px; }
.brief-score { font-size: 11.5px; color: var(--muted); font-variant-numeric: tabular-nums; margin-left: 2px; }
.rank-num {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 26px; height: 24px; padding: 0 6px; border-radius: 7px;
  font-size: 12px; font-weight: 700; background: var(--surface-2); color: var(--muted);
  border: 1px solid var(--border); font-variant-numeric: tabular-nums;
}
.brief-item.is-deep .rank-num { background: var(--title); color: #fff; border-color: var(--title); }
.brief-title {
  font-weight: 650; font-size: 15.5px; color: var(--title); text-decoration: none;
  line-height: 1.44; overflow-wrap: anywhere;
}
.brief-title:hover { text-decoration: underline; }
.brief-summary { margin: 8px 0 0; font-size: 14px; color: var(--text); line-height: 1.68; max-width: 78ch; }
.paper-badges { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; margin-bottom: 6px; }
.badge {
  display: inline-block; padding: 1px 8px; border-radius: 999px;
  font-size: 11.5px; font-weight: 600; vertical-align: middle; white-space: nowrap;
}
.badge-deep { background: #dcfce7; color: #166534; }
.badge-high { background: #fee2e2; color: #991b1b; }
.badge-mid { background: #fef3c7; color: #92400e; }
.badge-low { background: #f3f4f6; color: #4b5563; }
.badge-topic { background: #e0f2fe; color: #075985; }
.badge-vis-method { background: #dcfce7; color: #166534; }
.badge-vis-exp { background: #dbeafe; color: #1e40af; }
[data-theme="dark"] .badge-deep { background: #143624; color: #86efac; }
[data-theme="dark"] .badge-high { background: #451a1a; color: #fca5a5; }
[data-theme="dark"] .badge-mid { background: #3d2c10; color: #fcd34d; }
[data-theme="dark"] .badge-low { background: #272d38; color: #9aa3b2; }
[data-theme="dark"] .badge-topic { background: #172d44; color: #7dd3fc; }
[data-theme="dark"] .badge-vis-method { background: #143624; color: #86efac; }
[data-theme="dark"] .badge-vis-exp { background: #172554; color: #93c5fd; }
.act-link {
  font-size: 12.5px; font-weight: 600; color: var(--accent); text-decoration: none;
  padding: 1px 6px; border-radius: 5px;
}
.act-link:hover { text-decoration: underline; background: rgba(230, 126, 0, 0.08); }

.paper-card {
  background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
  padding: 22px 26px; margin: 18px 0; box-shadow: var(--shadow);
  scroll-margin-top: 66px;
}
.paper-card-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; }
.paper-title { margin: 4px 0 8px; font-size: 20px; line-height: 1.4; color: var(--title); }
.paper-title a { color: inherit; text-decoration: none; }
.paper-title a:hover { text-decoration: underline; }
.paper-meta { font-size: 13px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
.paper-actions { display: flex; gap: 6px; flex-wrap: wrap; flex-shrink: 0; }
.btn-mini {
  background: var(--surface-2); color: var(--text); border: 1px solid var(--border);
  border-radius: 7px; padding: 5px 10px; font-size: 12.5px; font-weight: 600;
  cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; gap: 4px;
}
.btn-mini:hover { border-color: var(--title); color: var(--title); }
.one-liner-box {
  margin: 14px 0 10px; padding: 11px 15px; border-radius: 9px;
  background: var(--surface-2); border-left: 3.5px solid var(--title);
  font-size: 14.8px; color: var(--text-strong); line-height: 1.65;
}
.paper-body.collapsed { display: none; }
.q-heading {
  color: var(--q-red); font-size: 17.5px; font-weight: 700;
  margin: 26px 0 10px; padding-bottom: 5px; border-bottom: 1px solid var(--q-border);
}
.paper-body h3, .paper-body h4 {
  color: var(--text-strong); font-size: 15.5px; margin: 16px 0 8px;
}
.paper-body p { margin: 8px 0; }
.paper-body ul, .paper-body ol { padding-left: 22px; margin: 8px 0; }
.paper-body li { margin: 6px 0; }
.paper-body strong { color: var(--text-strong); }
.paper-body code {
  background: var(--code-bg); color: var(--code-fg);
  padding: 1px 5px; border-radius: 4px; font-size: 0.88em;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.paper-body pre {
  background: var(--surface-2); border: 1px solid var(--border);
  border-radius: 8px; padding: 12px 14px; overflow-x: auto; font-size: 13px;
}
.paper-body pre code { background: none; color: inherit; padding: 0; }
.paper-body blockquote {
  margin: 10px 0; padding: 8px 14px; border-left: 3px solid var(--title);
  background: var(--surface-2); color: var(--muted); border-radius: 0 6px 6px 0;
}
.math-block { overflow-x: auto; padding: 6px 0; text-align: center; }
.tablewrap {
  overflow-x: auto; margin: 14px 0; border: 1px solid var(--border);
  border-radius: 8px; background: var(--surface);
}
table { width: 100%; border-collapse: collapse; font-size: 13.8px; }
th, td { text-align: left; vertical-align: top; padding: 9px 11px; border-bottom: 1px solid var(--border); }
th { background: var(--table-head); color: var(--text-strong); font-weight: 600; white-space: nowrap; }
tbody tr:nth-child(even) { background: var(--table-stripe); }
tbody tr:hover { background: var(--surface-hover); }

.vis-figure {
  margin: 16px 0; padding: 12px; background: #ffffff;
  border: 1px solid var(--border); border-radius: 10px;
}
[data-theme="dark"] .vis-figure { background: #1d222b; }
.vis-img-wrap {
  background: #ffffff; border-radius: 6px; padding: 6px; text-align: center;
  cursor: zoom-in;
}
.vis-img-wrap img {
  display: block; max-width: 100%; max-height: 620px; width: auto; height: auto;
  margin: auto; border-radius: 4px;
}
.vis-cap {
  margin-top: 9px; font-size: 13.2px; color: var(--muted); line-height: 1.55;
  display: flex; align-items: baseline; gap: 6px; flex-wrap: wrap;
}
.app-bar {
  position: fixed; bottom: 14px; left: 50%; transform: translateX(-50%); z-index: 50;
  background: var(--bar-bg); backdrop-filter: blur(12px);
  border: 1px solid var(--border); border-radius: 999px;
  padding: 7px 14px; box-shadow: 0 6px 24px rgba(0, 0, 0, 0.14);
  display: flex; align-items: center; gap: 10px; max-width: calc(100vw - 24px); flex-wrap: nowrap; white-space: nowrap;
}
.app-bar input[type="search"] {
  border: 1px solid var(--border); background: var(--surface); color: var(--text-strong);
  border-radius: 999px; padding: 5px 12px; font-size: 13px; width: 200px; outline: none;
}
.app-bar input[type="search"]:focus { border-color: var(--title); }
.app-bar label { font-size: 12.5px; color: var(--muted); display: inline-flex; align-items: center; gap: 4px; cursor: pointer; user-select: none; }
.app-bar button {
  border: 1px solid var(--border); background: var(--surface); color: var(--text-strong);
  border-radius: 999px; padding: 5px 11px; font-size: 12.5px; font-weight: 600; cursor: pointer;
}
.app-bar button:hover { border-color: var(--title); color: var(--title); }
mark.kw-hl { background: var(--mark-bg); color: var(--mark-fg); padding: 0 2px; border-radius: 3px; }
.hidden-by-filter { display: none !important; }

.lightbox {
  position: fixed; inset: 0; z-index: 100; background: rgba(0, 0, 0, 0.85);
  display: none; align-items: center; justify-content: center; padding: 20px; cursor: zoom-out;
}
.lightbox.open { display: flex; }
.lightbox img {
  max-width: 96vw; max-height: 92vh; background: #fff; border-radius: 8px;
  padding: 8px; box-shadow: 0 12px 40px rgba(0, 0, 0, 0.5);
}
.toast {
  position: fixed; top: 64px; right: 20px; z-index: 90;
  background: var(--title); color: #fff; padding: 8px 16px; border-radius: 8px;
  font-size: 13.5px; font-weight: 600; box-shadow: 0 4px 14px rgba(0,0,0,0.2);
  opacity: 0; transform: translateY(-8px); transition: all .2s; pointer-events: none;
}
.toast.show { opacity: 1; transform: translateY(0); }
.archive-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(270px, 1fr)); gap: 14px; }
.archive-card {
  display: block; background: var(--surface); border: 1px solid var(--border);
  border-radius: 12px; padding: 16px 18px; text-decoration: none; color: inherit;
  box-shadow: var(--shadow); transition: border-color .15s, transform .15s;
}
.archive-card:hover { border-color: var(--title); transform: translateY(-1px); }
@media (max-width: 680px) {
  main { padding: 0 10px; }
  .hero, .paper-card { padding: 15px 14px; }
  .paper-title { font-size: 17.5px; }
  .brief-item { padding: 12px 13px; gap: 10px; }
  .brief-top { flex-direction: column; gap: 8px; }
  .paper-card-head { flex-direction: column; gap: 10px; }
  .brief-summary { max-width: none; }
  .app-bar { border-radius: 14px; bottom: 8px; padding: 6px 10px; gap: 6px; flex-wrap: wrap; white-space: normal; }
  .app-bar input[type="search"] { width: 130px; }
}
"""

WEB_JS = r"""
(function() {
  // 1. Theme restore & toggle
  const savedTheme = localStorage.getItem('digest_theme') || 'light';
  if (savedTheme === 'dark') document.documentElement.setAttribute('data-theme', 'dark');
  const themeBtn = document.getElementById('btn-theme');
  function syncThemeLabel() {
    if (!themeBtn) return;
    themeBtn.textContent = document.documentElement.getAttribute('data-theme') === 'dark' ? '☀️ 浅色' : '🌙 深色';
  }
  syncThemeLabel();
  if (themeBtn) {
    themeBtn.addEventListener('click', () => {
      const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('digest_theme', next);
      syncThemeLabel();
    });
  }

  // 2. Offline KaTeX math rendering
  if (typeof renderMathInElement === 'function') {
    renderMathInElement(document.body, {
      delimiters: [
        { left: '$$', right: '$$', display: true },
        { left: '$', right: '$', display: false },
        { left: '\\[', right: '\\]', display: true },
        { left: '\\(', right: '\\)', display: false },
      ],
      ignoredTags: ['script', 'noscript', 'style', 'textarea', 'pre', 'code'],
      throwOnError: false,
    });
  }

  // 3. Toast helper
  const toastEl = document.getElementById('toast');
  let toastTimer = null;
  function showToast(msg) {
    if (!toastEl) return;
    toastEl.textContent = msg;
    toastEl.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove('show'), 2000);
  }

  // 4. Copy Markdown buttons
  document.querySelectorAll('.btn-copy-md').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const id = btn.getAttribute('data-md-id');
      const el = id ? document.getElementById(id) : null;
      if (!el) return;
      try {
        const md = JSON.parse(el.textContent || '""');
        await navigator.clipboard.writeText(md);
        showToast('已复制完整 Q1–Q6 Markdown ✓');
      } catch (e) {
        showToast('复制失败，请手动选择');
      }
    });
  });

  // 5. Fold / unfold single & all papers
  document.querySelectorAll('.btn-toggle-paper').forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = document.getElementById(btn.getAttribute('data-target') || '');
      if (!target) return;
      const collapsed = target.classList.toggle('collapsed');
      btn.textContent = collapsed ? '展开深读' : '折叠';
    });
  });
  const toggleAllBtn = document.getElementById('btn-toggle-all');
  if (toggleAllBtn) {
    toggleAllBtn.addEventListener('click', () => {
      const bodies = Array.from(document.querySelectorAll('.paper-body'));
      const anyOpen = bodies.some((b) => !b.classList.contains('collapsed'));
      bodies.forEach((b) => {
        b.classList.toggle('collapsed', anyOpen);
        const btn = document.querySelector(`.btn-toggle-paper[data-target="${b.id}"]`);
        if (btn) btn.textContent = anyOpen ? '展开深读' : '折叠';
      });
      toggleAllBtn.textContent = anyOpen ? '全部展开' : '全部折叠';
    });
  }

  // 6. Image lightbox zoom
  const lightbox = document.getElementById('lightbox');
  const lightboxImg = document.getElementById('lightbox-img');
  if (lightbox && lightboxImg) {
    document.querySelectorAll('.vis-img-wrap img').forEach((img) => {
      img.addEventListener('click', () => {
        lightboxImg.src = img.src;
        lightboxImg.alt = img.alt;
        lightbox.classList.add('open');
      });
    });
    lightbox.addEventListener('click', () => lightbox.classList.remove('open'));
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') lightbox.classList.remove('open');
    });
  }

  // 7. Cool Papers style multi-keyword highlight & filter (skips KaTeX DOM nodes)
  const kwInput = document.getElementById('kw-input');
  const kwFilter = document.getElementById('kw-filter');
  function clearHighlights(root) {
    root.querySelectorAll('mark.kw-hl').forEach((m) => {
      m.replaceWith(document.createTextNode(m.textContent || ''));
    });
    root.normalize();
  }
  function highlightNode(root, regex) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
        const p = node.parentElement;
        if (!p || p.closest('.katex, script, style, code, pre, mark')) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      const text = node.nodeValue;
      regex.lastIndex = 0;
      if (!regex.test(text)) continue;
      regex.lastIndex = 0;
      const frag = document.createDocumentFragment();
      let last = 0, m;
      while ((m = regex.exec(text)) !== null) {
        if (m.index > last) frag.appendChild(document.createTextNode(text.slice(last, m.index)));
        const mark = document.createElement('mark');
        mark.className = 'kw-hl';
        mark.textContent = m[0];
        frag.appendChild(mark);
        last = m.index + m[0].length;
        if (!m[0].length) break;
      }
      if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
      node.parentNode.replaceChild(frag, node);
    }
  }
  function applySearch() {
    const main = document.querySelector('main');
    if (!main || !kwInput) return;
    clearHighlights(main);
    const terms = kwInput.value.trim().split(/\s+/).filter((t) => t.length >= 2);
    const onlyMatch = kwFilter && kwFilter.checked;
    const cards = Array.from(document.querySelectorAll('.brief-item, .paper-card'));
    if (!terms.length) {
      cards.forEach((c) => c.classList.remove('hidden-by-filter'));
      return;
    }
    const escaped = terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    const re = new RegExp(escaped.join('|'), 'gi');
    cards.forEach((card) => {
      const hay = (card.textContent || '').toLowerCase();
      const matched = terms.some((t) => hay.includes(t.toLowerCase()));
      card.classList.toggle('hidden-by-filter', Boolean(onlyMatch && !matched));
      if (matched) highlightNode(card, re);
    });
  }
  if (kwInput) kwInput.addEventListener('input', applySearch);
  if (kwFilter) kwFilter.addEventListener('change', applySearch);

  // 8. Date switcher
  const dateSel = document.getElementById('date-select');
  if (dateSel) {
    dateSel.addEventListener('change', () => {
      window.location.href = '/digest/' + encodeURIComponent(dateSel.value);
    });
  }
})();
"""


def _build_topic_map(config: dict) -> dict[str, tuple[str, str, str]]:
    """Map topic id -> (short_label, full_name, description) from config['topics']."""
    out: dict[str, tuple[str, str, str]] = {}
    for t in config.get("topics") or []:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        tid = str(t["id"]).strip()
        full_name = str(t.get("name") or tid).strip()
        short = re.split(r"[：:(（]", full_name, maxsplit=1)[0].strip() or full_name
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in short)
        max_len = 14 if has_cjk else 26
        if len(short) > max_len:
            short = short[:max_len].rstrip(" -—·")
        desc = " ".join(str(t.get("description") or "").split())
        out[tid] = (short, full_name, desc)
    return out


def _topic_badge_html(tid: str, topic_map: dict[str, tuple[str, str, str]]) -> str:
    info = topic_map.get(tid)
    if not info:
        return f'<span class="badge badge-topic">{html.escape(tid)}</span>'
    short, full_name, desc = info
    tip = full_name + (f"：{desc}" if desc else "") + f"（配置键：{tid}）"
    return f'<span class="badge badge-topic" title="{html.escape(tip, quote=True)}">{html.escape(short)}</span>'


def _web_brief_summary(candidate: dict, item: dict, deep_read: dict | None = None, limit: int = 190) -> str:
    """Crisp 1-2 sentence web summary that never chops mid-word or mid-number."""
    raw = ""
    if deep_read and deep_read.get("one_liner"):
        raw = str(deep_read["one_liner"]).strip()
    elif (item.get("card") or {}).get("tldr"):
        raw = str(item["card"]["tldr"]).strip()
    else:
        raw = str(item.get("explanation") or candidate.get("summary") or "").strip()
    raw = re.sub(r"\s+", " ", raw).strip()
    if not raw:
        return _ultra_brief_summary(candidate, item, deep_read)
    if len(raw) <= limit:
        return raw
    # Prefer cutting at sentence boundary within limit
    sentences = [s.strip() for s in re.split(r"(?<=[。！？])", raw) if s.strip()]
    picked = ""
    for sent in sentences:
        if len(picked) + len(sent) <= limit:
            picked += sent
        else:
            break
    if len(picked) >= 48:
        return picked
    # Otherwise cut cleanly at last Chinese/ASCII clause punctuation before limit
    head = raw[:limit]
    m = re.search(r"^(.{48,}?)[。！？；;，,][^。！？；;，,]*$", head)
    if m:
        return m.group(1).rstrip("，、；;, ") + "…"
    # Avoid splitting inside an ASCII word/number
    head = re.sub(r"[A-Za-z0-9._-]+$", "", head).rstrip("，、；;, -—:：")
    return (head or raw[:limit - 1]) + "…"


def _rel_badge_html(rel: str) -> str:
    if not rel:
        return ""
    cls = "badge-high" if rel.startswith("高") else ("badge-mid" if rel.startswith("中") else "badge-low")
    return f'<span class="badge {cls}">{html.escape(rel)}</span>'


def _paper_markdown_export(title: str, url: str, version: str, one_liner: str, spec: tuple[tuple[str, str], ...], sections: dict[str, str]) -> str:
    lines = [f"# {title}", ""]
    if url:
        lines.append(f"- 原文：{url}")
    if version:
        lines.append(f"- 版本：{version}")
    lines.append("")
    if one_liner:
        lines.extend(["## 📌 一句话速览", "", one_liner, ""])
    for field, label in spec:
        lines.extend([f"## {label}", "", str(sections.get(field) or "").strip(), ""])
    return "\n".join(lines)


def render_digest_page(
    config: dict,
    report_dir: Path,
    day: str,
    *,
    show_all_deep: bool = False,
) -> str | None:
    state = _load_state(report_dir, day)
    if state is None:
        return None
    dates = _list_available_dates(report_dir)
    project = str(config.get("project_name") or config.get("instance_id") or "Daily Research")

    # Determine deep-read papers (cap at configured max_cards=3 by default; allow ?all_deep=1 on legacy 8-paper days)
    all_completed_deep = [
        row for row in featured_rows({**config, "notification": {**(config.get("notification") or {}), "max_cards": 20}}, state)
        if completed_deep_read(state, row[1])
    ]
    eff_cfg = config
    if show_all_deep:
        eff_cfg = {**config, "notification": {**(config.get("notification") or {}), "max_cards": max(20, len(all_completed_deep))}}
    deep_list = [row for row in featured_rows(eff_cfg, state) if completed_deep_read(state, row[1])]
    brief_list = brief_rows(eff_cfg, state)
    deep_keys = {row[0] for row in deep_list}
    deep_idx_map = {row[0]: i for i, row in enumerate(deep_list, 1)}

    sel_total = len(state.get("deep_read_selection") or deep_list)
    friendly_st = _friendly_status(state, deep_done=len(all_completed_deep), deep_total=sel_total)
    is_partial = state.get("research_status") == "partial"

    date_opts = "".join(
        f'<option value="{html.escape(d)}"{" selected" if d == day else ""}>{html.escape(d)}</option>'
        for d in dates
    )

    topic_map = _build_topic_map(config)
    used_topics: list[str] = []
    for _, _, it in brief_list:
        for t in (it.get("topics") or []):
            ts = str(t)
            if ts not in used_topics:
                used_topics.append(ts)

    # Build Section 1: Ultra-concise brief Top <=10 (sorted by relevance desc)
    brief_cards_html: list[str] = []
    for idx, (key, cand, item) in enumerate(brief_list, 1):
        dr = completed_deep_read(state, cand)
        is_deep = key in deep_keys
        title_text = _text(cand.get("title") or key)
        safe_url = _url(cand.get("url"))
        badges = []
        if is_deep:
            badges.append('<span class="badge badge-deep">★ 长版深读</span>')
        if dr and dr.get("relevance_level"):
            badges.append(_rel_badge_html(str(dr["relevance_level"])))
        for t in (item.get("topics") or [])[:2]:
            badges.append(_topic_badge_html(str(t), topic_map))
        if cand.get("venue_edition"):
            badges.append(f'<span class="badge badge-deep">{html.escape(str(cand["venue_edition"]))}</span>')
        rk = _max_rerank(cand)
        if rk >= 0.25:
            badges.append(f'<span class="brief-score">Rerank {rk:.2f}</span>')

        ref_map = _get_ref_map(str((dr or {}).get("body_path") or ""))
        summary_text = _web_brief_summary(cand, item, dr)
        if ref_map:
            summary_text = resolve_bare_citations(summary_text, ref_map)

        title_el = (
            f'<a class="brief-title" href="{html.escape(safe_url, quote=True)}" target="_blank" rel="noreferrer">{html.escape(title_text)}</a>'
            if safe_url
            else f'<span class="brief-title">{html.escape(title_text)}</span>'
        )
        actions = []
        if safe_url:
            actions.append(f'<a class="btn-brief" href="{html.escape(safe_url, quote=True)}" target="_blank" rel="noreferrer">原文 ↗</a>')
        if is_deep:
            actions.append(f'<a class="btn-brief btn-brief-deep" href="#paper-{deep_idx_map[key]}">深读 ↓</a>')

        brief_cards_html.append(
            f'<article class="brief-item{" is-deep" if is_deep else ""}">'
            f'<div class="brief-rank"><span class="rank-num">{idx}</span></div>'
            f'<div class="brief-main">'
            f'<div class="brief-top">{title_el}<div class="brief-actions">{"".join(actions)}</div></div>'
            f'<div class="brief-meta">{"".join(badges)}</div>'
            f'<p class="brief-summary">{html.escape(summary_text)}</p>'
            f'</div>'
            f'</article>'
        )

    topic_legend_html = ""
    legend_ids = [tid for tid in topic_map if tid in used_topics] or list(topic_map)
    if legend_ids:
        legend_rows = []
        for tid in legend_ids:
            short, full_name, desc = topic_map[tid]
            brief_desc = (f"{desc[:68]}{'…' if len(desc) > 68 else ''}" if desc else full_name)
            if full_name != short and desc:
                brief_desc = f"{full_name}：{desc[:64]}{'…' if len(desc) > 64 else ''}"
            legend_rows.append(
                f'<div class="topic-legend-item">'
                f'<span class="badge badge-topic" title="配置键：{html.escape(tid, quote=True)}">{html.escape(short)}</span>'
                f'<span>{html.escape(brief_desc)}</span>'
                f'</div>'
            )
        topic_legend_html = (
            '<details class="topic-legend">'
            f'<summary>标签说明：当日命中 {len(legend_ids)} 个研究主题（点击展开完整含义）</summary>'
            f'<div class="topic-legend-grid">{"".join(legend_rows)}</div>'
            '</details>'
        )

    # Build Section 2: Top 3 Deep-Read Papers with Q1-Q6, KaTeX, clean paper citations & inline cropped figures/tables
    deep_cards_html: list[str] = []
    for idx, (key, cand, item) in enumerate(deep_list, 1):
        dr = completed_deep_read(state, cand)
        assert dr is not None
        spec = deep_read_section_spec(dr.get("sections")) or DEEP_READ_Q6_SECTIONS
        ref_map = _get_ref_map(str(dr.get("body_path") or ""))
        cleaned_sections = {
            f: (resolve_bare_citations(str(dr["sections"].get(f) or ""), ref_map) if ref_map else str(dr["sections"].get(f) or ""))
            for f, _ in spec
        }
        one_liner = str(dr.get("one_liner") or (item.get("card") or {}).get("tldr") or "").strip()
        if ref_map and one_liner:
            one_liner = resolve_bare_citations(one_liner, ref_map)

        visuals = _resolve_web_visuals(report_dir, day, key, cand, item, state, cleaned_sections)
        title_text = _text(cand.get("title") or key)
        safe_url = _url(cand.get("url"))
        authors = ", ".join((cand.get("authors") or [])[:5])
        if len(cand.get("authors") or []) > 5:
            authors += " et al."
        version = _text(cand.get("version") or "未核实")
        rk = _max_rerank(cand)
        rel_html = _rel_badge_html(str(dr.get("relevance_level") or ""))
        topic_badges = "".join(_topic_badge_html(str(t), topic_map) for t in (item.get("topics") or []))
        venue_badge = f'<span class="badge badge-deep">{html.escape(str(cand["venue_edition"]))}</span>' if cand.get("venue_edition") else ""

        md_export = _paper_markdown_export(title_text, safe_url, version, one_liner, spec, cleaned_sections)
        safe_md_json = json.dumps(md_export, ensure_ascii=False).replace("</", "<\\/")

        sec_blocks: list[str] = []
        for field, label in spec:
            sec_blocks.append(f'<h3 class="q-heading">{html.escape(label)}</h3>')
            sec_blocks.append(_render_rich_html(cleaned_sections[field]))
            if field in ("method", "experiments"):
                placed = [v for v in visuals if v.get("placement") == field]
                for vis in placed:
                    vbadge = (
                        '<span class="badge badge-vis-exp">核心实验表</span>'
                        if vis.get("kind") == "table"
                        else '<span class="badge badge-vis-method">原图精裁</span>'
                    )
                    sec_blocks.append(
                        f'<figure class="vis-figure">'
                        f'<div class="vis-img-wrap"><img loading="lazy" src="{html.escape(vis["url"], quote=True)}" alt="{html.escape(vis.get("label") or "图表", quote=True)}"></div>'
                        f'<figcaption class="vis-cap">{vbadge}<span>{html.escape(vis.get("caption") or "")}</span></figcaption>'
                        f'</figure>'
                    )

        meta_parts = [f"版本：{html.escape(version)}"]
        if authors:
            meta_parts.append(html.escape(authors))
        if rk > 0:
            meta_parts.append(f"Rerank：{rk:.3f}")

        title_inner = (
            f'<a href="{html.escape(safe_url, quote=True)}" target="_blank" rel="noreferrer">{html.escape(title_text)}</a>'
            if safe_url
            else html.escape(title_text)
        )
        deep_cards_html.append(
            f'<article class="paper-card" id="paper-{idx}">'
            f'<div class="paper-card-head">'
            f'<div>'
            f'<div class="paper-badges"><span class="rank-num" style="background:var(--title);color:#fff;border-color:var(--title)">精选 {idx}/{len(deep_list)}</span>{rel_html}{topic_badges}{venue_badge}</div>'
            f'<h3 class="paper-title">{title_inner}</h3>'
            f'<div class="paper-meta">{" · ".join(meta_parts)}</div>'
            f'</div>'
            f'<div class="paper-actions">'
            + (f'<a class="btn-mini" href="{html.escape(safe_url, quote=True)}" target="_blank" rel="noreferrer">原文 ↗</a>' if safe_url else "")
            + f'<button type="button" class="btn-mini btn-copy-md" data-md-id="md-paper-{idx}">复制 MD</button>'
            f'<button type="button" class="btn-mini btn-toggle-paper" data-target="body-paper-{idx}">折叠</button>'
            f'</div>'
            f'</div>'
            + (f'<div class="one-liner-box"><strong>📌 一句话速览：</strong>{html.escape(one_liner)}</div>' if one_liner else "")
            + f'<div class="paper-body" id="body-paper-{idx}">{"".join(sec_blocks)}</div>'
            f'<script type="application/json" id="md-paper-{idx}">{safe_md_json}</script>'
            f'</article>'
        )

    extra_toggle = ""
    if len(all_completed_deep) > len(deep_list) and not show_all_deep:
        extra_toggle = f'<a class="nav-pill" href="/digest/{html.escape(day)}?all_deep=1">查看当日全部 {len(all_completed_deep)} 篇深读</a>'
    elif show_all_deep and len(all_completed_deep) > 3:
        extra_toggle = f'<a class="nav-pill" href="/digest/{html.escape(day)}">切换为 Top 3 精选模式</a>'

    fstats = state.get("filtering_stats") or {}
    admitted = fstats.get("admitted") or len(state.get("candidates") or {})
    hero_stats = f"扫描候选 {admitted} 篇 · 精简速览 {len(brief_list)} 篇 · 精选深读 {len(deep_list)} 篇"

    return (
        '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{html.escape(project)} · {html.escape(day)} 论文精读日报</title>'
        '<link rel="stylesheet" href="/static/katex/katex.min.css">'
        f'<style>{WEB_CSS}</style></head><body>'
        '<header class="topbar"><div class="topbar-inner">'
        f'<a class="brand" href="/">📚 {html.escape(project)} Digest <span class="brand-sub">Cool Papers 精读版</span></a>'
        '<div class="date-nav">'
        f'<select id="date-select" class="date-select" aria-label="切换日报日期">{date_opts}</select>'
        '<a class="nav-pill" href="#brief">精简速览</a>'
        '<a class="nav-pill" href="#deep">精选深读</a>'
        '<a class="nav-pill" href="/archive">全部归档</a>'
        f'{extra_toggle}'
        '</div></div></header>'
        '<main>'
        '<section class="hero">'
        f'<h1>{html.escape(project)} · {html.escape(day)} 论文精读日报</h1>'
        '<div class="hero-meta">'
        f'<span class="status-pill{" partial" if is_partial else ""}">{html.escape(friendly_st)}</span>'
        f'<span>{html.escape(hero_stats)}</span>'
        '</div></section>'
        '<section id="brief">'
        f'<div class="sec-header"><h2>📌 精简速览（Top {len(brief_list)} 相关论文）</h2>'
        '<span class="sec-sub">按相关性从高到低排序 · 标 ★ 项下方附完整 Q1–Q6 图文深读</span></div>'
        f'{topic_legend_html}'
        f'<div class="brief-list">{"".join(brief_cards_html) or "<p>当日暂无相关论文。</p>"}</div>'
        '</section>'
        '<section id="deep">'
        f'<div class="sec-header"><h2>🔬 精选长版深读（Top {len(deep_list)} 篇 · 图文结合）</h2>'
        '<span class="sec-sub">点击任意图表可高清放大 · 支持实时关键词高亮与 Markdown 复制</span></div>'
        f'{"".join(deep_cards_html) or "<p>当日暂无已完成的深读论文。</p>"}'
        '</section>'
        '</main>'
        '<div class="app-bar" role="region" aria-label="阅读工具栏">'
        '<input id="kw-input" type="search" placeholder="关键词高亮（空格分隔）">'
        '<label><input id="kw-filter" type="checkbox"> 仅看匹配</label>'
        '<button type="button" id="btn-toggle-all">全部折叠</button>'
        '<button type="button" id="btn-theme">🌙 深色</button>'
        '<button type="button" onclick="window.scrollTo({top:0,behavior:\'smooth\'})">↑ 顶部</button>'
        '</div>'
        '<div class="lightbox" id="lightbox"><img id="lightbox-img" src="" alt=""></div>'
        '<div class="toast" id="toast"></div>'
        '<script src="/static/katex/katex.min.js"></script>'
        '<script src="/static/katex/auto-render.min.js"></script>'
        f'<script>{WEB_JS}</script>'
        '</body></html>\n'
    )


def render_archive_page(config: dict, report_dir: Path) -> str:
    dates = _list_available_dates(report_dir)
    project = str(config.get("project_name") or config.get("instance_id") or "Daily Research")
    cards: list[str] = []
    for d in dates:
        st = _load_state(report_dir, d) or {}
        deep_cnt = sum(1 for k in (st.get("deep_read_selection") or []) if completed_deep_read(st, (st.get("candidates") or {}).get(k, {})))
        brief_cnt = len(brief_rows(config, st))
        status_label = _friendly_status(st, deep_done=deep_cnt, deep_total=len(st.get("deep_read_selection") or []))
        cards.append(
            f'<a class="archive-card" href="/digest/{html.escape(d)}">'
            f'<div style="font-size:18px;font-weight:700;color:var(--title);margin-bottom:6px">{html.escape(d)}</div>'
            f'<div style="font-size:13px;color:var(--muted);margin-bottom:6px">精简 {brief_cnt} 篇 · 深读 {deep_cnt} 篇</div>'
            f'<div style="font-size:12.5px;color:var(--text)">{html.escape(status_label)}</div>'
            f'</a>'
        )
    return (
        '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{html.escape(project)} · 论文日报归档</title>'
        f'<style>{WEB_CSS}</style></head><body>'
        '<header class="topbar"><div class="topbar-inner">'
        f'<a class="brand" href="/">📚 {html.escape(project)} Digest <span class="brand-sub">历史归档</span></a>'
        '</div></header>'
        '<main><div class="sec-header"><h2>📅 每日论文精读归档</h2>'
        f'<span class="sec-sub">共 {len(dates)} 期</span></div>'
        f'<div class="archive-grid">{"".join(cards) or "<p>暂无归档日报。</p>"}</div>'
        '</main>'
        '<div class="app-bar"><button type="button" id="btn-theme">🌙 深色</button></div>'
        f'<script>{WEB_JS}</script></body></html>\n'
    )


def make_handler(config_path: Path):
    class DigestWebHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send(self, status: int, body: bytes, content_type: str, *, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)
            config = load_config(config_path)
            report_dir = Path(config["report_dir"])

            if path == "/health":
                payload = json.dumps({"ok": True, "dates": _list_available_dates(report_dir)}, ensure_ascii=False).encode("utf-8")
                self._send(HTTPStatus.OK, payload, "application/json; charset=utf-8")
                return

            if path == "/" or path == "":
                dates = _list_available_dates(report_dir)
                target = f"/digest/{dates[0]}" if dates else "/archive"
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", target)
                self.end_headers()
                return

            if path == "/archive":
                body = render_archive_page(config, report_dir).encode("utf-8")
                self._send(HTTPStatus.OK, body, "text/html; charset=utf-8")
                return

            if path.startswith("/digest/"):
                day = path.removeprefix("/digest/").strip("/")
                show_all = qs.get("all_deep", ["0"])[0] in {"1", "true", "yes"}
                html_doc = render_digest_page(config, report_dir, day, show_all_deep=show_all)
                if html_doc is None:
                    self._send(HTTPStatus.NOT_FOUND, b"Digest not found", "text/plain; charset=utf-8")
                    return
                self._send(HTTPStatus.OK, html_doc.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path.startswith("/assets/"):
                parts = path.removeprefix("/assets/").split("/", 1)
                if len(parts) != 2 or not DATE_RE.fullmatch(parts[0]) or not SAFE_ASSET_RE.fullmatch(parts[1]):
                    self._send(HTTPStatus.BAD_REQUEST, b"Invalid asset path", "text/plain; charset=utf-8")
                    return
                day, fname = parts
                candidates = [
                    report_dir / ".web-visuals" / day / fname,
                    report_dir / f"{day}.bundle" / "assets" / fname,
                ]
                target_file = next((c for c in candidates if c.is_file()), None)
                if target_file is None:
                    self._send(HTTPStatus.NOT_FOUND, b"Asset not found", "text/plain; charset=utf-8")
                    return
                ctype = mimetypes.guess_type(target_file.name)[0] or "application/octet-stream"
                self._send(HTTPStatus.OK, target_file.read_bytes(), ctype, extra_headers={"Cache-Control": "public, max-age=3600"})
                return

            if path.startswith("/static/katex/"):
                rel = path.removeprefix("/static/katex/")
                target_file = (STATIC_DIR / "katex" / rel).resolve()
                base = (STATIC_DIR / "katex").resolve()
                if not str(target_file).startswith(str(base)) or not target_file.is_file():
                    self._send(HTTPStatus.NOT_FOUND, b"Static asset not found", "text/plain; charset=utf-8")
                    return
                ctype = mimetypes.guess_type(target_file.name)[0] or "application/octet-stream"
                if target_file.suffix == ".woff2":
                    ctype = "font/woff2"
                self._send(HTTPStatus.OK, target_file.read_bytes(), ctype, extra_headers={"Cache-Control": "public, max-age=86400"})
                return

            self._send(HTTPStatus.NOT_FOUND, b"Not found", "text/plain; charset=utf-8")

    return DigestWebHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Cool Papers style read-only web portal for daily research digests")
    parser.add_argument("--config", default="configs/materials/daily_research_digest.json")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8769)
    args = parser.parse_args()
    cfg_path = Path(args.config).resolve()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(cfg_path))
    print(f"daily_research_web serving {cfg_path} on http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

