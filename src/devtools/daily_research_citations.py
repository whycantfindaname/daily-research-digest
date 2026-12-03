"""Reference extraction and bare numeric citation resolution for deep-read reports."""
from __future__ import annotations

import re

REF_HEADING_RE = re.compile(
    r"(?im)^(?:#{1,6}\s*)?(?:\d+\.?\s+)?(?:references|bibliography)\s*$"
)
APPENDIX_HEADING_RE = re.compile(
    r"(?im)^(?:#{1,6}\s*)?(?:appendix|supplementary\s+material|acknowledg(?:e)?ments)\b.*$"
)
# Matches [1] or 1. at line start in References
NUMBERED_REF_START_RE = re.compile(r"(?m)^(?:\[(\d{1,3})\]|(\d{1,3})\.)\s+(?=[A-Z\u4e00-\u9fff])")
# Matches standalone bare numeric citation brackets like [1], [22,23], [4, 16], [31-33], [31–33]
CITE_BRACKET_RE = re.compile(
    r"(?<!\[)\[(\d{1,3}(?:\s*[,，\-–—]\s*\d{1,3})*)\](?!\()"
)


def _clean_ref_entry(raw: str) -> str:
    """Turn a raw bibliography entry into a concise human-readable short title + year."""
    text = re.sub(r"##\s*Page\s*\d+\b[^\n]*", " ", raw)
    # Rejoin hyphenated line breaks from PDF extraction
    text = re.sub(r"-\s*\n\s*", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    # Strip trailing URLs/DOIs
    text = re.sub(r"https?://\S+", "", text).strip()
    text = re.sub(r"\bdoi:\s*\S+", "", text, flags=re.I).strip()

    year_match = re.search(r"\b(19\d{2}|20\d{2})\b", text)
    year = year_match.group(1) if year_match else ""

    title = ""
    # Pattern 1: "Authors: Title. In: Venue ..." (LNCS/Springer/Nature style like LEAP)
    colon_m = re.match(r"^[^:]{3,220}?:\s+(.+?)(?:\.\s+(?:In:|Proceedings|Advances|International|IEEE|ACM|CVPR|ICCV|ECCV|ICLR|ICML|NeurIPS|AAAI|ACL|EMNLP|arXiv|CoRR|Nature|Science|Journal|Transactions|Preprint|pp\.|vol\.)|$)", text)
    if colon_m:
        cand = colon_m.group(1).strip(" .,:;")
        if len(cand) >= 6:
            title = cand
    if not title:
        # Pattern 2: Quoted title: Authors, "Title," Venue, Year
        q_m = re.search(r'[“"]([^”"]{8,180})[”"]', text)
        if q_m:
            title = q_m.group(1).strip(" .,:;")
    if not title:
        # Pattern 3: Period-separated: Authors. Title. Venue/arXiv (Year).
        # Or Authors (Year). Title. Venue.
        stripped = re.sub(r"^[^.]{3,240}?(?:\(\d{4}[a-z]?\))?\.\s+", "", text, count=1)
        if stripped and stripped != text:
            # Take up to venue marker or first period after >= 12 chars
            seg = re.split(r"\.\s+(?:In\b|Proceedings|Advances|International|IEEE|ACM|arXiv|CoRR|Preprint|Journal|Transactions|\d{4}\b)", stripped, maxsplit=1)[0]
            seg = seg.split(". ")[0].strip(" .,:;")
            if len(seg) >= 6:
                title = seg
    if not title:
        title = text[:100].strip(" .,:;")

    # Clean noise and cap length cleanly: prefer method acronym + short title
    title = re.sub(r"\s+", " ", title).strip(" .,:;")
    if len(title) > 76:
        # If there's a crisp "MethodName: subtitle", keep "MethodName: short subtitle" or MethodName
        if ":" in title and 2 <= title.index(":") <= 32:
            head, tail = title.split(":", 1)
            short_tail = tail.strip()
            if len(short_tail) > 42:
                short_tail = short_tail[:42].rsplit(" ", 1)[0] + "…"
            title = f"{head.strip()}: {short_tail}"
        else:
            title = title[:72].rsplit(" ", 1)[0] + "…"
    if year and year not in title:
        return f"{title} ({year})"
    return title


def _short_citation_label(full_label: str) -> str:
    """Shorten a cleaned reference label for compact inline prose substitution."""
    m = re.match(r"^([A-Za-z0-9★*+\-]{2,28})\s*:", full_label)
    if m:
        yr = re.search(r"\((19\d{2}|20\d{2})\)$", full_label)
        return f"{m.group(1)} ({yr.group(1)})" if yr else m.group(1)
    if len(full_label) > 52:
        yr = re.search(r"\((19\d{2}|20\d{2})\)$", full_label)
        core = re.sub(r"\s*\((?:19\d{2}|20\d{2})\)$", "", full_label)
        short = core[:44].rsplit(" ", 1)[0] + "…"
        return f"{short} ({yr.group(1)})" if yr else short
    return full_label


def extract_reference_index(body: str, *, max_refs: int = 120) -> dict[int, str]:
    """Parse numbered references from a paper's References section into {num: 'Title (Year)'}."""
    if not body:
        return {}
    matches = list(REF_HEADING_RE.finditer(body))
    if not matches:
        return {}
    # Use the first real References section (usually after main body, before appendix)
    ref_start = matches[0].end()
    tail = body[ref_start:]
    # Stop at Appendix if it follows References
    app_m = APPENDIX_HEADING_RE.search(tail)
    ref_text = tail[: app_m.start()] if app_m else tail[:80000]

    # Strip page break headers/footers that break lines inside PDF text
    ref_text = re.sub(r"(?m)^## Page \d+\s*$", "", ref_text)
    ref_text = re.sub(r"(?m)^\d{1,3}\s*$", "", ref_text)

    starts = list(NUMBERED_REF_START_RE.finditer(ref_text))
    if len(starts) < 2:
        return {}
    refs: dict[int, str] = {}
    for idx, m in enumerate(starts):
        num = int(m.group(1) or m.group(2))
        if num <= 0 or num > 500 or num in refs:
            continue
        # Guard against spurious numbered section headings far out of sequence
        if refs and num > max(refs) + 25 and idx < 3:
            continue
        seg_start = m.end()
        seg_end = starts[idx + 1].start() if idx + 1 < len(starts) else len(ref_text)
        chunk = ref_text[seg_start:seg_end].strip()
        if len(chunk) < 15:
            continue
        refs[num] = _clean_ref_entry(chunk)
        if len(refs) >= max_refs:
            break
    return refs


def _expand_cite_numbers(spec: str) -> list[int]:
    nums: list[int] = []
    for part in re.split(r"[,，]", spec):
        part = part.strip()
        if not part:
            continue
        rm = re.fullmatch(r"(\d{1,3})\s*[\-–—]\s*(\d{1,3})", part)
        if rm:
            a, b = int(rm.group(1)), int(rm.group(2))
            if a <= b and (b - a) <= 10:
                nums.extend(range(a, b + 1))
            else:
                nums.extend([a, b])
        elif part.isdigit():
            nums.append(int(part))
    return nums


def resolve_bare_citations(text: str, ref_map: dict[int, str]) -> str:
    """Replace bare numeric citations like [22,23] or [6] with actual paper names from ref_map."""
    if not text or not ref_map:
        return text

    def _replace(match: re.Match[str]) -> str:
        raw_spec = match.group(1)
        nums = _expand_cite_numbers(raw_spec)
        if not nums:
            return match.group(0)
        resolved = [(n, ref_map[n]) for n in nums if n in ref_map]
        if not resolved:
            return match.group(0)

        # Look immediately before the match: if the paper/method name was ALREADY written right before [N],
        # simply drop the noisy [N] bracket! (e.g. "DeepEyes [13]" -> "DeepEyes", "V* [1]" -> "V*")
        prefix = text[max(0, match.start() - 48) : match.start()].rstrip()
        if len(resolved) == 1:
            n, full_label = resolved[0]
            # Extract leading ASCII token(s) immediately preceding the bracket
            tok_m = re.search(r"([A-Za-z][A-Za-z0-9★*+\-]{1,28}(?:\s+[A-Za-z][A-Za-z0-9★*+\-]{1,20})?)\s*$", prefix)
            if tok_m:
                cand_tok = tok_m.group(1).strip().lower().replace("*", "★")
                lbl_l = full_label.lower().replace("*", "★")
                if cand_tok in lbl_l or cand_tok.split()[-1] in lbl_l:
                    return ""

        labels = [_short_citation_label(lbl) for _, lbl in resolved[:4]]
        if len(resolved) > 4:
            labels.append(f"等 {len(resolved)} 篇")
        joined = "、".join(labels)
        # Avoid double parens if already inside parentheses
        open_p = prefix.count("（") + prefix.count("(")
        close_p = prefix.count("）") + prefix.count(")")
        if open_p > close_p:
            return f"：{joined}" if prefix and prefix[-1] not in "（(:：、，," else joined
        return f"（{joined}）"

    out = CITE_BRACKET_RE.sub(_replace, text)
    # Tidy any leftover spaces around Chinese parentheses/punctuation when a [N] was stripped or expanded
    out = re.sub(r"[ \t]+([，。；、：！？）)（])", r"\1", out)
    out = re.sub(r"([（(])[ \t]+", r"\1", out)
    out = re.sub(r" {2,}", " ", out)
    return out


def prepare_deep_read_body(body: str, max_chars: int) -> str:
    """Keep full main body + References within max_chars, trimming lengthy appendix first if needed."""
    if len(body) <= max_chars:
        return body
    ref_m = REF_HEADING_RE.search(body)
    if not ref_m:
        return body[:max_chars]
    main_part = body[: ref_m.start()]
    ref_tail = body[ref_m.start() :]
    app_m = APPENDIX_HEADING_RE.search(ref_tail)
    refs_only = ref_tail[: app_m.start()] if app_m else ref_tail
    appendix_part = ref_tail[app_m.start() :] if app_m else ""

    # Priority 1: keep full main body + full References
    if len(main_part) + len(refs_only) <= max_chars:
        rem = max_chars - len(main_part) - len(refs_only)
        if rem > 400 and appendix_part:
            return main_part + refs_only + "\n\n" + appendix_part[: rem - 80] + "\n\n[Appendix truncated for length]"
        return main_part + refs_only

    # Priority 2: keep up to 25% budget for References and 75% for Main Body
    ref_budget = min(len(refs_only), int(max_chars * 0.25))
    main_budget = max_chars - ref_budget - 120
    return main_part[:main_budget] + "\n\n[Main body truncated]\n\n" + refs_only[:ref_budget]
