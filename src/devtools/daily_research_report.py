"""Offline reports from saved assessments; no research, downloads or notification.

Body cards require saved body evidence. Figure pixels are used only when the
validated card references an image actually supplied in a candidate read.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from PIL import Image

from .daily_research_sources import correct_assessment_scope, saved_aliases

BODY_LEVELS = {"key_body", "body_and_figures"}
DEEP_READ_Q6_SECTIONS = (
    ('problem', 'Q1. 这篇论文试图解决什么问题？'),
    ('related_work', 'Q2. 有哪些相关研究？'),
    ('method', 'Q3. 论文如何解决这个问题？'),
    ('experiments', 'Q4. 论文做了哪些实验？'),
    ('future_and_limitations', 'Q5. 有什么可以进一步探索的点？'),
    ('summary_and_fit', 'Q6. 总结一下论文的主要内容'),
)
DEEP_READ_Q_SECTIONS = (
    ('problem_and_prior', 'Q1. 解决什么问题？与前人工作差在哪？'),
    ('method', 'Q2. 核心思路与方法怎么做的？'),
    ('experiments', 'Q3. 做了哪些实验？关键结果与消融'),
    ('limitations_and_future', 'Q4. 局限、最脆弱假设与可探索方向'),
    ('research_fit', 'Q5. 与我当前研究的关联'),
)
DEEP_READ_SECTIONS = (
    ('problem', '研究问题与价值'),
    ('prior_work', '前人工作及不足'),
    ('author_reasoning', '推断：作者可能的思考路径'),
    ('intuition', '核心 intuition'),
    ('method', '方法与真实例子的 pipeline'),
    ('math', '核心数学推导'),
    ('experiments', '实验：Question → Experiment → Answer'),
    ('takeaways', 'Takeaways'),
    ('fragile_assumption', '最脆弱的假设'),
    ('reproduction', '一周最小复现实验'),
    ('counterexample', '反例'),
    ('follow_up', 'Novel follow-up idea'),
)
READ_LABELS = {
    "key_body": "已读关键正文",
    "body_and_figures": "已读正文与图表",
    "search_summary": "仅摘要初筛",
}
STATUS_LABELS = {
    "completed": "已完成",
    "partial": "部分完成",
    "running": "进行中",
    "pending": "待开始",
    "failed": "失败",
    "interrupted": "已中断",
}
CSS = """
:root{color-scheme:light;--bg:#f5f5f5;--surface:#ffffff;--surface-2:#f8faf9;
--text:#2c313a;--muted:#666d78;--border:#e5e7eb;--title:#258540;--q-red:#c62828;--accent:#e67e00;--table-head:#f3f4f6;--table-stripe:#fafafa}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);overflow-wrap:anywhere;
font:15.5px/1.8 -apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei','Noto Sans CJK SC',system-ui,sans-serif}
main{max-width:980px;margin:auto;padding:28px 20px 80px}
h1{font-size:26px;color:var(--title);line-height:1.35;margin:0 0 12px}
h2{font-size:20px;color:#1f2937;margin:32px 0 14px;padding-bottom:6px;border-bottom:2px solid #e8f5ec}
h2.q-heading,h3.q-heading,h4.q-heading{color:var(--q-red);border-bottom:1px solid #f5d7d7;margin-top:26px;padding-bottom:5px}
h3{font-size:17px;color:#1f2937;margin:22px 0 10px}
h4{font-size:15.5px;color:#374151;margin:18px 0 8px}
p{margin:10px 0;white-space:pre-wrap}
a{color:var(--title);text-decoration:none;text-underline-offset:3px;overflow-wrap:anywhere}
a:hover{text-decoration:underline;color:var(--accent)}
a:focus-visible,summary:focus-visible{outline:2px solid var(--title);outline-offset:3px}
nav{display:flex;flex-wrap:wrap;gap:14px;background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:10px 16px;margin:16px 0 24px;box-shadow:0 1px 4px rgba(0,0,0,.04)}
nav a{font-weight:600;color:#374151}nav a:hover{color:var(--title)}
article{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:22px 24px;margin:18px 0;box-shadow:0 2px 10px rgba(0,0,0,.04)}
figure{margin:18px 0;padding:12px;background:#fff;border:1px solid var(--border);border-radius:10px;text-align:center}
img{display:block;max-width:100%;height:auto;margin:auto;background:white;border-radius:4px}
figcaption{color:var(--muted);font-size:13.5px;margin-top:10px;text-align:left;line-height:1.6;white-space:pre-wrap}
.tablewrap{overflow-x:auto;margin:14px 0;border:1px solid var(--border);border-radius:8px;background:#fff}
table{width:100%;border-collapse:collapse;font-size:14px}
#list+.tablewrap table{table-layout:fixed;min-width:740px}
#list+.tablewrap th:nth-child(3){width:120px}
#list+.tablewrap th:nth-child(4){width:170px}
th,td{text-align:left;vertical-align:top;padding:10px 12px;border-bottom:1px solid var(--border)}
th{background:var(--table-head);color:#374151;font-weight:600}
tbody tr:nth-child(even){background:var(--table-stripe)}
tbody tr:hover{background:#f0f7f2}
ul,ol{padding-left:22px;margin:8px 0}li{margin:6px 0;overflow-wrap:anywhere}
code{background:#f1f5f9;color:#b91c1c;padding:1px 5px;border-radius:4px;font-size:0.9em;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
pre{background:#f8fafc;border:1px solid var(--border);border-radius:8px;padding:12px 14px;overflow-x:auto;font-size:13px;line-height:1.55}
pre code{background:none;color:inherit;padding:0}
blockquote{margin:12px 0;padding:8px 14px;border-left:3px solid var(--title);background:var(--surface-2);color:#4b5563;border-radius:0 6px 6px 0}
details{background:var(--surface);border:1px solid var(--border);padding:14px 18px;border-radius:10px;margin:12px 0}
summary{cursor:pointer;font-weight:600;color:#1f2937}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600;margin-right:6px;vertical-align:middle}
.badge-high{background:#dcfce7;color:#166534}.badge-mid{background:#fef3c7;color:#92400e}.badge-low{background:#f3f4f6;color:#4b5563}
.note{color:var(--muted);font-size:14px}
@media(max-width:640px){main{padding:16px 12px 56px}h1{font-size:21px}article{padding:15px}h2{font-size:18px}table{min-width:480px}}
"""


def _text(value: Any) -> str:
    return str(value) if value is not None else ""


def _md(value: Any) -> str:
    """Keep source text literal, including HTML, Markdown links and table pipes."""
    value = html.escape(_text(value), quote=False)
    return re.sub(r"([\\`*_{}\[\]()#+.!|>~-])", r"\\\1", value).replace("\n", "<br>")


def _url(value: Any) -> str:
    value = _text(value).strip()
    if any(ord(char) < 32 or char.isspace() for char in value) or "\\" in value:
        return ""
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() in {"http", "https"}
            and parsed.hostname
            and not parsed.username
        ):
            return quote(value, safe=":/?#[]@!$&'*+,;=%~-._")
    except ValueError:
        pass
    return ""


def _link(label: Any, url: Any, *, markdown: bool) -> str:
    safe_url = _url(url)
    escaped = _md(label) if markdown else html.escape(_text(label))
    if not safe_url:
        return escaped + ("（来源链接缺失或无效）" if url else "")
    if markdown:
        return f"[{escaped}](<{safe_url}>)"
    return (
        f'<a href="{html.escape(safe_url, quote=True)}" rel="noreferrer">{escaped}</a>'
    )


def _rows(state: dict, *, reader: bool = True) -> list[tuple[str, dict, dict]]:
    """Present each candidate once while merging its topic-specific relations."""
    grouped: dict[str, dict] = {}
    aliases = saved_aliases(state.get("candidates", {})) if reader else {}
    for item in (state.get("analysis") or {}).get("items", []):
        key = item.get("candidate_id", "")
        if key not in state.get("candidates", {}):
            continue
        item = correct_assessment_scope(state["candidates"][key], item)
        if reader and not item.get("topics") and state["candidates"][key].get("abstract_judgment", {}).get("decision") in {"discard", "skip"}:
            continue
        key = aliases.get(key, key)
        if key not in grouped:
            grouped[key] = {**item, "topics": list(item.get("topics", []))}
            if isinstance(item.get("card"), dict):
                grouped[key]["card"] = {
                    **item["card"],
                    "relations": list(item["card"].get("relations", [])),
                }
            continue
        row = grouped[key]
        if (item.get("read_level") in BODY_LEVELS, bool(item.get("card"))) > (
            row.get("read_level") in BODY_LEVELS,
            bool(row.get("card")),
        ):
            prior_topics = row["topics"]
            prior_relations = (row.get("card") or {}).get("relations", [])
            row = {**item, "topics": prior_topics}
            if item.get("card"):
                row["card"] = {**item["card"], "relations": list(prior_relations)}
            grouped[key] = row
        row["topics"] = list(dict.fromkeys(row["topics"] + item.get("topics", [])))
        if row.get("card") and item.get("card"):
            relations = row["card"]["relations"]
            for relation in item["card"].get("relations", []):
                if relation not in relations:
                    relations.append(relation)
    return [(key, state["candidates"][key], item) for key, item in grouped.items()]


def _summary_scope(item: dict) -> str:
    if (item.get("scope_correction") or {}).get("available") == "unavailable":
        return "正文依据缺失，待核验"
    return "仅摘要初筛" if item.get("read_level") == "search_summary" else "正文依据缺失，待核验"


def _body(candidate: dict, item: dict) -> bool:
    if correct_assessment_scope(candidate, item).get("read_level") not in BODY_LEVELS:
        return False
    paths = {entry.get("path") for entry in item.get("evidence", [])}
    return any(
        read.get("path") in paths
        and Path(read["path"]).is_file()
        and Path(read["path"]).stat().st_size > 0
        and (
            not candidate.get("version") or read.get("version") == candidate["version"]
        )
        for read in candidate.get("reads", [])
        if read.get("path")
    )


RELEVANCE_LEVEL_RANK = {
    "高（建议精读）": 3,
    "中（借用模块）": 2,
    "低（了解即可）": 1,
}


def _max_rerank(candidate: dict) -> float:
    return max((float(v.get("rerank", 0.0)) for v in (candidate.get("ranking") or {}).values()), default=0.0)


def _max_similarity(candidate: dict) -> float:
    return max((float(v.get("similarity", 0.0)) for v in (candidate.get("ranking") or {}).values()), default=0.0)


def _paper_relevance_key(state: dict, row: tuple[str, dict, dict]) -> tuple:
    _, candidate, item = row
    dr = completed_deep_read(state, candidate)
    rel_rank = RELEVANCE_LEVEL_RANK.get(str((dr or {}).get("relevance_level") or "").strip(), 0)
    return (
        rel_rank,
        bool(item.get("curated")),
        bool(item.get("focus")),
        _body(candidate, item),
        _max_rerank(candidate),
        _max_similarity(candidate),
    )


def featured_rows(config: dict, state: dict) -> list[tuple[str, dict, dict]]:
    """Select the top deep-read paper shortlist, strictly preserving relevance-descending order."""
    notif = config.get("notification") or {}
    cap = notif.get("deep_max_papers") if isinstance(notif.get("deep_max_papers"), int) else notif.get("max_cards")
    if not isinstance(cap, int) or cap < 1:
        return []
    rows = [
        row for row in _rows(state)
        if row[2].get("source_type") == "paper"
        and row[2].get("topics")
        and row[2].get("card")
        and _body(row[1], row[2])
    ]
    by_key = {row[0]: row for row in rows}
    ranked = sorted(
        rows,
        key=lambda row: (
            bool(row[2].get("curated")),
            bool(row[2].get("focus")),
            _max_rerank(row[1]),
            _max_similarity(row[1]),
        ),
        reverse=True,
    )
    saved_sel = state.get("deep_read_selection")
    if saved_sel:
        selected_rows = [by_key[k] for k in saved_sel[:cap] if k in by_key]
        # Re-order completed deep reads strictly from highest relevance to lowest relevance
        if selected_rows and any(completed_deep_read(state, r[1]) for r in selected_rows):
            selected_rows.sort(key=lambda r: _paper_relevance_key(state, r), reverse=True)
        return selected_rows
    return ranked[:cap]


def _is_paper_row(key: str, candidate: dict, item: dict) -> bool:
    if item.get("source_type") == "paper" or candidate.get("source_type") == "paper":
        return True
    if candidate.get("source_type") in {"blog", "web", "engineering"}:
        return False
    return key.startswith(("arxiv:", "doi:"))


def brief_rows(config: dict, state: dict) -> list[tuple[str, dict, dict]]:
    """Return up to brief_max_papers (default 10) relevant papers sorted strictly by relevance descending.

    Deep-read featured papers always occupy the leading slots in relevance order, followed by the next
    most relevant papers (body-read or topic-matched abstract-screened).
    """
    notif = config.get("notification") or {}
    brief_cap = notif.get("brief_max_papers")
    if not isinstance(brief_cap, int) or brief_cap < 1:
        brief_cap = 10
    deep_list = featured_rows(config, state)
    deep_keys = {row[0] for row in deep_list}
    candidates_pool = [
        row for row in _rows(state)
        if row[0] not in deep_keys
        and _is_paper_row(row[0], row[1], row[2])
        and row[2].get("topics")
        and (row[1].get("abstract_judgment") or {}).get("decision") not in {"skip", "discard"}
    ]
    candidates_pool.sort(key=lambda row: _paper_relevance_key(state, row), reverse=True)
    return (deep_list + candidates_pool)[:brief_cap]


def _ultra_brief_summary(candidate: dict, item: dict, deep_read: dict | None = None) -> str:
    """One crisp sentence (<= 95 chars) for the ultra-concise brief list."""
    raw = ""
    if deep_read and deep_read.get("one_liner"):
        raw = str(deep_read["one_liner"]).strip()
    elif (item.get("card") or {}).get("tldr"):
        raw = str(item["card"]["tldr"]).strip()
    else:
        raw = str(item.get("explanation") or candidate.get("summary") or "").strip()
        raw = re.split(r"(?<=[。！？])|(?<=[.!?])\s+", raw, maxsplit=1)[0].strip()
    raw = _feishu_clean(raw)
    if len(raw) > 95:
        raw = raw[:92].rstrip("，、；;, ") + "…"
    return raw or "相关论文（详见原文）。"


def _web_digest_url(config: dict, state: dict, anchor: str = "") -> str:
    base = str((config.get("notification") or {}).get("web_base_url") or state.get("web_base_url") or "").strip().rstrip("/")
    day = str(state.get("date") or "").strip()
    if not base or not day:
        return _url(state.get("report_url"))
    url = f"{base}/digest/{day}"
    if anchor:
        url += f"#{anchor}"
    return _url(url)


def _friendly_status(state: dict, *, deep_done: int = 0, deep_total: int = 0) -> str:
    raw = state.get("research_status", "")
    base = STATUS_LABELS.get(raw, raw or "待核实")
    if raw == "partial" and deep_total > 0 and deep_done >= deep_total:
        return f"{base}（精选深读 {deep_done}/{deep_total} 已全部完成；部分上游候选/源留待续扫）"
    if raw == "partial" and state.get("stop_reason"):
        reason = str(state["stop_reason"]).strip().rstrip("。")
        if len(reason) <= 40:
            return f"{base}（{reason}）"
    return base


def deep_read_section_spec(sections: dict | None) -> tuple[tuple[str, str], ...] | None:
    if not isinstance(sections, dict):
        return None
    keys = set(sections)
    if keys == {key for key, _ in DEEP_READ_Q6_SECTIONS}:
        return DEEP_READ_Q6_SECTIONS
    if keys == {key for key, _ in DEEP_READ_Q_SECTIONS}:
        return DEEP_READ_Q_SECTIONS
    if keys == {key for key, _ in DEEP_READ_SECTIONS}:
        return DEEP_READ_SECTIONS
    return None


def is_q6_deep_read(deep_read: dict | None) -> bool:
    return bool(deep_read) and deep_read_section_spec(deep_read.get("sections")) == DEEP_READ_Q6_SECTIONS


def is_q5_deep_read(deep_read: dict | None) -> bool:
    return bool(deep_read) and deep_read_section_spec(deep_read.get("sections")) == DEEP_READ_Q_SECTIONS


_LATEX_SYMBOL_MAP = (
    (r"\\longrightarrow", "→"),
    (r"\\rightarrow", "→"),
    (r"\\to\b", "→"),
    (r"\\leftarrow", "←"),
    (r"\\leftrightarrow", "↔"),
    (r"\\Rightarrow", "⇒"),
    (r"\\times", "×"),
    (r"\\cdot", "·"),
    (r"\\leq", "≤"),
    (r"\\le\b", "≤"),
    (r"\\geq", "≥"),
    (r"\\ge\b", "≥"),
    (r"\\neq", "≠"),
    (r"\\ne\b", "≠"),
    (r"\\approx", "≈"),
    (r"\\pm", "±"),
    (r"\\infty", "∞"),
    (r"\\notin", "∉"),
    (r"\\in\b", "∈"),
    (r"\\subseteq", "⊆"),
    (r"\\subset", "⊂"),
    (r"\\cup", "∪"),
    (r"\\cap", "∩"),
    (r"\\sum", "Σ"),
    (r"\\prod", "Π"),
    (r"\\forall", "∀"),
    (r"\\exists", "∃"),
    (r"\\nabla", "∇"),
    (r"\\partial", "∂"),
    (r"\\alpha", "α"),
    (r"\\beta", "β"),
    (r"\\gamma", "γ"),
    (r"\\delta", "δ"),
    (r"\\varepsilon", "ε"),
    (r"\\epsilon", "ε"),
    (r"\\theta", "θ"),
    (r"\\lambda", "λ"),
    (r"\\mu", "μ"),
    (r"\\pi\b", "π"),
    (r"\\sigma", "σ"),
    (r"\\tau", "τ"),
    (r"\\varphi", "φ"),
    (r"\\phi", "φ"),
    (r"\\omega", "ω"),
    (r"\\Delta", "Δ"),
    (r"\\Sigma", "Σ"),
    (r"\\Omega", "Ω"),
    (r"\\Theta", "Θ"),
)


def _feishu_math_readable(expr: str) -> str:
    s = expr.strip()
    # Simplify \frac{a}{b} (non-nested braces)
    for _ in range(3):
        s_new = re.sub(r"\\frac\{([^{}]+)\}\{([^{}]+)\}", r"(\1)/(\2)", s)
        if s_new == s:
            break
        s = s_new
    # Unwrap styling commands like \text{...}, \mathcal{...}, \mathbb{...}, \mathrm{...}, \mathbf{...}
    for _ in range(3):
        s_new = re.sub(
            r"\\(?:text|mathrm|mathbf|mathit|mathcal|mathbb|operatorname|hat|tilde|bar|vec|boldsymbol)\{([^{}]+)\}",
            r"\1",
            s,
        )
        if s_new == s:
            break
        s = s_new
    for pattern, repl in _LATEX_SYMBOL_MAP:
        s = re.sub(pattern, repl, s)
    s = s.replace(r"\|", "||").replace(r"\{", "{").replace(r"\}", "}")
    s = re.sub(r"\\[,;! ]", " ", s)
    s = re.sub(r"\\(?:left|right|big|Big|bigl|bigr)\b", "", s)
    # Remove simple brace wrappers around subscripts/superscripts like _{KL} -> _KL
    s = re.sub(r"([_^])\{([A-Za-z0-9,+-]+)\}", r"\1\2", s)
    return re.sub(r"\s+", " ", s).strip()


def _feishu_normalize_math_and_code(value: Any) -> str:
    text_val = _text(value)
    text_val = re.sub(r"\$\$(.+?)\$\$", lambda m: _feishu_math_readable(m.group(1)), text_val, flags=re.S)
    text_val = re.sub(r"\$([^$\n]+)\$", lambda m: _feishu_math_readable(m.group(1)), text_val)
    text_val = re.sub(r"`([^`\n]+)`", r"\1", text_val)
    return re.sub(r"[ \t]+", " ", text_val).strip()


def _feishu_clean(value: Any) -> str:
    """Keep Feishu native text clean: strip raw Markdown bold markers and stray LaTeX delimiters."""
    text_val = _feishu_normalize_math_and_code(value)
    text_val = re.sub(r"\*\*([^*]+)\*\*", r"\1", text_val)
    return re.sub(r"[ \t]+", " ", text_val).strip()


def _feishu_inline_spans(raw_line: str, *, prefix: str = "") -> list[dict]:
    """Convert a single Markdown line into native Feishu post spans with real bold emphasis."""
    normalized = _feishu_normalize_math_and_code(raw_line)
    parts = re.split(r"(\*\*[^*\n]+?\*\*)", normalized)
    spans: list[dict] = []
    if prefix:
        spans.append({"tag": "text", "text": prefix})
    for part in parts:
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            inner = part[2:-2]
            if inner:
                spans.append({"tag": "text", "text": inner, "style": ["bold"]})
        else:
            spans.append({"tag": "text", "text": part})
    if len(spans) >= 2 and spans[0]["text"] in {"• ", "  ◦ "} and spans[1].get("style") == ["bold"]:
        spans[1]["text"] = spans[0]["text"] + spans[1]["text"]
        spans.pop(0)
    elif len(spans) >= 2 and spans[0].get("style") is None and spans[1].get("style") is None:
        spans[0]["text"] += spans[1]["text"]
        spans.pop(1)
    if not spans:
        return [{"tag": "text", "text": _feishu_clean(raw_line) or "—"}]
    return spans


def _markdown_to_feishu_rows(md_text: str) -> list[list[dict]]:
    """Render structured Markdown Q-section content into scannable Feishu native post rows."""
    rows: list[list[dict]] = []
    in_code_fence = False
    math_block_buf: list[str] | None = None
    for raw_line in (md_text or "").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if stripped == "$$":
            if math_block_buf is None:
                math_block_buf = []
            else:
                expr = _feishu_math_readable(" ".join(math_block_buf))
                if expr:
                    rows.append([{"tag": "text", "text": "  " + expr}])
                math_block_buf = None
            continue
        if math_block_buf is not None:
            math_block_buf.append(stripped)
            continue
        if not stripped:
            continue
        if re.fullmatch(r"[-*_]{3,}", stripped):
            continue
        if re.fullmatch(r"\|?[\s:-]+\|[\s|:-]*", stripped):
            continue
        if in_code_fence:
            rows.append([{"tag": "text", "text": "  " + stripped}])
            continue
        h_match = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if h_match:
            rows.append([{"tag": "text", "text": "▸ " + _feishu_clean(h_match.group(2)), "style": ["bold"]}])
            continue
        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
            cells = [_feishu_clean(c) for c in stripped.strip("|").split("|")]
            cells = [c for c in cells if c]
            if cells:
                rows.append([{"tag": "text", "text": "• " + " ｜ ".join(cells)}])
            continue
        nested_li = re.match(r"^(\s{2,})(?:[-*•])\s+(.+)$", raw_line)
        if nested_li:
            rows.append(_feishu_inline_spans(nested_li.group(2), prefix="  ◦ "))
            continue
        top_li = re.match(r"^(?:[-*•])\s+(.+)$", stripped)
        if top_li:
            rows.append(_feishu_inline_spans(top_li.group(1), prefix="• "))
            continue
        num_li = re.match(r"^(\d+\.)\s+(.+)$", stripped)
        if num_li:
            rows.append(_feishu_inline_spans(num_li.group(2), prefix=num_li.group(1) + " "))
            continue
        rows.append(_feishu_inline_spans(stripped))
    if math_block_buf:
        expr = _feishu_math_readable(" ".join(math_block_buf))
        if expr:
            rows.append([{"tag": "text", "text": "  " + expr}])
    return rows or [[{"tag": "text", "text": "—"}]]

def _render_rich_html(md_text: str) -> str:
    """Safe Markdown-to-HTML renderer supporting tables, lists, code blocks, blockquotes, and math-safe inline formatting."""
    def inline(s: str) -> str:
        # Protect $...$ and $$...$$ math spans before Markdown emphasis so _ / * inside LaTeX are preserved
        placeholders: list[str] = []

        def _stash(m: re.Match[str]) -> str:
            placeholders.append(html.escape(m.group(0)))
            return f"@@MATHTOKEN{len(placeholders) - 1}@@"

        protected = re.sub(r"\$\$.+?\$\$|\$(?!\s)(?:\\.|[^$\n])+?(?<!\s)\$", _stash, s)
        esc = html.escape(protected)
        esc = re.sub(r"`([^`]+)`", r"<code>\1</code>", esc)
        esc = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc)
        esc = re.sub(r"(?<![A-Za-z0-9*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![A-Za-z0-9*])", r"<em>\1</em>", esc)
        for idx, val in enumerate(placeholders):
            esc = esc.replace(f"@@MATHTOKEN{idx}@@", val)
        return esc

    lines = (md_text or "").splitlines()
    out: list[str] = []
    list_tag: str | None = None
    para_buf: list[str] = []
    quote_buf: list[str] = []
    in_code = False
    code_buf: list[str] = []
    in_math_block = False
    math_buf: list[str] = []

    def flush_para() -> None:
        nonlocal para_buf
        if para_buf:
            out.append("<p>" + "<br>".join(inline(line) for line in para_buf) + "</p>")
            para_buf = []

    def flush_quote() -> None:
        nonlocal quote_buf
        if quote_buf:
            out.append("<blockquote><p>" + "<br>".join(inline(line) for line in quote_buf) + "</p></blockquote>")
            quote_buf = []

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    def _is_table_sep(line: str) -> bool:
        return bool(re.fullmatch(r"\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?", line.strip()))

    def _split_row(line: str) -> list[str]:
        s = line.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [c.strip() for c in s.split("|")]

    i = 0
    while i < len(lines):
        raw_line = lines[i]
        line = raw_line.strip()

        if in_code:
            if line.startswith("```"):
                out.append("<pre><code>" + html.escape("\n".join(code_buf)) + "</code></pre>")
                code_buf = []
                in_code = False
            else:
                code_buf.append(raw_line)
            i += 1
            continue

        if in_math_block:
            if line == "$$":
                out.append('<div class="math-block">$$\n' + html.escape("\n".join(math_buf)) + "\n$$</div>")
                math_buf = []
                in_math_block = False
            else:
                math_buf.append(raw_line)
            i += 1
            continue

        if line.startswith("```"):
            flush_para()
            flush_quote()
            close_list()
            in_code = True
            code_buf = []
            i += 1
            continue

        if line == "$$":
            flush_para()
            flush_quote()
            close_list()
            in_math_block = True
            math_buf = []
            i += 1
            continue

        if not line:
            flush_para()
            flush_quote()
            close_list()
            i += 1
            continue

        if re.fullmatch(r"[-*_]{3,}", line):
            flush_para()
            flush_quote()
            close_list()
            out.append("<hr>")
            i += 1
            continue

        if "|" in line and (i + 1) < len(lines) and _is_table_sep(lines[i + 1]):
            flush_para()
            flush_quote()
            close_list()
            headers = _split_row(line)
            i += 2
            body_rows: list[list[str]] = []
            while i < len(lines) and "|" in lines[i].strip() and lines[i].strip():
                body_rows.append(_split_row(lines[i]))
                i += 1
            thead = "<thead><tr>" + "".join(f"<th>{inline(h)}</th>" for h in headers) + "</tr></thead>"
            tbody = "<tbody>" + "".join(
                "<tr>" + "".join(f"<td>{inline(c)}</td>" for c in row) + "</tr>"
                for row in body_rows
            ) + "</tbody>"
            out.append(f'<div class="tablewrap"><table>{thead}{tbody}</table></div>')
            continue

        h_match = re.match(r"^(#{1,4})\s+(.+)$", line)
        if h_match:
            flush_para()
            flush_quote()
            close_list()
            lvl = min(4, len(h_match.group(1)) + 2)
            out.append(f"<h{lvl}>{inline(h_match.group(2))}</h{lvl}>")
            i += 1
            continue

        if line.startswith(">"):
            flush_para()
            close_list()
            quote_buf.append(line.lstrip(">").strip())
            i += 1
            continue

        ul_match = re.match(r"^(?:[-*•])\s+(.+)$", line)
        if ul_match:
            flush_para()
            flush_quote()
            if list_tag != "ul":
                close_list()
                out.append("<ul>")
                list_tag = "ul"
            out.append(f"<li>{inline(ul_match.group(1))}</li>")
            i += 1
            continue

        ol_match = re.match(r"^(\d+)\.\s+(.+)$", line)
        if ol_match:
            flush_para()
            flush_quote()
            if list_tag != "ol":
                close_list()
                out.append("<ol>")
                list_tag = "ol"
            out.append(f"<li>{inline(ol_match.group(2))}</li>")
            i += 1
            continue

        flush_quote()
        close_list()
        para_buf.append(line)
        i += 1

    if in_code and code_buf:
        out.append("<pre><code>" + html.escape("\n".join(code_buf)) + "</code></pre>")
    if in_math_block and math_buf:
        out.append('<div class="math-block">$$\n' + html.escape("\n".join(math_buf)) + "\n$$</div>")
    flush_para()
    flush_quote()
    close_list()
    return "\n".join(out)

def completed_deep_read(state: dict, candidate: dict) -> dict | None:
    saved = candidate.get("deep_read") or {}
    if saved.get("status") != "completed" or saved.get("run_id") != state.get("run_id") or saved.get("version") != candidate.get("version"):
        return None
    sections = saved.get("sections") or {}
    if deep_read_section_spec(sections) is None:
        return None
    if not all(isinstance(value, str) and value.strip() for value in sections.values()):
        return None
    body_path = saved.get("body_path")
    if not body_path or not Path(body_path).is_file() or not Path(body_path).stat().st_size:
        return None
    if not any(read.get("path") == body_path and read.get("version") == saved.get("version") for read in candidate.get("reads", [])):
        return None
    return saved


def _figure(candidate: dict, item: dict) -> tuple[Path | None, str]:
    figure = (item.get("card") or {}).get("key_figure")
    if not figure:
        return None, "未提供已核验原图。"
    if not _body(candidate, item) or not figure.get("verified"):
        return None, "图像尚未完成核验，未展示。"
    if not figure.get("path"):
        return None, "已记录图注，但缺少本地原图文件。"
    path = Path(figure["path"])
    supplied = {
        str(Path(image).resolve())
        for read in candidate.get("reads", [])
        if not candidate.get("version") or read.get("version") == candidate["version"]
        for image in read.get("images", [])
    }
    if str(path.resolve()) not in supplied:
        return None, "图像未在实际阅读提供的图片记录中，未展示。"
    if not path.is_file():
        return None, "本地原图文件缺失，未展示。"
    try:
        with Image.open(path) as image:
            image.verify()
    except (OSError, ValueError):
        return None, "本地图像无法解码，未展示。"
    return path, ""


def _caption(candidate: dict, item: dict) -> str:
    figure = item["card"]["key_figure"]
    location = figure.get("figure") or "图号未记录"
    if figure.get("page") is not None:
        location += f"；第 {figure['page']} 页"
        if Path(figure.get("path", "")).stem == f"page-{figure['page']}":
            location += "（原文整页，未裁剪）"
    return f"{location}；版本：{candidate.get('version') or '未核实'}。{figure.get('caption') or '中文图注未记录'}"


def _paper_visuals(state: dict, key: str, candidate: dict, item: dict) -> list[dict]:
    """Return all verified cropped visuals (method figures + experimental tables) for a paper,
    falling back cleanly to card.key_figure when no cropped visuals are stored."""
    visuals: list[dict] = []
    dr = completed_deep_read(state, candidate)
    if dr and isinstance(dr.get("visuals"), list):
        for v in dr["visuals"]:
            vpath = Path(str(v.get("path") or ""))
            if not vpath.is_file():
                continue
            try:
                with Image.open(vpath) as im:
                    im.verify()
            except (OSError, ValueError):
                continue
            placement = str(v.get("placement") or ("experiments" if v.get("kind") == "table" else "method"))
            label = str(v.get("label") or v.get("visual_id") or "图表")
            page = v.get("page")
            cap_body = str(v.get("caption_zh") or v.get("pdf_caption") or "").strip()
            loc = f"{label} · 第 {page} 页" if page is not None else label
            visuals.append({
                "visual_id": str(v.get("visual_id") or vpath.stem),
                "placement": placement,
                "kind": str(v.get("kind") or "figure"),
                "label": label,
                "page": page,
                "path": vpath,
                "source_url": _url(candidate.get("pdf_url") or candidate.get("url")),
                "caption": f"{loc}｜{cap_body}" if cap_body else loc,
                "cropped": bool(v.get("cropped", True)),
            })
    if visuals:
        return visuals
    fig_path, _ = _figure(candidate, item)
    if fig_path:
        figure = (item.get("card") or {}).get("key_figure") or {}
        visuals.append({
            "visual_id": "key_figure",
            "placement": "method",
            "kind": "figure",
            "label": str(figure.get("figure") or "原图"),
            "page": figure.get("page"),
            "path": fig_path,
            "source_url": _url(figure.get("url") or candidate.get("url")),
            "caption": _caption(candidate, item),
            "cropped": Path(figure.get("path", "")).stem != f"page-{figure.get('page')}",
        })
    return visuals


def _summary(candidate: dict, item: dict) -> str:
    """Use the saved one-line card, or quote the first legacy/abstract sentence."""
    card = item.get("card") or {}
    if card.get("tldr"):
        return card["tldr"]
    source = item.get("explanation") or candidate.get("summary") or "摘要判断尚未记录。"
    return re.split(r"(?<=[。！？])|(?<=[.!?])\s+", source, maxsplit=1)[0]


def personal_digest_sections(state: dict) -> list[tuple[str, str, list[dict]]]:
    """Shared short public-source supplement for local and native reports."""
    sections: list[tuple[str, str, list[dict]]] = []
    seen_urls = set()
    for source, digest in state.get("personal_digests", {}).items():
        label = {"wechat": "Dive into GenAI 社区线索", "aihot": "个人 AI 日报"}.get(digest.get("mode"), source)
        latest = digest.get("latest") or {}
        latest_date = latest.get("date")
        if digest.get("status") != "available":
            coverage = "本次来源不可用"
            if latest_date:
                coverage += f"，上次已采集日期 {latest_date}"
            sections.append((label, coverage, []))
            continue
        coverage = f"最新已完成日报 {latest_date or '日期未记录'}"
        if latest.get("generated_at"):
            coverage += f"（生成时间 {latest['generated_at']}）"
        if latest_date and latest_date < state.get("date", ""):
            coverage += "（早于本次研究日期）"
        if latest.get("window_start") and latest.get("window_end"):
            coverage += f"，覆盖 {latest['window_start']} 至 {latest['window_end']}（结束时刻不含）"
        reports = digest.get("reports", [])
        if not reports:
            coverage += "。当前无新增日报，已采集内容不重复推送。"
        else:
            dates = "、".join(report["date"] for report in reports)
            coverage += f"。本次新增日报 {dates}，提及公开论文线索 {digest.get('paper_count', 0)} 条。"
        if digest.get("metadata_pending"):
            coverage += f" 另有 {digest['metadata_pending']} 条论文线索待补公开元数据。"
        if digest.get("origin") == "google_drive":
            sections.append((label, coverage, []))
            continue
        news = []
        for report in reversed(reports):
            for entry in report.get("news", []):
                url = _url(entry.get("url"))
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                news.append({**entry, "url": url, "date": report["date"]})
                if len(news) == 5:
                    break
            if len(news) == 5:
                break
        if reports and not news:
            coverage += " 本次未提取到可公开核验的新增非论文资讯。"
        sections.append((label, coverage, news))
    if "community_results" in state:
        combined = []
        for entry in state["community_results"]:
            parts = [entry["summary"], "相关主题 " + "、".join(entry["topics"])]
            if entry["verified_details"]:
                parts.append("原文核查 " + entry["verified_details"])
            if entry["community_discussion"]:
                parts.append("群聊观点 " + entry["community_discussion"])
            if not entry["verified_details"] and not entry["community_discussion"]:
                parts.append("证据限于日报线索")
            parts.append("研究行动 " + entry["research_action"])
            combined.append({"title": entry["title"], "date": entry["date"],
                             "url": entry["url"], "summary": " · ".join(parts)})
        coverage = "群聊原文、AI 日报与可访问原站的联合分析。"
        if not combined:
            coverage = "本次没有值得纳入研究日报的新进展。"
        sections.append(("按研究主题综合", coverage, combined))
    return sections


def _topic_name_map(config: dict) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for topic in config.get("topics") or []:
        tid = str(topic.get("id") or "").strip()
        name = str(topic.get("name") or "").strip()
        if tid:
            mapping[tid] = name or tid
    return mapping


def _format_topic_labels(config: dict, topic_ids: list[str]) -> str:
    mapping = _topic_name_map(config)
    labels = []
    for tid in topic_ids or []:
        name = mapping.get(tid, tid)
        # Keep concise label: if name already short use it, else prefix tid
        short = name if len(name) <= 14 else (f"{tid}·{name[:12]}" if name != tid else tid)
        if short not in labels:
            labels.append(short)
    return " / ".join(labels)


def _community_item_category(entry: dict) -> str:
    cat = entry.get("category")
    if cat in {"ai_news", "group_insight"}:
        return cat
    kinds = {src.get("kind") for src in entry.get("sources") or [] if isinstance(src, dict)}
    return "ai_news" if ({"digest_lead", "fetched_page"} & kinds) else "group_insight"


def _community_source_badge(entry: dict) -> str:
    kinds = {src.get("kind") for src in entry.get("sources") or [] if isinstance(src, dict)}
    if "fetched_page" in kinds:
        return "原站核验"
    if "digest_lead" in kinds and "group_discussion" in kinds:
        return "群聊+日报线索"
    if "digest_lead" in kinds:
        return "日报线索"
    if "group_discussion" in kinds:
        return "群聊观点"
    return ""


def _community_coverage_bar(state: dict) -> str:
    parts: list[str] = []
    label_map = {"wechat": "群聊", "aihot": "AI 日报"}
    for source, digest in (state.get("personal_digests") or {}).items():
        mode = digest.get("mode", source)
        label = label_map.get(mode, source)
        latest = digest.get("latest") or {}
        if digest.get("status") != "available":
            parts.append(f"{label}：缺失")
            continue
        dt = latest.get("date") or "日期未知"
        gen = str(latest.get("generated_at") or "")
        hhmm = ""
        m = re.search(r"T(\d{2}:\d{2})", gen)
        if m:
            hhmm = f"（{m.group(1)}）"
        stale = " [非当日]" if dt < str(state.get("date") or "") else ""
        parts.append(f"{label} {dt}{hhmm}{stale}")
    return "｜".join(parts) or "来源待核查"


def _grouped_community_items(items: list[dict], day: str) -> list[tuple[str, str, list[dict]]]:
    """Group community results into AI Industry/Open-Source News vs Dive into GenAI Group Insights."""
    ai_news = []
    group_insights = []
    for idx, entry in enumerate(items):
        cat = _community_item_category(entry)
        # Preserve relative importance order within same date, while putting current-day items first
        sort_key = (0 if entry.get("date") == day else 1, -(int(entry.get("date", "0000-00-00").replace("-", "") or 0) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(entry.get("date", ""))) else 0), idx)
        if cat == "ai_news":
            ai_news.append((sort_key, entry))
        else:
            group_insights.append((sort_key, entry))
    ai_news.sort(key=lambda row: row[0])
    group_insights.sort(key=lambda row: row[0])
    groups: list[tuple[str, str, list[dict]]] = []
    if ai_news:
        groups.append(("ai_news", "一、AI 行业与开源热点", [e for _, e in ai_news]))
    if group_insights:
        groups.append(("group_insight", "二、Dive into GenAI 群聊精选" if ai_news else "一、Dive into GenAI 群聊精选", [e for _, e in group_insights]))
    return groups


def _render_community_document(config: dict, state: dict, *, markdown: bool) -> str:
    """Clean, scannable Markdown/HTML report specifically for pipeline_mode == 'community'."""
    escape = _md if markdown else lambda value: html.escape(_text(value))
    parts: list[str] = []

    def heading(level: int, text_val: str) -> None:
        if markdown:
            parts.extend(["#" * level + " " + text_val, ""])
        else:
            parts.append(f"<h{level}>{text_val}</h{level}>")

    def paragraph(text_val: str) -> None:
        parts.extend([text_val, ""] if markdown else [f"<p>{text_val}</p>"])

    def bullets(rows_list: list[str]) -> None:
        if not rows_list:
            return
        if markdown:
            parts.extend([f"- {r}" for r in rows_list] + [""])
        else:
            parts.append("<ul>" + "".join(f"<li>{r}</li>" for r in rows_list) + "</ul>")

    title = config.get("project_name") or "群聊与 AI 资讯"
    day = str(state.get("date") or "日期未记录")
    status = STATUS_LABELS.get(state.get("research_status", ""), state.get("research_status") or "待核实")
    items = state.get("community_results") or []
    heading(1, f"{escape(title)} · {escape(day)}")
    paragraph(f"状态：{escape(status)}｜来源：{escape(_community_coverage_bar(state))}｜共 {len(items)} 条精选")

    tldr = str(state.get("community_tldr") or "").strip()
    if tldr:
        heading(2, "📌 今日速览")
        paragraph(_text(tldr) if markdown else escape(tldr))

    grouped = _grouped_community_items(items, day)
    if not grouped:
        paragraph("本次暂无值得纳入的群聊与 AI 资讯更新。")
    counter = 0
    for cat_key, group_title, entries in grouped:
        heading(2, escape(group_title))
        for entry in entries:
            counter += 1
            tag = str(entry.get("tag") or ("行业动态" if cat_key == "ai_news" else "群聊观点")).strip()
            item_date = str(entry.get("date") or "")
            date_prefix = f"[{item_date[5:]}] " if (item_date and item_date != day and len(item_date) == 10) else ""
            title_label = f"{counter}. {date_prefix}【{tag}】{entry.get('title') or ''}"
            heading(3, _link(title_label, entry.get("url"), markdown=markdown))
            rows_list: list[str] = []
            badge = _community_source_badge(entry)
            lead_label = "核心进展" if cat_key == "ai_news" else "核心观点"
            summary_text = _text(entry.get("summary") or "")
            badge_suffix = f"（{badge}）" if badge and badge != "原站核验" else ""
            rows_list.append(f"**{lead_label}**：{summary_text}{badge_suffix}" if markdown else f"<strong>{lead_label}</strong>：{escape(summary_text + badge_suffix)}")
            verified = _text(entry.get("verified_details") or "").strip()
            if verified:
                rows_list.append(f"**原站核验**：{verified}" if markdown else f"<strong>原站核验</strong>：{escape(verified)}")
            discussion = _text(entry.get("community_discussion") or "").strip()
            if discussion:
                rows_list.append(f"**争议与假设**：{discussion}" if markdown else f"<strong>争议与假设</strong>：{escape(discussion)}")
            action = _text(entry.get("research_action") or "").strip()
            topics_str = _format_topic_labels(config, entry.get("topics") or [])
            action_label = f"研究启发（{topics_str}）" if topics_str else "研究启发"
            if action:
                rows_list.append(f"**{action_label}**：{action}" if markdown else f"<strong>{escape(action_label)}</strong>：{escape(action)}")
            bullets(rows_list)

    cn_nums = ["一、", "二、", "三、", "四、"]
    sec_idx = len(grouped)
    flashes = state.get("community_flashes") or []
    if flashes:
        sec_no = cn_nums[sec_idx] if sec_idx < len(cn_nums) else ""
        sec_idx += 1
        heading(2, f"{sec_no}泛 AI 大事件快讯（1 行速览）")
        bullets([
            (f"**【{f.get('tag') or '行业快讯'}】**{_text(f.get('headline') or '')}" if markdown else f"<strong>【{escape(f.get('tag') or '行业快讯')}】</strong>{escape(f.get('headline') or '')}")
            + ((" " + _link("[原文]", f.get("url"), markdown=markdown)) if _url(f.get("url")) else "")
            for f in flashes
        ])

    leads = state.get("community_paper_leads") or []
    if leads:
        sec_no = cn_nums[sec_idx] if sec_idx < len(cn_nums) else ""
        heading(2, f"{sec_no}今日资讯提及的论文线索（未自动入队深读）")
        bullets([
            _link(f"arXiv:{lead['arxiv_id']}", lead.get("url"), markdown=markdown)
            + escape(f"（{lead.get('source_label') or lead.get('source')} · {lead.get('date', '')}）")
            for lead in leads
        ])

    heading(2, "来源覆盖与运行记录")
    if not markdown:
        parts.append("<details><summary>展开来源详情与回执</summary>")
    for label, coverage, _ in personal_digest_sections(state):
        if label != "按研究主题综合":
            paragraph(f"{escape(label)}：{escape(coverage)}")
    for label, field in [("停止依据", "stop_reason"), ("故障", "errors"), ("通知状态", "notification_status")]:
        if state.get(field):
            paragraph(escape(label + "：" + json.dumps(state[field], ensure_ascii=False)))
    if not markdown:
        parts.append("</details>")
    return "\n".join(parts) + "\n"


def _split_reports_active(config: dict, state: dict) -> bool:
    return bool(config.get("split_paper_reports")) or bool(state.get("paper_reports"))


def paper_report_slug(key: str, candidate: dict) -> str:
    """Build a deterministic, filesystem-safe slug for a single-paper report."""
    ident = _text(candidate.get("arxiv_id") or candidate.get("identity") or key)
    ident = re.sub(r"^arxiv:", "", ident, flags=re.I)
    ident = re.sub(r"[^A-Za-z0-9._-]+", "-", ident).strip("-._")
    title = re.sub(r"[^A-Za-z0-9]+", "-", _text(candidate.get("title") or "")).strip("-")[:48]
    parts = [p for p in (ident[:36], title) if p]
    return "-".join(parts) or re.sub(r"[^A-Za-z0-9_-]+", "-", key)[:48] or "paper"


def _rel_markdown_target(target: Path, base_dir: Path | None) -> str:
    if base_dir is not None:
        try:
            rel = os.path.relpath(str(target), str(base_dir))
            return quote(rel.replace("\\", "/"), safe="/:-._~")
        except ValueError:
            pass
    return quote(str(target), safe="/:-._~")


def render_paper_report(
    config: dict,
    state: dict,
    key: str,
    *,
    markdown: bool = True,
    image_base_dir: Path | None = None,
    html_asset_src: str | None = None,
    html_visuals: list[dict] | None = None,
    aggregate_href: str | None = None,
    paper_dir: Path | None = None,
) -> str:
    """Render a standalone single-paper deep-read / structured-card report."""
    candidates = state.get("candidates") or {}
    candidate = candidates.get(key) or {}
    item = next(
        (entry for entry in (state.get("analysis") or {}).get("items", []) if entry.get("candidate_id") == key),
        None,
    ) or candidate.get("assessment") or {}
    title_text = _text(candidate.get("title") or key)
    version = _text(candidate.get("version") or "未核实")
    deep_read = completed_deep_read(state, candidate)
    report_kind = "deep_read" if deep_read else ("body_card" if item.get("card") else "body_assessment")
    escape = _md if markdown else lambda value: html.escape(_text(value))
    parts: list[str] = []

    def heading(level: int, text_val: str) -> None:
        if markdown:
            parts.extend(["#" * level + " " + text_val, ""])
        else:
            parts.append(f"<h{level}>{text_val}</h{level}>")

    def paragraph(text_val: str) -> None:
        parts.extend([text_val, ""] if markdown else [f"<p>{text_val}</p>"])

    def bullets(items_list: list[str]) -> None:
        if not items_list:
            return
        if markdown:
            parts.extend([f"- {entry}" for entry in items_list] + [""])
        else:
            parts.append("<ul>" + "".join(f"<li>{entry}</li>" for entry in items_list) + "</ul>")

    if markdown:
        fm_lines = [
            "---",
            f"title: {json.dumps(title_text, ensure_ascii=False)}",
            f"candidate_id: {json.dumps(key, ensure_ascii=False)}",
            f"arxiv_id: {json.dumps(_text(candidate.get('arxiv_id') or ''), ensure_ascii=False)}",
            f"doi: {json.dumps(_text(candidate.get('doi') or ''), ensure_ascii=False)}",
            f"based_on_version: {json.dumps(version, ensure_ascii=False)}",
            f"report_kind: {json.dumps(report_kind, ensure_ascii=False)}",
            *( [f"relevance_level: {json.dumps(deep_read['relevance_level'], ensure_ascii=False)}"] if (deep_read and deep_read.get("relevance_level")) else [] ),
            f"report_date: {json.dumps(_text(state.get('date') or ''), ensure_ascii=False)}",
            f"run_id: {json.dumps(_text(state.get('run_id') or ''), ensure_ascii=False)}",
            f"source_url: {json.dumps(_url(candidate.get('url')), ensure_ascii=False)}",
        ]
        if paper_dir is not None:
            fm_lines.append(f"paper_dir: {json.dumps(str(paper_dir), ensure_ascii=False)}")
        if state.get("report_path"):
            fm_lines.append(f"daily_aggregate: {json.dumps(str(state['report_path']), ensure_ascii=False)}")
        if deep_read and deep_read.get("body_path"):
            fm_lines.append(f"based_on_body_path: {json.dumps(str(deep_read['body_path']), ensure_ascii=False)}")
        fm_lines.extend(["---", ""])
        parts.extend(fm_lines)
    elif aggregate_href:
        parts.append(f'<p><a href="{html.escape(aggregate_href, quote=True)}">← 返回当日聚合日报</a></p>')

    heading(1, _link(title_text, candidate.get("url"), markdown=markdown))
    meta_bits = [
        f"基于版本：{escape(version)}",
        f"报告日期：{escape(state.get('date') or '未记录')}",
        f"来源类型：{escape(item.get('source_type') or '未记录')}",
    ]
    if item.get("read_level") in READ_LABELS:
        meta_bits.append(escape(READ_LABELS[item["read_level"]]))
    q6_mode = is_q6_deep_read(deep_read)
    q5_mode = is_q5_deep_read(deep_read)
    if deep_read:
        if deep_read.get("relevance_level"):
            meta_bits.append("相关度：" + escape(deep_read["relevance_level"]))
        meta_bits.append("Q1–Q6 深读" if q6_mode else ("Q1–Q5 精简深读" if q5_mode else "含完整 12 项深读"))
    paragraph("；".join(meta_bits))
    if markdown and aggregate_href:
        paragraph("所属每日聚合日报：" + _link(Path(aggregate_href).name, aggregate_href, markdown=True))

    card = item.get("card")
    if (q6_mode or q5_mode) and deep_read:
        # Unified papers.cool-aligned Q1-Q6 (or legacy Q1-Q5) layout without redundant card duplication
        q_spec = DEEP_READ_Q6_SECTIONS if q6_mode else DEEP_READ_Q_SECTIONS
        one_liner = deep_read.get("one_liner") or (card or {}).get("tldr") or ""
        if one_liner:
            heading(2, "📌 一句话速览" if q6_mode else "📌 一句话结论")
            paragraph(escape(one_liner) if not markdown else _text(one_liner))
        paper_vis = _paper_visuals(state, key, candidate, item)
        fig_path, fig_reason = _figure(candidate, item) if card else (None, "")
        caption = _caption(candidate, item) if (card and card.get("key_figure")) else ""
        for field, label in q_spec:
            if markdown:
                heading(2, label)
            else:
                parts.append(f'<h2 class="q-heading">{escape(label)}</h2>')
            sec_text = str(deep_read["sections"][field]).strip()
            if markdown:
                parts.extend([sec_text, ""])
            else:
                parts.append(_render_rich_html(sec_text))
            if field in ("method", "experiments"):
                placed_html = [v for v in (html_visuals or []) if v.get("placement") == field]
                placed_md = [v for v in paper_vis if v.get("placement") == field]
                if not markdown and placed_html:
                    for hv in placed_html:
                        parts.append(
                            f'<figure><img src="{html.escape(hv["src"], quote=True)}" alt="{html.escape(hv.get("label") or "图表", quote=True)}">'
                            f'<figcaption>{escape(hv.get("caption") or "")}</figcaption></figure>'
                        )
                elif markdown and placed_md:
                    for mv in placed_md:
                        img_ref = _rel_markdown_target(mv["path"], image_base_dir)
                        parts.extend([f"![{escape(mv.get('label') or '图表')}](<{img_ref}>)", ""])
                        paragraph(escape(mv.get("caption") or ""))
                elif field == "method" and card:
                    if fig_path:
                        if markdown:
                            img_ref = _rel_markdown_target(fig_path, image_base_dir)
                            parts.extend([f"![{escape(card['key_figure'].get('caption') or '原图')}](<{img_ref}>)", ""])
                            paragraph(escape(caption))
                        elif html_asset_src:
                            parts.append(
                                f'<figure><img src="{html.escape(html_asset_src, quote=True)}" alt="{html.escape(card["key_figure"].get("caption") or "原图", quote=True)}">'
                                f"<figcaption>{escape(caption)}</figcaption></figure>"
                            )
                        else:
                            paragraph("原图尚未复制到报告包。")
                    elif fig_reason:
                        paragraph(escape(fig_reason + (" " + caption if caption else "")))
                    if card.get("key_figure"):
                        paragraph("原图出处：" + _link(card["key_figure"].get("url") or "未记录", card["key_figure"].get("url"), markdown=markdown))
        receipt = (state.get("ingest") or {}).get(key) or {}
        evidence_lines = []
        if deep_read.get("body_path"):
            evidence_lines.append("依据已保存正文：" + escape(deep_read["body_path"]))
        if receipt.get("readable_path"):
            evidence_lines.append("论文库原文：" + escape(receipt["readable_path"]))
        if receipt.get("assessment_path"):
            evidence_lines.append("机器评估 JSON：" + escape(receipt["assessment_path"]))
        if evidence_lines:
            heading(2, "论文库与证据记录")
            bullets(evidence_lines)
        return "\n".join(parts) + "\n"

    if card:
        heading(2, "核心摘要与结构化卡片")
        paragraph(escape(card.get("tldr") or "一句话结论未记录。"))
        for label, field in [
            ("研究问题", "problem"),
            ("已有方法的缺口", "prior_gap"),
            ("核心思路", "intuition"),
        ]:
            heading(3, label)
            paragraph(escape(card.get(field) or "原文信息未记录。"))
        heading(3, "方法")
        bullets([escape(t) for t in card.get("method", [])] or ["方法信息未记录。"])
        fig_path, fig_reason = _figure(candidate, item)
        caption = _caption(candidate, item) if card.get("key_figure") else ""
        if fig_path:
            if markdown:
                img_ref = _rel_markdown_target(fig_path, image_base_dir)
                parts.extend([f"![{escape(card['key_figure'].get('caption') or '原图')}](<{img_ref}>)", ""])
                paragraph(escape(caption))
            elif html_asset_src:
                parts.append(
                    f'<figure><img src="{html.escape(html_asset_src, quote=True)}" alt="{html.escape(card["key_figure"].get("caption") or "原图", quote=True)}">'
                    f"<figcaption>{escape(caption)}</figcaption></figure>"
                )
            else:
                paragraph("原图尚未复制到报告包。")
        elif fig_reason:
            paragraph(escape(fig_reason + (" " + caption if caption else "")))
        if card.get("key_figure"):
            paragraph("原图出处：" + _link(card["key_figure"].get("url") or "未记录", card["key_figure"].get("url"), markdown=markdown))
        heading(3, "实验与证据")
        for exp in card.get("experiments", []):
            bullets([
                escape(label + "：" + _text(exp.get(field) or "未记录"))
                for label, field in [("检验问题", "question"), ("实验条件", "setup"), ("结果", "result")]
            ])
        if not card.get("experiments"):
            paragraph("实验信息未记录，不能补造实验结果。")
        if card.get("takeaways"):
            heading(3, "可记住的要点")
            bullets([escape(t) for t in card["takeaways"]])
        heading(3, "局限与适用条件")
        bullets([escape(t) for t in card.get("limitations", [])] or ["局限信息未记录。"])
    elif item.get("explanation"):
        heading(2, "正文说明")
        paragraph(escape(item["explanation"]))

    if deep_read:
        heading(2, "完整深读（12 项）")
        paragraph(escape("依据已保存正文：" + str(deep_read.get("body_path") or "")))
        for number, (field, label) in enumerate(DEEP_READ_SECTIONS, 1):
            heading(3, f"{number}. {label}")
            paragraph(escape(deep_read["sections"][field]))
    elif key in state.get("deep_read_selection", []):
        heading(2, "深读待完成")
        paragraph(escape((candidate.get("deep_read") or {}).get("error") or "本次未取得完整深读结果。"))

    relations = (card or {}).get("relations") or []
    if relations or item.get("relevance"):
        heading(2, "与研究主题关联")
        if relations:
            bullets([
                escape(f"{rel.get('topic', '主题未记录')}：{rel.get('reason', '')}；行动：{rel.get('action', '未记录')}")
                for rel in relations
            ])
        else:
            paragraph(escape(item.get("relevance") or ""))

    receipt = (state.get("ingest") or {}).get(key) or {}
    evidence_lines = []
    if receipt.get("readable_path"):
        evidence_lines.append("论文库原文：" + escape(receipt["readable_path"]))
    if receipt.get("assessment_path"):
        evidence_lines.append("机器评估 JSON：" + escape(receipt["assessment_path"]))
    if evidence_lines:
        heading(2, "论文库与证据记录")
        bullets(evidence_lines)

    return "\n".join(parts) + "\n"


def write_single_paper_report(
    config: dict,
    state: dict,
    key: str,
    *,
    paper_dir: Path | None = None,
    fallback_dir: Path | None = None,
    aggregate_path: Path | None = None,
) -> dict | None:
    """Persist a standalone single-paper Markdown report into the paper's ScholarAIO dir (or daily fallback)."""
    candidate = (state.get("candidates") or {}).get(key)
    if not candidate:
        return None
    item = next(
        (entry for entry in (state.get("analysis") or {}).get("items", []) if entry.get("candidate_id") == key),
        None,
    ) or candidate.get("assessment") or {}
    deep_read = completed_deep_read(state, candidate)
    if not deep_read and not item.get("card") and not item.get("explanation"):
        return None

    slug = paper_report_slug(key, candidate)
    run_id = _text(state.get("run_id") or state.get("date") or "run")
    agg_str = str(aggregate_path) if aggregate_path else state.get("report_path")

    if paper_dir is not None and paper_dir.is_dir():
        canonical = paper_dir / "deep-read.md"
        provenance_dir = paper_dir / "daily-research-digest" / run_id
        provenance_dir.mkdir(parents=True, exist_ok=True)
        archive_path = provenance_dir / "deep-read.md"
        sentinel = paper_dir / "daily-research-digest" / ".last-deep-read.md"
        content = render_paper_report(
            config, state, key, markdown=True,
            image_base_dir=paper_dir, aggregate_href=agg_str, paper_dir=paper_dir,
        )
        # Preserve manual edits to <paper_dir>/deep-read.md; always write versioned archive copy.
        archive_content = render_paper_report(
            config, state, key, markdown=True,
            image_base_dir=provenance_dir, aggregate_href=agg_str, paper_dir=paper_dir,
        )
        archive_path.write_text(archive_content, encoding="utf-8")
        if canonical.exists() and (not sentinel.exists() or canonical.read_text(encoding="utf-8") != sentinel.read_text(encoding="utf-8")):
            chosen = archive_path
            preserved_manual = True
        else:
            canonical.write_text(content, encoding="utf-8")
            sentinel.write_text(content, encoding="utf-8")
            chosen = canonical
            preserved_manual = False
        # Clean up any pre-ingest fallback draft once canonical paper_dir report is written
        prev = (state.get("paper_reports") or {}).get(key)
        if prev and prev.get("location") == "daily_papers_fallback":
            old_fb = Path(prev["path"])
            if old_fb.is_file() and old_fb != chosen:
                old_fb.unlink(missing_ok=True)
        record = {
            "path": str(chosen.resolve()),
            "archive_path": str(archive_path.resolve()),
            "paper_dir": str(paper_dir.resolve()),
            "slug": slug,
            "location": "paper_dir",
            "report_kind": "deep_read" if deep_read else "body_card",
            "based_on_version": _text(candidate.get("version") or ""),
            "manual_edit_preserved": preserved_manual,
        }
        state.setdefault("paper_reports", {})[key] = record
        return record

    if fallback_dir is None:
        return None
    fallback_dir.mkdir(parents=True, exist_ok=True)
    fb_path = fallback_dir / f"{slug}.md"
    content = render_paper_report(
        config, state, key, markdown=True,
        image_base_dir=fallback_dir, aggregate_href=agg_str, paper_dir=None,
    )
    fb_path.write_text(content, encoding="utf-8")
    record = {
        "path": str(fb_path.resolve()),
        "archive_path": str(fb_path.resolve()),
        "slug": slug,
        "location": "daily_papers_fallback",
        "report_kind": "deep_read" if deep_read else "body_card",
        "based_on_version": _text(candidate.get("version") or ""),
        "manual_edit_preserved": False,
    }
    state.setdefault("paper_reports", {})[key] = record
    return record


def write_paper_reports(config: dict, state: dict, aggregate_path: Path) -> dict[str, dict]:
    """Write standalone single-paper reports for all body-read / deep-read papers of this run."""
    aggregate_path = Path(aggregate_path)
    fallback_dir = aggregate_path.parent / "papers" / _text(state.get("date") or "undated")
    ingest = state.get("ingest") or {}
    written: dict[str, dict] = {}
    for key, candidate, item in _rows(state):
        if not _body(candidate, item) and key not in (state.get("deep_read_selection") or []):
            continue
        receipt = ingest.get(key) or {}
        readable = receipt.get("readable_path")
        pdir = Path(readable).parent if readable and Path(readable).parent.is_dir() else None
        rec = write_single_paper_report(
            config, state, key,
            paper_dir=pdir, fallback_dir=fallback_dir, aggregate_path=aggregate_path,
        )
        if rec:
            written[key] = rec
    return written


def _document(
    config: dict,
    state: dict,
    *,
    markdown: bool,
    assets: dict[str, str] | None = None,
    paper_html_links: dict[str, str] | None = None,
) -> str:
    """Use the same content order for both formats, without parsing source markup."""
    if config.get("pipeline_mode") == "community":
        return _render_community_document(config, state, markdown=markdown)
    parts: list[str] = []
    escape = _md if markdown else lambda value: html.escape(_text(value))

    def heading(level: int, text: str, anchor: str = "") -> None:
        if markdown:
            parts.extend(["#" * level + " " + text, ""])
        else:
            parts.append(
                f"<h{level}"
                + (f' id="{anchor}"' if anchor else "")
                + f">{text}</h{level}>"
            )

    def paragraph(text: str) -> None:
        parts.extend([text, ""] if markdown else [f"<p>{text}</p>"])

    def bullets(values: list[str]) -> None:
        if markdown:
            parts.extend(["- " + value for value in values] + [""])
        else:
            parts.append(
                "<ul>" + "".join(f"<li>{value}</li>" for value in values) + "</ul>"
            )

    def table(headers: list[str], rows: list[list[str]]) -> None:
        if markdown:
            parts.extend(
                [
                    "| " + " | ".join(headers) + " |",
                    "| " + " | ".join(["---"] * len(headers)) + " |",
                ]
            )
            parts.extend("| " + " | ".join(row) + " |" for row in rows)
            parts.append("")
        else:
            parts.append(
                '<div class="tablewrap"><table><thead><tr>'
                + "".join(f"<th>{text}</th>" for text in headers)
                + "</tr></thead><tbody>"
                + "".join(
                    "<tr>" + "".join(f"<td>{text}</td>" for text in row) + "</tr>"
                    for row in rows
                )
                + "</tbody></table></div>"
            )

    title = f"{config.get('project_name') or config.get('instance_id') or '每日研究'} 研究日报 · {state.get('date', '日期未记录')}"
    heading(1, escape(title))
    paragraph(
        "研究状态："
        + escape(
            STATUS_LABELS.get(
                state.get("research_status", ""),
                state.get("research_status") or "待核实",
            )
        )
        + "；运行："
        + escape(state.get("run_id", "未记录"))
    )
    if state.get("backfill"):
        paragraph(escape("检索模式：历史补读模式（已显式启用历史待办与补读数据源）。"))
    elif config.get("daily_strict_recency") or state.get("filtering_stats"):
        days = state.get("recency_days") if state.get("recency_days") is not None else config.get("daily_recency_days", 1)
        fstats = state.get("filtering_stats") or {}
        paragraph(escape(
            f"检索模式：仅过去 {days} 天新论文（历史补读未启用）；"
            f"本次已去重跳过 {fstats.get('skipped_seen', 0)} 篇历史已搜论文，"
            f"过滤 {fstats.get('skipped_stale', 0)} 篇超期论文，"
            f"新纳入 {fstats.get('admitted', 0)} 篇候选。"
        ))
    if state.get("sample_note"):
        paragraph(escape(state["sample_note"]))
    if not markdown:
        parts.append(
            '<nav aria-label="报告章节"><a href="#list">今日清单</a><a href="#articles">逐篇介绍</a>'
            '<a href="#summaries">摘要候选</a><a href="#relations">文末关联</a><a href="#evidence">证据附录</a></nav>'
        )
    all_rows = _rows(state, reader=False)
    rows = _rows(state)
    heading(2, "今日清单", "list")
    table(
        ["材料", "一句话摘要", "推荐行动", "阅读范围、主题与版本"],
        [
            [
                _link(
                    candidate.get("title", key), candidate.get("url"), markdown=markdown
                ),
                escape(_summary(candidate, item)),
                escape(
                    "；".join(
                        dict.fromkeys(
                            f"{relation.get('topic') or '主题未记录'}：{relation['action']}"
                            for relation in (item.get("card") or {}).get(
                                "relations", []
                            )
                            if relation.get("action")
                        )
                    )
                    or (
                        "行动未记录"
                        if item.get("card")
                        or item.get("read_level") == "search_summary"
                        else "行动未记录（旧版评估）"
                    )
                ),
                escape(
                    (_summary_scope(item) if item.get("scope_correction") else READ_LABELS.get(item.get("read_level", ""), "阅读范围待核实"))
                    + "；主题："
                    + "、".join(item.get("topics", []))
                    + "；版本："
                    + (candidate.get("version") or "未核实")
                    + (
                        "；反馈：已读"
                        if candidate.get("user_feedback", {}).get("read") is True
                        else ""
                    )
                ),
            ]
            for key, candidate, item in rows
        ],
    )
    if not rows:
        paragraph("尚无已保存的材料评估；不能据此判断没有新材料。")
    heading(2, "逐篇介绍", "articles")
    bodies = [
        (key, candidate, item)
        for key, candidate, item in rows
        if _body(candidate, item)
    ]
    bodies.sort(key=lambda row: bool(row[2].get("card")), reverse=True)
    if not bodies:
        paragraph("尚无实际已保存正文支持的材料卡片。")
    for key, candidate, item in bodies:
        if not markdown:
            parts.append("<article>")
        heading(
            3,
            _link(candidate.get("title", key), candidate.get("url"), markdown=markdown),
        )
        paragraph(
            "版本："
            + escape(candidate.get("version") or "未核实")
            + "；来源类型："
            + escape(item.get("source_type") or "未记录")
            + "；"
            + escape(READ_LABELS[item["read_level"]])
        )
        card = item.get("card")
        if card:
            paragraph(escape(card.get("tldr") or "一句话结论未记录。"))
            for label, field in [
                ("研究问题", "problem"),
                ("已有方法的缺口", "prior_gap"),
                ("核心思路", "intuition"),
            ]:
                heading(4, label)
                paragraph(escape(card.get(field) or "原文信息未记录。"))
            heading(4, "方法")
            bullets(
                [escape(text) for text in card.get("method", [])]
                or ["方法信息未记录。"]
            )
            path, reason = _figure(candidate, item)
            caption = _caption(candidate, item) if card.get("key_figure") else ""
            if path:
                if markdown:
                    image_path = quote(str(path), safe="/:-._~")
                    parts.extend(
                        [
                            f"![{escape(card['key_figure'].get('caption') or '原图')}](<{image_path}>)",
                            "",
                        ]
                    )
                    paragraph(escape(caption))
                else:
                    relative = (assets or {}).get(key)
                    if relative:
                        parts.append(
                            f'<figure><img src="{html.escape(relative, quote=True)}" alt="{html.escape(card["key_figure"].get("caption") or "原图", quote=True)}">'
                            f"<figcaption>{escape(caption)}</figcaption></figure>"
                        )
                    else:
                        paragraph("原图尚未复制到报告包。")
            else:
                paragraph(escape(reason + (" " + caption if caption else "")))
            if card.get("key_figure"):
                paragraph(
                    "原图出处："
                    + _link(
                        card["key_figure"].get("url") or "未记录",
                        card["key_figure"].get("url"),
                        markdown=markdown,
                    )
                )
            heading(4, "实验与证据")
            for experiment in card.get("experiments", []):
                bullets(
                    [
                        escape(label + "：" + _text(experiment.get(field) or "未记录"))
                        for label, field in [
                            ("检验问题", "question"),
                            ("实验条件", "setup"),
                            ("结果", "result"),
                        ]
                    ]
                )
            if not card.get("experiments"):
                paragraph("实验信息未记录，不能补造实验结果。")
            if card.get("takeaways"):
                heading(4, "可记住的要点")
                bullets([escape(text) for text in card["takeaways"]])
            heading(4, "局限与适用条件")
            bullets(
                [escape(text) for text in card.get("limitations", [])]
                or ["局限信息未记录。"]
            )
        else:
            paragraph(
                "旧版评估（legacy）：保留已保存的正文说明；未生成 v2 结构化卡片，不能据此声称已核验原图。"
            )
            paragraph(escape(item.get("explanation") or "旧版正文说明未记录。"))
            heading(4, "借鉴条件与反例（旧版记录）")
            paragraph(escape(item.get("conditions") or "未记录"))
        paper_rec = (state.get("paper_reports") or {}).get(key)
        split_active = _split_reports_active(config, state)
        if split_active and (paper_rec or (paper_html_links and key in paper_html_links)):
            deep_read = completed_deep_read(state, candidate)
            if not markdown and paper_html_links and key in paper_html_links:
                paragraph("单篇完整深读报告：" + _link("打开单篇页面（" + paper_html_links[key] + "）", paper_html_links[key], markdown=False))
            if paper_rec:
                loc_label = "论文库目录" if paper_rec.get("location") == "paper_dir" else "日报单篇归档"
                target_href = _rel_markdown_target(Path(paper_rec["path"]), Path(state["report_path"]).parent if state.get("report_path") else None) if markdown else paper_rec["path"]
                if markdown:
                    paragraph(f"单篇完整深读报告（{loc_label}）：" + _link(Path(paper_rec["path"]).name, target_href, markdown=True) + f"（`{paper_rec['path']}`）")
                else:
                    paragraph(f"单篇 Markdown 路径（{loc_label}）：" + escape(paper_rec["path"]))
            if key in state.get("deep_read_selection", []) and not deep_read:
                heading(4, "深读待完成")
                paragraph(escape((candidate.get("deep_read") or {}).get("error") or "本次未取得完整深读结果。"))
        elif key in state.get("deep_read_selection", []):
            deep_read = completed_deep_read(state, candidate)
            heading(4, "完整深读" if deep_read else "深读待完成")
            if deep_read:
                paragraph(escape("依据已保存正文：" + deep_read["body_path"]))
                spec = deep_read_section_spec(deep_read["sections"]) or DEEP_READ_SECTIONS
                q_structured = is_q6_deep_read(deep_read) or is_q5_deep_read(deep_read)
                if q_structured and deep_read.get("one_liner"):
                    heading(4, "📌 一句话速览" if is_q6_deep_read(deep_read) else "📌 一句话结论")
                    paragraph(_text(deep_read["one_liner"]) if markdown else escape(deep_read["one_liner"]))
                for number, (field, label) in enumerate(spec, 1):
                    heading(4, label if q_structured else f"{number}. {label}")
                    if q_structured:
                        if markdown:
                            parts.extend([str(deep_read["sections"][field]).strip(), ""])
                        else:
                            parts.append(_render_rich_html(str(deep_read["sections"][field])))
                    else:
                        paragraph(escape(deep_read["sections"][field]))
            else:
                paragraph(escape((candidate.get("deep_read") or {}).get("error") or "本次未取得完整深读结果。"))
        if not markdown:
            parts.append("</article>")
    heading(2, "仅摘要候选与待核验材料", "summaries")
    summaries = [
        (key, candidate, item)
        for key, candidate, item in rows
        if not _body(candidate, item)
    ]
    table(
        ["材料", "已保存摘要判断", "状态"],
        [
            [
                _link(
                    candidate.get("title", key), candidate.get("url"), markdown=markdown
                ),
                escape(
                    (item.get("card") or {}).get("tldr")
                    or item.get("explanation")
                    or candidate.get("summary")
                    or "未记录"
                ),
                _summary_scope(item),
            ]
            for key, candidate, item in summaries
        ],
    )
    pending = [
        (key, candidate)
        for key, candidate in state.get("candidates", {}).items()
        if key not in {row[0] for row in all_rows}
        and candidate.get("history_status") != "already_reported"
        and candidate.get("abstract_judgment", {}).get("decision") not in {"skip", "discard"}
    ]
    if pending:
        paragraph("尚未完成评估：")
        bullets(
            [
                _link(
                    candidate.get("title", key), candidate.get("url"), markdown=markdown
                )
                for key, candidate in pending
            ]
        )
    supplements = personal_digest_sections(state)
    if supplements:
        heading(2, "社区与 AI 资讯补充", "community")
        for label, coverage, news in supplements:
            heading(3, escape(label))
            paragraph(escape(coverage))
            if news:
                bullets([
                    escape(entry["date"] + " · " + entry["summary"]) + " " + _link(entry["title"], entry["url"], markdown=markdown)
                    for entry in news
                ])
    updates = state.get("deep_read_updates") or []
    if updates:
        heading(2, "已深读论文版本更新提醒（不占当日深读名额）", "deep-read-updates")
        bullets([
            _link(u.get("title", u.get("arxiv_id", "")), u.get("url"), markdown=markdown)
            + escape(
                f" — 原深读基于 {u.get('deep_read_version') or 'v1'}"
                + (f"（{u['deep_read_date']}）" if u.get("deep_read_date") else "")
                + f"，{u.get('update_date') or state.get('date', '')} 检测到 arXiv 新修订"
                + (f"（备注：{u['comment']}）" if u.get("comment") else "")
                + "；如需刷新论文库原文或重读请显式触发。"
            )
            for u in updates
        ])
    leads = state.get("community_paper_leads") or []
    if config.get("pipeline_mode") == "community" and leads:
        heading(2, "今日资讯提及的论文线索（未自动入队深读）", "community-paper-leads")
        bullets([
            _link(f"arXiv:{lead['arxiv_id']}", lead.get("url"), markdown=markdown)
            + escape(f"（来源：{lead.get('source_label') or lead.get('source')} · {lead.get('date', '')}）")
            for lead in leads
        ])
    heading(2, "文末跨篇与主题关联", "relations")
    relations_found = False
    for key, candidate, item in rows:
        relations = (item.get("card") or {}).get("relations", [])
        if relations:
            relations_found = True
            heading(3, escape(candidate.get("title", key)))
            bullets(
                [
                    escape(
                        f"{relation.get('topic', '主题未记录')}：{relation.get('reason', '')}；行动：{relation.get('action', '未记录')}"
                    )
                    for relation in relations
                ]
            )
        elif item.get("relevance"):
            relations_found = True
            heading(3, escape(candidate.get("title", key)))
            paragraph(escape(("摘要关联判断：" if item.get("read_level") == "search_summary" else "旧版关联记录：") + item["relevance"]))
    if not relations_found:
        paragraph("尚无已保存的关联判断。")
    heading(2, "证据、回执与待补范围", "evidence")
    if not markdown:
        parts.append("<details><summary>展开实际证据与运行回执</summary>")
    overview = (state.get("analysis") or {}).get("overview")
    if overview:
        paragraph("已保存运行概述：" + escape(overview))
    for key, candidate, item in all_rows:
        heading(3, escape(candidate.get("title", key)))
        judgment = candidate.get("abstract_judgment")
        if judgment:
            paragraph("摘要初筛：" + escape(json.dumps(judgment, ensure_ascii=False)))
        if item.get("scope_correction"):
            paragraph("证据范围更正：" + escape(json.dumps(item["scope_correction"], ensure_ascii=False)))
        if candidate.get("updated_at") and any(source.get("kind") == "crossref" and source.get("id") in candidate.get("channels", []) for source in config.get("source_adapters", [])):
            paragraph("Crossref 索引更新时间：" + escape(candidate["updated_at"]) + "；论文发表日期：" + escape(candidate.get("published_at") or "未记录"))
        for entry in item.get("evidence", []):
            paragraph(
                escape(
                    f"{entry.get('location', '位置未记录')}；本地证据：{entry.get('path', '未记录')}"
                )
                + "；"
                + _link(
                    entry.get("url") or "来源未记录",
                    entry.get("url"),
                    markdown=markdown,
                )
            )
        if item.get("quality_reason"):
            paragraph("判断依据：" + escape(item["quality_reason"]))
        if item.get("change_summary"):
            paragraph("版本差异：" + escape(item["change_summary"]))
        if candidate.get("user_feedback") is not None:
            paragraph(
                "用户反馈："
                + escape(json.dumps(candidate["user_feedback"], ensure_ascii=False))
            )
        receipt = state.get("ingest", {}).get(key)
        if receipt:
            paragraph("收录回执：" + escape(json.dumps(receipt, ensure_ascii=False)))
    if state.get("paper_reports"):
        paragraph(escape("单篇深读报告清单：" + json.dumps(state["paper_reports"], ensure_ascii=False)))
    for label, field in [
        ("来源窗口", "windows"),
        ("采集进度", "collection"),
        ("周探索", "weekly_exploration"),
        ("阅读待办", "reading_queue"),
        ("停止依据", "stop_reason"),
        ("故障", "errors"),
        ("通知状态", "notification_status"),
        ("通知回执", "notification"),
        ("调用统计", "metrics"),
    ]:
        if state.get(field):
            paragraph(
                escape(label + "：" + json.dumps(state[field], ensure_ascii=False))
            )
    progress = state.get("v2_progress") or {}
    for label, field in [
        ("采集来源与覆盖缺口", "sources"),
        ("周探索进度", "weeks"),
        ("阅读待办进度", "backlog"),
        ("增量账本", "ledger_path"),
    ]:
        if field in progress:
            paragraph(
                escape(label + "：" + json.dumps(progress[field], ensure_ascii=False))
            )
    if not markdown:
        parts.append("</details>")
    return "\n".join(parts) + "\n"


def render_markdown(config: dict, state: dict) -> str:
    """Render saved research in article-first order; never enrich missing facts."""
    return _document(config, state, markdown=True)


def _files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def write_bundle(config: dict, state: dict, report_path: Path) -> dict:
    """Save portable HTML/assets/ZIP, preserving human edits as independent revisions.

    A sibling machine snapshot records actual bytes rather than inference from
    timestamps. An edited file, additional file or edited ZIP preserves the whole
    existing bundle and causes an independent bundle revision.
    """
    report_path = Path(report_path)
    root = report_path.with_suffix(".bundle")
    revision = 0
    while root.exists() or root.with_suffix(root.suffix + ".zip").exists():
        snapshot = root.with_name("." + root.name + ".machine")
        archive = root.with_suffix(root.suffix + ".zip")
        if (
            snapshot.is_dir()
            and root.is_dir()
            and _files(root) == _files(snapshot / "content")
            and archive.is_file()
            and (snapshot / "archive.zip").is_file()
            and archive.read_bytes() == (snapshot / "archive.zip").read_bytes()
        ):
            break
        revision += 1
        root = report_path.with_suffix(f".bundle-revision-{revision}")
    root.mkdir(parents=True, exist_ok=True)
    assets: list[dict] = []
    relative_assets: dict[str, str] = {}
    relative_visuals_by_key: dict[str, list[dict]] = {}
    all_asset_rel_paths: list[str] = []
    for index, (key, candidate, item) in enumerate(_rows(state), 1):
        paper_vis = _paper_visuals(state, key, candidate, item)
        for v_idx, vis in enumerate(paper_vis):
            source = Path(vis["path"])
            with Image.open(source) as image:
                suffix = {
                    "JPEG": ".jpg",
                    "PNG": ".png",
                    "GIF": ".gif",
                    "WEBP": ".webp",
                    "BMP": ".bmp",
                }.get(image.format or "")
            if suffix is None:
                continue
            if v_idx == 0:
                fname = f"figure-{index}{suffix}"
            else:
                vslug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(vis.get("visual_id") or f"v{v_idx}")).strip("-")
                fname = f"figure-{index}-{vslug}{suffix}"
            destination = root / "assets" / fname
            destination.parent.mkdir(exist_ok=True)
            shutil.copy2(source, destination)
            rel_posix = destination.relative_to(root).as_posix()
            all_asset_rel_paths.append(rel_posix)
            if key not in relative_assets:
                relative_assets[key] = rel_posix
            vis_entry = {
                "path": str(destination.resolve()),
                "rel_path": rel_posix,
                "source_url": _url(vis.get("source_url")),
                "caption": str(vis.get("caption") or ""),
                "candidate_id": key,
                "visual_id": str(vis.get("visual_id") or "key_figure"),
                "placement": str(vis.get("placement") or "method"),
                "kind": str(vis.get("kind") or "figure"),
                "label": str(vis.get("label") or "图表"),
            }
            assets.append(vis_entry)
            relative_visuals_by_key.setdefault(key, []).append(vis_entry)
    paper_html_links: dict[str, str] = {}
    paper_pages: list[str] = []
    if _split_reports_active(config, state) and config.get("pipeline_mode") != "community":
        pages_dir = root / "papers"
        used_slugs: set[str] = set()
        for key, candidate, item in _rows(state):
            if not _body(candidate, item) and key not in (state.get("deep_read_selection") or []):
                continue
            slug = (state.get("paper_reports") or {}).get(key, {}).get("slug") or paper_report_slug(key, candidate)
            unique_slug = slug
            suffix_idx = 2
            while unique_slug in used_slugs:
                unique_slug = f"{slug}-{suffix_idx}"
                suffix_idx += 1
            used_slugs.add(unique_slug)
            rel_page = f"papers/{unique_slug}.html"
            paper_html_links[key] = rel_page
            asset_rel = ("../" + relative_assets[key]) if key in relative_assets else None
            page_vis_list = [
                {**v, "src": "../" + v["rel_path"]}
                for v in relative_visuals_by_key.get(key, [])
            ]
            page_body = render_paper_report(
                config, state, key, markdown=False,
                html_asset_src=asset_rel, html_visuals=page_vis_list or None,
                aggregate_href="../index.html",
            )
            pages_dir.mkdir(exist_ok=True)
            page_path = root / rel_page
            page_path.write_text(
                '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, initial-scale=1">'
                "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; img-src 'self'; style-src 'unsafe-inline'\">"
                f"<title>{html.escape(_text(candidate.get('title') or key))}</title>"
                f"<style>{CSS}</style></head><body><main>{page_body}</main></body></html>\n",
                encoding="utf-8",
            )
            paper_pages.append(rel_page)
    content = _document(config, state, markdown=False, assets=relative_assets, paper_html_links=paper_html_links or None)
    html_path = root / "index.html"
    html_path.write_text(
        '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; img-src 'self'; style-src 'unsafe-inline'\">"
        f"<title>{html.escape(_text(config.get('project_name') or '每日研究'))} 研究日报</title>"
        f"<style>{CSS}</style></head><body><main>{content}</main></body></html>\n",
        encoding="utf-8",
    )
    (root / "assets.json").write_text(
        json.dumps(
            [
                {k: v for k, v in {**entry, "path": entry.get("rel_path") or relative_assets[entry["candidate_id"]]}.items() if k != "rel_path"}
                for entry in assets
            ],
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    generated = {"index.html", "assets.json", *all_asset_rel_paths, *paper_pages}
    for previous_file in root.rglob("*"):
        if (
            previous_file.is_file()
            and previous_file.relative_to(root).as_posix() not in generated
        ):
            previous_file.unlink()
    archive = root.with_suffix(root.suffix + ".zip")
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(root).as_posix())
    snapshot = root.with_name("." + root.name + ".machine")
    for previous_file in (snapshot / "content").rglob("*"):
        if (
            previous_file.is_file()
            and previous_file.relative_to(snapshot / "content").as_posix()
            not in generated
        ):
            previous_file.unlink()
    shutil.copytree(root, snapshot / "content", dirs_exist_ok=True)
    shutil.copy2(archive, snapshot / "archive.zip")
    result = {
        "html_path": str(html_path.resolve()),
        "bundle_path": str(archive.resolve()),
        "assets": assets,
    }
    if paper_pages:
        result["paper_pages"] = paper_pages
    return result


def delivery_sections(config: dict, state: dict, image_keys: dict | None = None, *, supplement_only: bool = False) -> list[dict]:
    """Native post sections from saved cards; each paper keeps its method/figure together.

    Groups are semantic continuation boundaries used only when a whole paper
    exceeds the provider payload limit. No model, download or upload occurs here.
    """
    def text(value: Any, *, bold: bool = False) -> list[dict]:
        tag: dict = {"tag": "text", "text": _text(value)}
        if bold:
            tag["style"] = ["bold"]
        return [tag]

    def link(label: str, url: Any) -> list[dict]:
        safe = _url(url)
        return [{"tag": "a", "text": label, "href": safe}] if safe else text(label)

    sections: list[dict] = []

    def section(
        groups: list[list[list[dict]]],
        title_row: list[dict] | None = None,
        candidate_id: str | None = None,
        *,
        standalone: bool = False,
        message_suffix: str | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "rows": [row for group in groups for row in group],
            "groups": groups,
            "title_row": title_row,
            "candidate_id": candidate_id,
        }
        if standalone:
            entry["standalone"] = True
        if message_suffix:
            entry["message_suffix"] = message_suffix
        sections.append(entry)

    title = config.get("project_name") or config.get("instance_id") or "每日研究"
    status = STATUS_LABELS.get(
        state.get("research_status", ""), state.get("research_status") or "待核实"
    )
    if config.get("pipeline_mode") == "community":
        day = str(state.get("date") or "日期未记录")
        sup = state.get("pending_supplement") or {}
        items = list(sup.get("items", [])) if (supplement_only and sup) else list(state.get("community_results") or [])
        leads = list(sup.get("paper_leads", [])) if (supplement_only and sup) else list(state.get("community_paper_leads") or [])
        sub_tag = "（迟到来源补充）" if supplement_only else ""
        header_rows = [
            text(f"{title} · {day}{sub_tag}", bold=True),
            text(f"来源：{_community_coverage_bar(state)}｜共 {len(items)} 条精选"),
        ]
        tldr = str(state.get("community_tldr") or "").strip()
        if tldr and not supplement_only:
            header_rows.append(text("📌 今日速览：" + _feishu_clean(tldr)))
        section([header_rows])

        grouped = _grouped_community_items(items, day)
        if not grouped:
            section([[text("本次暂无值得纳入的群聊与 AI 资讯更新。")]])
        counter = 0
        for cat_key, group_title, entries in grouped:
            section([[text("━━ " + group_title + " ━━", bold=True)]])
            for entry in entries:
                counter += 1
                tag = str(entry.get("tag") or ("行业动态" if cat_key == "ai_news" else "群聊观点")).strip()
                item_date = str(entry.get("date") or "")
                date_prefix = f"[{item_date[5:]}] " if (item_date and item_date != day and len(item_date) == 10) else ""
                heading_str = f"{counter}. {date_prefix}【{tag}】{_feishu_clean(entry.get('title') or '')}"
                safe_url = _url(entry.get("url"))
                if safe_url:
                    title_row = [{"tag": "text", "text": heading_str + " ", "style": ["bold"]}, {"tag": "a", "text": "[原文]", "href": safe_url}]
                else:
                    title_row = text(heading_str, bold=True)
                card_rows: list[list[dict]] = [title_row]
                badge = _community_source_badge(entry)
                lead_label = "核心进展" if cat_key == "ai_news" else "核心观点"
                badge_suffix = f"（{badge}）" if badge and badge != "原站核验" else ""
                card_rows.append(text(f"• {lead_label}：{_feishu_clean(entry.get('summary') or '')}{badge_suffix}"))
                verified = _feishu_clean(entry.get("verified_details") or "")
                if verified:
                    card_rows.append(text(f"• 原站核验：{verified}"))
                discussion = _feishu_clean(entry.get("community_discussion") or "")
                if discussion:
                    card_rows.append(text(f"• 争议与假设：{discussion}"))
                action = _feishu_clean(entry.get("research_action") or "")
                topics_str = _format_topic_labels(config, entry.get("topics") or [])
                if action:
                    act_prefix = f"研究启发（{topics_str}）" if topics_str else "研究启发"
                    card_rows.append(text(f"• {act_prefix}：{action}"))
                section([card_rows], title_row)

        cn_nums = ["一、", "二、", "三、", "四、"]
        sec_idx = len(grouped)
        flashes = [] if supplement_only else list(state.get("community_flashes") or [])
        if flashes:
            sec_no = cn_nums[sec_idx] if sec_idx < len(cn_nums) else ""
            sec_idx += 1
            flash_rows: list[list[dict]] = [text(f"━━ {sec_no}泛 AI 大事件快讯 ━━", bold=True)]
            for f in flashes[:3]:
                line_text = f"• 【{_feishu_clean(f.get('tag') or '行业快讯')}】{_feishu_clean(f.get('headline') or '')}"
                f_url = _url(f.get("url"))
                if f_url:
                    flash_rows.append([{"tag": "text", "text": line_text + " "}, {"tag": "a", "text": "[原文]", "href": f_url}])
                else:
                    flash_rows.append(text(line_text))
            section([flash_rows], flash_rows[0])
        if leads:
            sec_no = cn_nums[sec_idx] if sec_idx < len(cn_nums) else ""
            lead_rows = [text(f"━━ {sec_no}今日资讯提及的论文线索（未自动入队深读） ━━", bold=True)]
            for lead in leads[:20]:
                lead_rows.append(link(f"• arXiv:{lead['arxiv_id']}（{lead.get('source_label') or lead.get('source')} · {lead.get('date', '')}）", lead.get("url")))
            section([lead_rows], lead_rows[0])
        if state.get("errors"):
            section([[text("待补范围：运行故障和缺失来源见报告附录。")]])
        return sections
    keys = image_keys or {}
    assets = {asset["candidate_id"]: asset for asset in state.get("report_bundle", {}).get("assets", [])}
    rows = _rows(state)
    max_cards = (config.get("notification") or {}).get("max_cards")
    deep_mode = isinstance(max_cards, int) and max_cards > 0
    if deep_mode:
        structured = [
            row for row in featured_rows(config, state)
            if row[0] in state.get("deep_read_selection", [])
            and completed_deep_read(state, row[1])
        ]
        legacy, summaries = [], []
    else:
        structured = [row for row in rows if _body(row[1], row[2]) and row[2].get("card")]
        legacy = [row for row in rows if _body(row[1], row[2]) and not row[2].get("card")]
        summaries = [row for row in rows if not _body(row[1], row[2])]
    ordered = structured + legacy + summaries
    titles = {key: link(f"{index}. {candidate.get('title', key)}", candidate.get("url")) for index, (key, candidate, _) in enumerate(ordered, 1)}
    def add_figure(method: list[list[dict]], key: str, candidate: dict, item: dict) -> None:
        card = item["card"]
        path, reason = _figure(candidate, item)
        caption = _caption(candidate, item) if card.get("key_figure") else ""
        asset = assets.get(key)
        if asset:
            caption = asset["caption"]
        image_key = _text(keys.get(key, ""))
        if (path or asset) and re.fullmatch(r"[A-Za-z0-9_-]+", image_key):
            method.extend([[{"tag": "img", "image_key": image_key}], text(caption)])
        elif path:
            method.append(text("已核验原图见报告包。" + caption))
        else:
            method.append(text(reason + (" " + caption if caption else "")))
        if card.get("key_figure"):
            method.append(link("原图出处", asset["source_url"] if asset else card["key_figure"].get("url")))

    q6_delivery = deep_mode and bool(structured) and all(is_q6_deep_read(completed_deep_read(state, r[1])) for r in structured)
    if q6_delivery:
        day = str(state.get("date") or "日期未记录")
        total = len(structured)
        sel_total = len(state.get("deep_read_selection") or structured)
        friendly_st = _friendly_status(state, deep_done=total, deep_total=sel_total)
        brief_list = brief_rows(config, state)
        deep_key_set = {row[0] for row in structured}
        web_url = _web_digest_url(config, state)

        bundle_assets_by_key: dict[str, list[dict]] = {}
        for a in state.get("report_bundle", {}).get("assets", []):
            bundle_assets_by_key.setdefault(a["candidate_id"], []).append(a)

        def add_section_visuals(q_group: list[list[dict]], key: str, candidate: dict, item: dict, placement: str) -> None:
            paper_vis = _paper_visuals(state, key, candidate, item)
            matched = [v for v in paper_vis if v.get("placement") == placement]
            bundle_list = [a for a in bundle_assets_by_key.get(key, []) if (a.get("placement") or "method") == placement]
            if matched:
                for vi, vis in enumerate(matched):
                    vid = vis.get("visual_id") or ""
                    img_key = _text(keys.get(f"{key}::{vid}") or (keys.get(key) if placement == "method" and vi == 0 else ""))
                    cap = vis.get("caption") or ""
                    if re.fullmatch(r"[A-Za-z0-9_-]+", img_key):
                        q_group.extend([[{"tag": "img", "image_key": img_key}], text(cap)])
                    elif bundle_list and vi < len(bundle_list):
                        q_group.append(text("已裁剪图表见网页精读版。" + cap))
                    else:
                        q_group.append(text("已裁剪图表见报告包。" + cap))
                return
            if placement == "method":
                add_figure(q_group, key, candidate, item)

        overview_groups: list[list[list[dict]]] = []
        intro_rows: list[list[dict]] = [
            text(f"{title} · {day} 论文深读日报", bold=True),
            text(
                f"精简速览 {len(brief_list)} 篇（按相关性降序）｜长版精选深读 {total} 篇｜状态：{friendly_st}"
            ),
        ]
        if web_url:
            intro_rows.append([
                {"tag": "text", "text": "🌐 网页精读版（真公式 · 斑马纹表格 · 精确裁剪图表）：", "style": ["bold"]},
                {"tag": "a", "text": "[点击打开]", "href": web_url},
            ])
        intro_rows.append(
            text(f"📌 今日精选一览（Top {len(brief_list)} 相关论文 · 按相关性从高到低，前 {total} 篇附完整深读）", bold=True)
        )
        for idx, (key, candidate, item) in enumerate(brief_list, 1):
            dr = completed_deep_read(state, candidate)
            is_deep = key in deep_key_set
            if dr and dr.get("relevance_level"):
                rel_badge = f"★【长版深读 · {dr['relevance_level']}】" if is_deep else f"【{dr['relevance_level']}】"
            elif is_deep:
                rel_badge = "★【长版深读】"
            else:
                t_labels = "/".join(item.get("topics") or [])
                rk = _max_rerank(candidate)
                score_bit = f" · {rk:.2f}" if rk > 0 else ""
                rel_badge = f"【{t_labels}{score_bit}】" if t_labels else ""
            title_label = f"{idx}. {rel_badge}{_feishu_clean(candidate.get('title') or key)}"
            safe_url = _url(candidate.get("url"))
            row_tags: list[dict] = [{"tag": "text", "text": title_label + " ", "style": ["bold"]}]
            if safe_url:
                row_tags.append({"tag": "a", "text": "[原文]", "href": safe_url})
            if web_url and is_deep:
                deep_idx = next((i for i, (dk, _, _) in enumerate(structured, 1) if dk == key), None)
                if deep_idx:
                    row_tags.append({"tag": "text", "text": " "})
                    row_tags.append({"tag": "a", "text": "[网页深读]", "href": _web_digest_url(config, state, f"paper-{deep_idx}")})
            intro_rows.append(row_tags)
            one_liner = _ultra_brief_summary(candidate, item, dr)
            if one_liner:
                intro_rows.append(text("   " + one_liner))
        overview_groups.append(intro_rows)

        updates = state.get("deep_read_updates") or []
        if updates:
            upd_rows: list[list[dict]] = [text("━━ 已深读论文版本更新提醒（不占当日深读名额） ━━", bold=True)]
            for u in updates:
                detail = (
                    f"• 原深读基于 {u.get('deep_read_version') or 'v1'}"
                    + (f"（{u['deep_read_date']}）" if u.get("deep_read_date") else "")
                    + f"，{u.get('update_date') or day} 检测到 arXiv 新修订"
                    + (f"（{u['comment']}）" if u.get("comment") else "")
                )
                u_url = _url(u.get("url"))
                u_title = _feishu_clean(u.get("title") or u.get("arxiv_id") or "")
                if u_url:
                    upd_rows.append([{"tag": "text", "text": u_title + " ", "style": ["bold"]}, {"tag": "a", "text": "[原文]", "href": u_url}])
                else:
                    upd_rows.append(text(u_title, bold=True))
                upd_rows.append(text(detail))
            overview_groups.append(upd_rows)

        footer_rows: list[list[dict]] = [
            text(f"以下按「1 篇 1 条」逐篇推送最相关的 {total} 篇精选论文完整 Q1–Q6 图文深读 ↓"),
        ]
        report_url = _url(state.get("report_url"))
        if report_url and report_url != web_url:
            footer_rows.append([{"tag": "text", "text": "完整汇总报告："}, {"tag": "a", "text": "点击查看", "href": report_url}])
        elif not web_url:
            bundle_name = Path(
                state.get("bundle_path")
                or state.get("report_bundle", {}).get("bundle_path")
                or (day + ".bundle.zip")
            ).name
            footer_rows.append(text("完整报告包：" + bundle_name))
        if state.get("errors"):
            footer_rows.append(text("待补范围：运行故障和未完成证据见报告附录。"))
        if footer_rows:
            overview_groups.append(footer_rows)
        section(overview_groups, intro_rows[0], standalone=True, message_suffix=" · 总览")

        for idx, (key, candidate, item) in enumerate(structured, 1):
            deep_read = completed_deep_read(state, candidate)
            assert deep_read is not None
            rel = str(deep_read.get("relevance_level") or "").strip()
            rel_badge = f"【{rel}】" if rel else ""
            heading_str = f"━━ {idx}/{total} · {rel_badge}{_feishu_clean(candidate.get('title') or key)}"
            safe_url = _url(candidate.get("url"))
            paper_web = _web_digest_url(config, state, f"paper-{idx}")
            paper_title_row: list[dict] = [{"tag": "text", "text": heading_str + " ", "style": ["bold"]}]
            if safe_url:
                paper_title_row.append({"tag": "a", "text": "[原文]", "href": safe_url})
            if paper_web:
                paper_title_row.append({"tag": "text", "text": " "})
                paper_title_row.append({"tag": "a", "text": "[网页精读]", "href": paper_web})
            paper_title_row.append({"tag": "text", "text": " ━━", "style": ["bold"]})
            header_group: list[list[dict]] = [
                paper_title_row,
                text(f"版本：{candidate.get('version') or '未核实'}"),
            ]
            one_liner = _feishu_clean(deep_read.get("one_liner") or (item.get("card") or {}).get("tldr") or "")
            if one_liner:
                header_group.append([
                    {"tag": "text", "text": "📌 一句话速览：", "style": ["bold"]},
                    {"tag": "text", "text": one_liner},
                ])
            groups: list[list[list[dict]]] = [header_group]
            for field, label in DEEP_READ_Q6_SECTIONS:
                q_group: list[list[dict]] = [text(f"▌{label}", bold=True)]
                q_group.extend(_markdown_to_feishu_rows(deep_read["sections"][field]))
                if field in ("method", "experiments"):
                    add_section_visuals(q_group, key, candidate, item, field)
                groups.append(q_group)
            paper_rec = (state.get("paper_reports") or {}).get(key)
            if paper_rec and paper_rec.get("path"):
                groups.append([text("📄 本地完整深读：" + paper_rec["path"])])
            section(groups, paper_title_row, key, standalone=True, message_suffix=f" ({idx}/{total})")

        supplements = personal_digest_sections(state)
        if supplements:
            supp_groups: list[list[list[dict]]] = [[text("━━ 社区与 AI 资讯补充 ━━", bold=True)]]
            for label, coverage, news in supplements:
                g = [text(label, bold=True), text(coverage)]
                for entry in news:
                    g.append(text(entry["date"] + " · " + entry["summary"]))
                    g.append(link(entry["title"], entry["url"]))
                supp_groups.append(g)
            section(supp_groups, supp_groups[0][0], standalone=True, message_suffix=" · 社区补充")
        return sections

    section([[text(f"{title} · {state.get('date', '日期未记录')}", bold=True), text("研究：" + status), text("逐篇介绍依据已保存正文；主题关联放在文末。")]])
    if structured:
        section([[text("今日精选论文推荐" if (deep_mode and any(is_q5_deep_read(completed_deep_read(state, r[1])) for r in structured)) else ("逐篇完整深读" if deep_mode else "逐篇结构化介绍"), bold=True)]])
    for key, candidate, item in structured:
        card = item["card"]
        if deep_mode:
            deep_read = completed_deep_read(state, candidate)
            assert deep_read is not None
            if is_q5_deep_read(deep_read):
                rel_tag = f"｜{deep_read['relevance_level']}" if deep_read.get("relevance_level") else ""
                header_group = [titles[key], text(f"版本：{candidate.get('version') or '未核实'}{rel_tag}")]
                one_liner = deep_read.get("one_liner") or card.get("tldr") or ""
                if one_liner:
                    header_group.append(text("📌 一句话：" + _feishu_clean(one_liner), bold=True))
                groups = [header_group]
                brief = deep_read.get("feishu_brief") or {}
                if brief.get("problem_solution"):
                    groups.append([text("痛点与解法", bold=True), text(_feishu_clean(brief["problem_solution"]))])
                method_group = [text("方法要点", bold=True)]
                m_bullets = brief.get("method_bullets") or card.get("method") or []
                for idx_m, mb in enumerate(m_bullets, 1):
                    method_group.append(text(f"{idx_m}. {_feishu_clean(mb)}"))
                add_figure(method_group, key, candidate, item)
                groups.append(method_group)
                exp_bullets = brief.get("experiment_bullets") or []
                if exp_bullets:
                    exp_group = [text("硬核实验与消融", bold=True)]
                    for eb in exp_bullets:
                        exp_group.append(text("• " + _feishu_clean(eb)))
                    groups.append(exp_group)
                if brief.get("assumption_and_fit"):
                    groups.append([text("脆弱假设与研究关联", bold=True), text(_feishu_clean(brief["assumption_and_fit"]))])
                paper_rec = (state.get("paper_reports") or {}).get(key)
                if paper_rec and paper_rec.get("path"):
                    groups.append([text("完整 Q1–Q5 深读：" + paper_rec["path"])])
                section(groups, titles[key], key)
                continue
            groups = [[titles[key], text(f"版本：{candidate.get('version') or '未核实'}；完整 12 项深读")]]
            for number, (field, label) in enumerate(DEEP_READ_SECTIONS, 1):
                group = [text(f"{number}. {label}", bold=True), text(deep_read["sections"][field])]
                if field == "method":
                    add_figure(group, key, candidate, item)
                groups.append(group)
            section(groups, titles[key], key)
            continue
        groups = [[titles[key], text(f"版本：{candidate.get('version') or '未核实'}；{READ_LABELS[item['read_level']]}") , text(card.get("tldr") or "一句话结论未记录。")]]
        for label, field in [("研究问题", "problem"), ("已有方法的缺口", "prior_gap"), ("核心思路", "intuition")]:
            groups.append([text(label, bold=True), text(card.get(field) or "原文信息未记录。")])
        method = [text("方法", bold=True)]
        method.extend(text(f"{index}. {step}") for index, step in enumerate(card.get("method", []), 1))
        if not card.get("method"):
            method.append(text("方法信息未记录。"))
        add_figure(method, key, candidate, item)
        groups.append(method)
        experiments = [text("实验与证据", bold=True)]
        for index, experiment in enumerate(card.get("experiments", []), 1):
            groups.append(experiments + [text(f"实验 {index}：{experiment.get('question') or '检验问题未记录'}"), text("实验条件：" + _text(experiment.get("setup") or "未记录")), text("结果：" + _text(experiment.get("result") or "未记录"))])
            experiments = []
        if not card.get("experiments"):
            groups.append(experiments + [text("实验信息未记录，不能补造实验结果。")])
        groups.append([text("可记住的要点", bold=True)] + [text("• " + value) for value in card.get("takeaways", []) or ["要点未记录。"]])
        groups.append([text("局限与适用条件", bold=True)] + [text("• " + value) for value in card.get("limitations", []) or ["局限信息未记录。"]])
        section(groups, titles[key], key)
    for label, compact_rows in [
        ("旧版正文评估（legacy，完整说明见报告包）", legacy),
        ("仅摘要候选与待核验材料", summaries),
    ]:
        if compact_rows:
            section([[text(label, bold=True)]])
        for key, candidate, item in compact_rows:
            scope = "旧版正文评估；未生成结构化卡片" if compact_rows is legacy else _summary_scope(item)
            section([[titles[key], text(scope + "；版本：" + (candidate.get("version") or "未核实")), text(_summary(candidate, item))]], titles[key])
    if deep_mode and not structured:
        section([[text("本次暂无完成完整深读的精选论文。")]])
    elif not rows:
        section([[text("尚无已保存材料评估。")]])
    supplements = personal_digest_sections(state)
    if supplements:
        section([[text("社区与 AI 资讯补充", bold=True)]])
        for label, coverage, news in supplements:
            groups = [[text(label, bold=True), text(coverage)]]
            groups.extend([text(entry["date"] + " · " + entry["summary"]), link(entry["title"], entry["url"])] for entry in news)
            section(groups, groups[0][0])
    updates = state.get("deep_read_updates") or []
    if updates:
        upd_rows = [text("已深读论文版本更新提醒（不占当日深读名额）", bold=True)]
        for u in updates:
            detail = (
                f"原深读基于 {u.get('deep_read_version') or 'v1'}"
                + (f"（{u['deep_read_date']}）" if u.get("deep_read_date") else "")
                + f"，{u.get('update_date') or state.get('date', '')} 检测到 arXiv 新修订"
                + (f"（{u['comment']}）" if u.get("comment") else "")
            )
            upd_rows.append(link(u.get("title", u.get("arxiv_id", "")), u.get("url")))
            upd_rows.append(text(detail))
        section([upd_rows], upd_rows[0])
    report_url = _url(state.get("report_url"))
    if report_url:
        section([[link("完整报告", report_url)]])
    else:
        bundle_name = Path(
            state.get("bundle_path")
            or state.get("report_bundle", {}).get("bundle_path")
            or (str(state.get("date", "report")) + ".bundle.zip")
        ).name
        section([[text("报告包：" + bundle_name)]])
    if state.get("errors"):
        section([[text("待补范围：运行故障和未完成证据见报告附录。")]])
    section([[text("文末跨篇与主题关联", bold=True)]])
    found = False
    for key, candidate, item in ordered:
        relations = (item.get("card") or {}).get("relations", [])
        if relations:
            found = True
            section([[titles[key]] + [text(f"{relation.get('topic') or '主题未记录'}：{relation.get('reason', '')}；行动：{relation.get('action') or '未记录'}") for relation in relations]], titles[key])
        elif item.get("relevance"):
            found = True
            label = "摘要关联判断：" if not _body(candidate, item) else "旧版关联记录："
            section([[titles[key], text(label + item["relevance"])]], titles[key])
    if not found:
        section([[text("尚无已保存的关联判断。")]])
    return sections


def brief_markdown(config: dict, state: dict, image_keys: dict | None = None) -> str:
    """Offline readable preview of the same complete per-paper delivery."""
    lines = []
    for section in delivery_sections(config, state, image_keys):
        for row in section["rows"]:
            row_parts: list[str] = []
            for tag in row:
                if tag["tag"] == "img":
                    row_parts.append(f"![原图]({tag['image_key']})")
                elif tag["tag"] == "a":
                    row_parts.append(_link(tag["text"], tag["href"], markdown=True))
                else:
                    value = _md(tag["text"])
                    row_parts.append("**" + value + "**" if tag.get("style") else value)
            lines.append("".join(row_parts))
            lines.append("")
    return "\n".join(lines) + "\n"
