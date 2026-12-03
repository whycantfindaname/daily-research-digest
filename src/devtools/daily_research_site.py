"""Static site generator for hosting the Cool Papers digest reader on GitHub Pages / Cloudflare Pages.

Exports pure static HTML + vendored offline KaTeX + precision-cropped PNG assets with
clean relative paths (works on any subpath like https://<user>.github.io/<repo>/).
"""
from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

from .daily_research_digest import load_config
from .daily_research_web import (
    STATIC_DIR,
    _list_available_dates,
    render_archive_page,
    render_digest_page,
)


def _rewrite_for_static(html_doc: str, *, depth: int, public_sanitize: bool = False, site_title: str = "") -> str:
    """Rewrite server-rooted URLs (/static/, /assets/, /digest/, /archive) to portable relative paths."""
    prefix = "../" * depth
    out = html_doc
    out = out.replace('href="/static/', f'href="{prefix}static/')
    out = out.replace('src="/static/', f'src="{prefix}static/')
    out = out.replace('src="/assets/', f'src="{prefix}assets/')
    out = out.replace('href="/archive"', f'href="{prefix}archive/index.html"')
    out = out.replace('href="/"', f'href="{prefix}index.html"')
    # Rewrite /digest/<YYYY-MM-DD> links (with optional query)
    out = re.sub(
        r'href="/digest/(\d{4}-\d{2}-\d{2})(?:\?[^"]*)?"',
        lambda m: f'href="{prefix}digest/{m.group(1)}/index.html"',
        out,
    )
    # Rewrite JS date-select navigation to relative path
    out = out.replace(
        "window.location.href = '/digest/' + encodeURIComponent(dateSel.value);",
        f"window.location.href = '{prefix}digest/' + encodeURIComponent(dateSel.value) + '/index.html';",
    )
    if public_sanitize:
        # Strip any local filesystem paths and private identifiers
        out = re.sub(r"/home/[A-Za-z0-9_./-]+", "[local-path]", out)
        out = re.sub(r"[A-Za-z]:\\\\Users\\\\[^\s\"<>]+", "[local-path]", out)
        out = re.sub(r"https?://[A-Za-z0-9.-]+\.ts\.net(?::\d+)?[^\s\"<>]*", "", out)
        if site_title:
            out = out.replace("Daily Research", site_title)
    return out


def export_static_site(
    config_path: Path,
    out_dir: Path,
    *,
    dates: list[str] | None = None,
    max_days: int = 30,
    public_sanitize: bool = False,
    site_title: str = "Daily Research Digest",
) -> dict:
    config = load_config(config_path)
    report_dir = Path(config["report_dir"])
    available = _list_available_dates(report_dir)
    target_dates = [d for d in (dates or available[:max_days]) if d in available]

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    # Disable Jekyll processing on GitHub Pages
    (out / ".nojekyll").write_text("", encoding="utf-8")

    # Copy vendored offline KaTeX
    katex_src = STATIC_DIR / "katex"
    if katex_src.is_dir():
        shutil.copytree(katex_src, out / "static" / "katex", dirs_exist_ok=True)

    exported_dates: list[str] = []
    copied_assets: set[str] = set()

    for day in target_dates:
        raw_html = render_digest_page(config, report_dir, day)
        if not raw_html:
            continue
        # Copy only assets actually referenced on this digest page
        for match in re.finditer(r'src="/assets/(\d{4}-\d{2}-\d{2})/([A-Za-z0-9._-]+)"', raw_html):
            a_day, fname = match.group(1), match.group(2)
            src_candidates = [
                report_dir / ".web-visuals" / a_day / fname,
                report_dir / f"{a_day}.bundle" / "assets" / fname,
            ]
            src_file = next((c for c in src_candidates if c.is_file()), None)
            if src_file is not None:
                dst = out / "assets" / a_day / fname
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst)
                copied_assets.add(f"assets/{a_day}/{fname}")

        # Remove server-only "?all_deep=1" toggle link in static build
        clean_html = re.sub(r'<a class="nav-pill" href="/digest/[^"]*\?all_deep=1">[^<]*</a>', "", raw_html)
        page_html = _rewrite_for_static(
            clean_html,
            depth=2,
            public_sanitize=public_sanitize,
            site_title=site_title if public_sanitize else "",
        )
        day_dir = out / "digest" / day
        day_dir.mkdir(parents=True, exist_ok=True)
        (day_dir / "index.html").write_text(page_html, encoding="utf-8")
        exported_dates.append(day)

        # Latest date also becomes root index.html (depth=0)
        if len(exported_dates) == 1:
            root_html = _rewrite_for_static(
                clean_html,
                depth=0,
                public_sanitize=public_sanitize,
                site_title=site_title if public_sanitize else "",
            )
            (out / "index.html").write_text(root_html, encoding="utf-8")

    # Export archive page
    archive_raw = render_archive_page(config, report_dir)
    archive_html = _rewrite_for_static(
        archive_raw,
        depth=1,
        public_sanitize=public_sanitize,
        site_title=site_title if public_sanitize else "",
    )
    archive_dir = out / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / "index.html").write_text(archive_html, encoding="utf-8")
    if not exported_dates:
        (out / "index.html").write_text(
            _rewrite_for_static(archive_raw, depth=0, public_sanitize=public_sanitize, site_title=site_title if public_sanitize else ""),
            encoding="utf-8",
        )

    return {
        "out_dir": str(out.resolve()),
        "dates": exported_dates,
        "asset_count": len(copied_assets),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Export static Cool Papers digest site for GitHub Pages")
    parser.add_argument("--config", default="configs/materials/daily_research_digest.json")
    parser.add_argument("--out", required=True)
    parser.add_argument("--dates", nargs="*")
    parser.add_argument("--max-days", type=int, default=30)
    parser.add_argument("--public-sanitize", action="store_true")
    parser.add_argument("--site-title", default="Daily Research Digest")
    args = parser.parse_args()
    res = export_static_site(
        Path(args.config).resolve(),
        Path(args.out).resolve(),
        dates=args.dates or None,
        max_days=args.max_days,
        public_sanitize=args.public_sanitize,
        site_title=args.site_title,
    )
    import json
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

