#!/usr/bin/env python3
"""Reconstruct Top-K deep-read reports for selected historical dates using the latest prompt,
two-stage model-driven PDF visual cropping, and citation resolution — without resending Feishu."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from devtools.daily_research_digest import load_config, read_json, write_json
from devtools.daily_research_report import completed_deep_read, featured_rows
from devtools.daily_research_v2 import V2Runner


def reconstruct_day(config_path: Path, day: str, *, max_papers: int = 3, budget_minutes: int = 20) -> dict:
    config = load_config(config_path)
    config["notification"] = {**(config.get("notification") or {}), "max_cards": max_papers}
    report_dir = Path(config["report_dir"])
    state_path = report_dir / ".runs" / day / "state.json"
    if not state_path.is_file():
        raise FileNotFoundError(f"State file not found for {day}: {state_path}")

    # Backup original state once before first reconstruction
    backup_path = state_path.with_name("state.json.pre-reconstruct.bak")
    if not backup_path.exists():
        shutil.copy2(state_path, backup_path)

    state = read_json(state_path)
    old_deadline = state.get("research_deadline")

    # Select top-K most relevant body-verified papers using the fixed relevance-descending ranking
    state_for_sel = {**state, "deep_read_selection": []}
    top_rows = featured_rows(config, state_for_sel)
    selected_keys = [k for k, _, _ in top_rows]
    if not selected_keys:
        return {"day": day, "reconstructed": 0, "selected": []}

    print(f"[{day}] Reconstructing Top {len(selected_keys)} papers: {selected_keys}", flush=True)
    state["deep_read_selection"] = selected_keys
    for k in selected_keys:
        cand = state["candidates"][k]
        cand.pop("deep_read", None)

    # Refresh research deadline for this reconstruction attempt
    state["research_deadline"] = (datetime.now(UTC) + timedelta(minutes=budget_minutes)).isoformat()
    write_json(state_path, state)

    runner = V2Runner(config, state)
    runner.snapshot_attempt(capture_context=False)
    ok = runner.deep_read_selected()

    # Keep the original deadline stamp if desired, or keep updated timestamp; regenerate reports & bundles ONLY (never notify!)
    if old_deadline:
        runner.state["research_deadline"] = old_deadline
    runner.save()
    runner.report()

    # Clear cached web-visuals for this day so the live Cool Papers web portal uses the newly model-chosen cropped visuals
    web_vis_dir = report_dir / ".web-visuals" / day
    if web_vis_dir.is_dir():
        shutil.rmtree(web_vis_dir, ignore_errors=True)

    summary = []
    for k in selected_keys:
        c = runner.state["candidates"][k]
        dr = completed_deep_read(runner.state, c)
        vis_ids = [v.get("visual_id") for v in ((dr or {}).get("visuals") or [])]
        summary.append({
            "key": k,
            "title": c.get("title", "")[:70],
            "completed": dr is not None,
            "relevance_level": (dr or {}).get("relevance_level"),
            "visuals": vis_ids,
            "error": (c.get("deep_read") or {}).get("error"),
        })
    print(f"[{day}] Done (all_ok={ok}): " + json.dumps(summary, ensure_ascii=False), flush=True)
    return {"day": day, "all_ok": ok, "papers": summary}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(REPO_ROOT / "configs/materials/daily_research_digest.json"))
    parser.add_argument("--dates", nargs="+", required=True)
    parser.add_argument("--max-papers", type=int, default=3)
    args = parser.parse_args()
    results = []
    for day in args.dates:
        results.append(reconstruct_day(Path(args.config), day, max_papers=args.max_papers))
    print("=== RECONSTRUCTION SUMMARY ===", flush=True)
    print(json.dumps(results, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()

