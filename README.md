# Daily Research Digest

An evidence-first, resumable daily academic paper discovery, global vector/reranker screening, Q1–Q6 deep-reading, precision PDF figure/table cropping, Feishu/Lark notification, and **Cool Papers–style interactive web reader** pipeline.

## Key Features

- **Multi-source daily discovery with persistent deduplication**: arXiv `/list/<cat>/new` & RSS/API, Hugging Face Daily Papers, Crossref journals, OpenAlex, Semantic Scholar, and incremental top-conference feeds via `papers.cool` (`CVPR`, `ICCV`, `ECCV`, `ICLR`, `ICML`, `NeurIPS`, `AAAI`, `ACL`, `EMNLP`) with direct PDF URL resolution (`OpenReview`, `ACL Anthology`, `CVF`).
- **Single-pass global GPU ranking (`Ranking.rank_pool`)**: Embeds the full daily candidate pool in one batch, reranks the top-K candidates with `Qwen3-Reranker-8B` (or API backends), and avoids deadline starvation.
- **Two-tier reader-friendly digest**:
  - **Brief shortlist (Top ≤10)**: ultra-concise 1-sentence summaries sorted strictly by relevance descending.
  - **Deep read (Top 3)**: Q1–Q6 structured essays written in clear, natural academic prose (no bare `[22,23]` numeric citations — automatically resolved to paper/method names from the paper's `References`).
- **Two-stage model-driven PDF visual cropping**: Fast full-PDF visual indexing (main body + appendix) lets the deep-read model autonomously pick the most informative architecture figure (Q3) and experimental tables (Q4), followed by PyMuPDF geometry-accurate on-demand cropping (no full-page screenshots).
- **Cool Papers–style Web Reader & Static Site Generator**:
  - Eye-friendly light card layout + one-click dark mode, vendored **offline KaTeX** math rendering, zebra-striped Markdown tables, click-to-zoom figure/table lightbox, one-click Markdown copy, and floating multi-keyword highlight & filter bar.
  - Serve privately (`python -m devtools.daily_research_web`) or export pure static HTML/assets for **GitHub Pages / Cloudflare Pages** (`python -m devtools.daily_research_site --out site/ --public-sanitize`).

## Quickstart

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e . pymupdf pillow jsonschema pytest

# Copy and edit example configs
cp configs/materials/daily_research_host.example.json configs/materials/daily_research_host.json
cp configs/materials/daily_research_digest.example.json configs/materials/daily_research_digest.json

# Run daily digest
PYTHONPATH=src python -m devtools.daily_research_digest start --config configs/materials/daily_research_digest.json

# Start local Cool Papers web reader
PYTHONPATH=src python -m devtools.daily_research_web --config configs/materials/daily_research_digest.json --port 8769

# Export static site for GitHub Pages
PYTHONPATH=src python -m devtools.daily_research_site --config configs/materials/daily_research_digest.json --out site/ --public-sanitize
```

## Testing

```bash
PYTHONPATH=src pytest -q
```
