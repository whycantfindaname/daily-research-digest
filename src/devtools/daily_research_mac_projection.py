"""Run only on the Mac: project existing reports to public, minimal metadata.

No group message, quote, topic text, private link or local path crosses SSH.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

PAPER_ID = re.compile(r"\d{4}\.\d{4,5}(?:v\d+)?")
URL = re.compile(r"https?://[^\s<>\[\](){\"\x60}]+")
REPO = re.compile(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?")
NEWS_ROUTES = {
    "openai.com": ("/index/",),
    "anthropic.com": ("/news/", "/research/"),
    "www.anthropic.com": ("/news/", "/research/"),
    "blog.google": ("/",),
    "deepmind.google": ("/discover/blog/",),
    "huggingface.co": ("/blog/",),
    "github.blog": ("/",),
    "ai.meta.com": ("/blog/",),
    "www.microsoft.com": ("/en-us/research/blog/",),
    "www.reuters.com": ("/technology/", "/business/"),
    "techcrunch.com": ("/",),
    "www.theverge.com": ("/",),
}
SIGNALS = re.compile(r"多模态|大模型|模型|论文|研究|开源|智能体|训练|推理|图像|视觉|评测|agent|LLM|benchmark", re.IGNORECASE)


def paper_id(url: str) -> str:
    parts = urlsplit(url)
    if parts.netloc not in {"arxiv.org", "www.arxiv.org", "export.arxiv.org", "huggingface.co"}:
        return ""
    path = parts.path.rstrip("/")
    prefix = "/papers/" if parts.netloc == "huggingface.co" else "/abs/" if path.startswith("/abs/") else "/pdf/"
    if not path.startswith(prefix):
        return ""
    value = path.removeprefix(prefix).removesuffix(".pdf")
    return value if PAPER_ID.fullmatch(value) else ""


def public_news_url(url: str) -> str:
    """Only explicit public publication routes; drop tracking/identity in status URLs."""
    parts = urlsplit(url)
    if parts.scheme not in {"https", "http"}:
        return ""
    if parts.netloc in {"x.com", "twitter.com", "www.x.com", "www.twitter.com"}:
        match = re.fullmatch(r"/(?:[A-Za-z0-9_]+|i)/status/(\d+)/?", parts.path)
        return "https://x.com/i/status/" + match[1] if match else ""
    if parts.netloc in NEWS_ROUTES and any(parts.path.startswith(prefix) and len(parts.path) > len(prefix) for prefix in NEWS_ROUTES[parts.netloc]):
        return "https://" + parts.netloc + parts.path
    return ""


def public_repository(url: str) -> dict | None:
    parts = urlsplit(url)
    if parts.netloc != "github.com" or not REPO.fullmatch(parts.path):
        return None
    path = parts.path.rstrip("/")
    try:
        request = Request("https://api.github.com/repos" + path, headers={"User-Agent": "daily-research-public-reference", "Accept": "application/vnd.github+json"})
        with urlopen(request, timeout=4) as response:
            data = json.load(response)
        if data.get("private") is not False or data.get("visibility", "public") != "public":
            return None
        canonical = urlsplit(data["html_url"])
        if canonical.netloc != "github.com" or not REPO.fullmatch(canonical.path):
            return None
        return {"url": "https://github.com" + canonical.path, "title": data["full_name"], "summary": (data.get("description") or "公开开源仓库，具体技术内容待核验。")[:240]}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def stamp(value: str) -> str:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("missing timezone")
    return parsed.isoformat()


def group_report(path: Path, archive: Path, day: str) -> dict:
    data = json.loads((archive / (day + ".json")).read_text(encoding="utf-8"))
    meta = data["report"]
    if meta["date"] != day:
        raise ValueError("report date mismatch")
    window = data["extraction"]["window"]
    result = {"date": day, "generated_at": stamp(meta["generated_at"]), "window_start": stamp(window["since"]), "window_end": stamp(window["until"])}
    if not path.is_file() or not path.stat().st_size:
        raise ValueError("report missing")
    return result


def group_projection(path: Path, archive: Path, meta: dict) -> dict:
    # The structured resource list avoids reading raw messages/quotes into the projection.
    data = json.loads((archive / (meta["date"] + ".json")).read_text(encoding="utf-8"))
    links = {row["url"] for row in data.get("resources", []) if isinstance(row, dict) and isinstance(row.get("url"), str)}
    ids = sorted({value for url in links if (value := paper_id(url))})
    news: list[dict] = []
    for url in sorted(links):
        repo = public_repository(url)
        if repo and repo["url"] not in {item["url"] for item in news}:
            news.append(repo)
    return {**meta, "paper_ids": ids, "news": news}


def ai_report(path: Path, day: str) -> dict:
    text = path.read_text(encoding="utf-8")
    frontmatter = text.split("---", 2)
    if len(frontmatter) != 3 or not re.search(r"(?m)^date:\s*[\"']?" + re.escape(day) + r"[\"']?\s*$", frontmatter[1]):
        raise ValueError("report date mismatch")
    captured = re.search(r"(?m)^captured_at:\s*([^\n]+)", frontmatter[1])
    if not captured or not re.search(r"(?m)^##\s+来源", frontmatter[2]):
        raise ValueError("report incomplete")
    return {"date": day, "generated_at": stamp(captured[1].strip().strip("\"'"))}


def ai_projection(path: Path, meta: dict) -> dict:
    # This producer's contract is a date-pure public-source news digest.
    # Restrict extraction to its public-news sections and linked bullet entries.
    enabled = False
    ids = set()
    news: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            enabled = any(label in line for label in ("AI HOT", "橘鸦补充", "AI Trend补充"))
        if not enabled or not line.startswith("- "):
            continue
        links = URL.findall(line)
        papers = {value for url in links if (value := paper_id(url))}
        ids.update(papers)
        if papers:
            continue  # Papers follow the normal deep-read gate.
        public_links = [value for url in links if (value := public_news_url(url))]
        public = next((url for url in public_links if not url.startswith("https://x.com/")), public_links[0] if public_links else "")
        if not public or any(item["url"] == public for item in news):
            continue
        text = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", line[2:])
        text = re.sub(URL, "", text).strip()
        if not text:
            continue
        title = re.split(r"[：:。；]", text, maxsplit=1)[0].strip()[:80]
        news.append({"url": public, "title": title or "公开 AI 资讯", "summary": text[:220]})
    news.sort(key=lambda row: -len(SIGNALS.findall(row["summary"])))
    return {**meta, "paper_ids": sorted(ids), "news": news[:5]}


def project(mode: str, target: str, after: str) -> dict:
    date.fromisoformat(target)
    if after:
        date.fromisoformat(after)
    home = Path.home()
    root = home / "Desktop/code/personal-knowledge/raw"
    if mode == "wechat":
        folder = root / "local/wechat/dive-into-genai-agent"
        archive = home / ".local/state/wechat-agent-digest/archive"
        suffix = ".md"
    elif mode == "aihot":
        folder = root / "sources/个人记录/日报"
        suffix = "-aihot.md"
    else:
        raise ValueError("unknown source")
    complete: list[tuple[Path, dict]] = []
    for path in sorted(folder.glob("*" + suffix), reverse=True):
        day = path.name.removesuffix(suffix)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or day > target:
            continue
        if complete and day <= after:
            break
        try:
            date.fromisoformat(day)
            meta = group_report(path, archive, day) if mode == "wechat" else ai_report(path, day)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        complete.append((path, meta))
        if not after or day <= after:
            break
    if not complete:
        raise ValueError("no complete report")
    latest = complete[0][1]
    selected = [(path, meta) for path, meta in reversed(complete) if meta["date"] > after] if after else complete[:1]
    reports = [
        group_projection(path, archive, meta) if mode == "wechat" else ai_projection(path, meta)
        for path, meta in selected
    ]
    return {"mode": mode, "latest": latest, "reports": reports}


if __name__ == "__main__":
    try:
        mode, target, after = sys.argv[1:]
        print(json.dumps(project(mode, target, "" if after == "-" else after), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit("Mac digest projection unavailable")
