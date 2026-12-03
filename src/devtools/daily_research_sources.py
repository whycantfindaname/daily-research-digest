"""Script acquisition contracts. Snapshots never claim historical completeness."""
from __future__ import annotations

import html as html_lib
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
import time
from typing import Any
from urllib.parse import quote, urlencode

ATOM = {'a': 'http://www.w3.org/2005/Atom', 'o': 'http://a9.com/-/spec/opensearch/1.1/'}


def parse_record_date(raw: Any) -> date | None:
    """Parse a full calendar date (ISO or RFC-2822); reject year-only or month-only values."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    iso = re.match(r'^(\d{4}-\d{2}-\d{2})(?:$|[T\s])', text)
    if iso:
        try:
            return date.fromisoformat(iso.group(1))
        except ValueError:
            return None
    try:
        return parsedate_to_datetime(text).date()
    except (TypeError, ValueError, IndexError):
        return None


def arxiv_submission_window_days(day: str, recency_days: int = 1) -> int:
    """Return the UTC calendar lookback needed to cover arXiv's US Eastern 14:00 submission cutoff.

    Per arXiv official availability schedule (info.arxiv.org/help/availability.html):
    - Monday announcement covers Thu 14:00 ET -> Fri 14:00 ET (spans up to D-4 in UTC).
    - Tuesday announcement covers Fri 14:00 ET -> Mon 14:00 ET (spans up to D-4 in UTC).
    - Wed-Fri announcements cover prior-day 14:00 ET -> cutoff (spans up to D-2 in UTC).
    Persistent seen_papers.json deduplication ensures previously seen papers are never re-admitted.
    """
    target = date.fromisoformat(day)
    base = max(0, int(recency_days))
    wd = target.weekday()  # 0=Mon, 1=Tue, ..., 6=Sun
    if wd in (0, 1):
        return max(base, 4)
    return max(base, 2)


def is_fresh_for_daily(row: dict, day: str, recency_days: int = 1, *, source_kind: str = '') -> bool:
    """Return True only when the row has a verifiable date within the daily freshness window."""
    target = date.fromisoformat(day)
    window = max(0, int(recency_days))
    cutoff = target - timedelta(days=window)
    upper = target + timedelta(days=1)
    if source_kind == 'arxiv_new':
        ann_type = str(row.get('announcement_type') or '').strip().lower()
        if ann_type and ann_type != 'new':
            return False
        announced = parse_record_date(row.get('announcement_at')) or parse_record_date(row.get('published_at'))
        return announced is not None and cutoff <= announced <= upper
    if source_kind == 'arxiv_rss':
        ann_type = str(row.get('announcement_type') or '').strip().lower()
        if ann_type.startswith('replace'):
            return False
        announced = parse_record_date(row.get('announcement_at')) or parse_record_date(row.get('published_at'))
        return announced is not None and cutoff <= announced <= upper
    if source_kind == 'arxiv_submissions':
        sub_window = arxiv_submission_window_days(day, window)
        sub_cutoff = target - timedelta(days=sub_window)
        published = parse_record_date(row.get('published_at'))
        return published is not None and sub_cutoff <= published <= upper
    if source_kind == 'papers_cool_venue':
        return True
    if source_kind == 'hf_daily':
        submitted = parse_record_date(row.get('daily_submitted_at'))
        published = parse_record_date(row.get('published_at'))
        if submitted is not None:
            # HF Daily Papers pauses on Sat/Sun; on Sun/Mon bridge the weekend while guarding against old reshares.
            bridge = max(window, 3 if target.weekday() == 0 else (2 if target.weekday() == 6 else window))
            hf_cutoff = target - timedelta(days=bridge)
            if hf_cutoff <= submitted <= upper:
                if published is None or published >= target - timedelta(days=14):
                    return True
                return False
        return published is not None and cutoff <= published <= upper
    published = parse_record_date(row.get('published_at'))
    return published is not None and cutoff <= published <= upper


def _reconstruct_openalex_abstract(inverted: Any) -> str:
    if not isinstance(inverted, dict) or not inverted:
        return ''
    positions: list[tuple[int, str]] = []
    for word, idxs in inverted.items():
        if not isinstance(word, str) or not isinstance(idxs, list):
            continue
        for idx in idxs:
            if isinstance(idx, int):
                positions.append((idx, word))
    if not positions:
        return ''
    positions.sort(key=lambda pair: pair[0])
    return ' '.join(word for _, word in positions)


def _openalex_link_and_ids(item: dict) -> tuple[str, str, str]:
    ids = item.get('ids') or {}
    doi = str(item.get('doi') or ids.get('doi') or '').strip()
    doi = re.sub(r'^https?://(?:dx\.)?doi\.org/', '', doi, flags=re.I)
    arxiv_id = ''
    candidate_urls: list[str] = []
    oa = item.get('open_access') or {}
    if isinstance(oa.get('oa_url'), str) and oa['oa_url'].strip():
        candidate_urls.append(oa['oa_url'].strip())
    primary = item.get('primary_location') or {}
    for field in ('landing_page_url', 'pdf_url'):
        if isinstance(primary.get(field), str) and primary[field].strip():
            candidate_urls.append(primary[field].strip())
    for loc in item.get('locations') or []:
        if not isinstance(loc, dict):
            continue
        for field in ('landing_page_url', 'pdf_url'):
            if isinstance(loc.get(field), str) and loc[field].strip():
                candidate_urls.append(loc[field].strip())
    for val in [doi, *candidate_urls]:
        match = re.search(r'(?:arxiv\.org/(?:abs|pdf)/|10\.48550/arXiv\.)(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+/\d{7})', val, re.I)
        if match:
            arxiv_id = match.group(1)
            break
    if arxiv_id:
        return 'https://arxiv.org/abs/' + arxiv_id, doi, arxiv_id
    for url in candidate_urls:
        if url.startswith(('http://', 'https://')):
            return url, doi, arxiv_id
    if doi:
        return 'https://doi.org/' + doi, doi, arxiv_id
    return str(item.get('id') or '').strip(), doi, arxiv_id


def discovery_summary(row: dict) -> str:
    """Use explicit summary metadata or a labeled abstract, never a whole page."""
    explicit = row.get('abstract') or row.get('summary') or row.get('snippet')
    if explicit:
        return explicit
    body = row.get('text') or ''
    heading = re.search(r'(?im)^[ \t]*(?:\#{1,6}[ \t]*)?(?:\*\*)?Abstract(?:\*\*)?[ \t]*(?::[ \t]*([^\n]*)|\n)', body)
    if not heading:
        return ''
    rest = ((heading.group(1) or '') + '\n' + body[heading.end():]).strip()
    paragraph = re.split(r'\n\s*\n', rest, maxsplit=1)[0]
    if re.match(r'^\#{1,6}\s', paragraph):
        return ''
    return paragraph


def arxiv_atom(raw: str) -> tuple[list[dict], int]:
    root = ET.fromstring(raw)
    rows = []
    for entry in root.findall('a:entry', ATOM):
        url = entry.findtext('a:id', '', ATOM)
        if '/errors' in url:
            raise ValueError(entry.findtext('a:summary', 'arXiv API error', ATOM))
        version = url.rsplit('/abs/', 1)[-1]
        rows.append({'url': url.replace('http:', 'https:'), 'title': ' '.join(entry.findtext('a:title', '', ATOM).split()),
                     'summary': entry.findtext('a:summary', '', ATOM), 'arxiv_id': version,
                     'version': version, 'published_at': entry.findtext('a:published', '', ATOM),
                     'updated_at': entry.findtext('a:updated', '', ATOM),
                     'authors': [x.findtext('a:name', '', ATOM) for x in entry.findall('a:author', ATOM)],
                     'doi': entry.findtext('{http://arxiv.org/schemas/atom}doi', ''), 'source_type': 'paper'})
    return rows, int(root.findtext('o:totalResults', str(len(rows)), ATOM))


def rss_rows(raw: str, *, paper: bool = False) -> tuple[list[dict], str]:
    root = ET.fromstring(raw)
    rows = []
    items = root.findall('.//item')
    atom = not items and root.tag.endswith('feed')
    if atom:
        items = root.findall('a:entry', ATOM)
    for item in items:
        if atom:
            links = item.findall('a:link', ATOM)
            url = next((link.get('href', '') for link in links if link.get('rel', 'alternate') == 'alternate'), '')
            title, body, published = (item.findtext('a:' + name, '', ATOM) for name in ('title', 'summary', 'published'))
            body = body or item.findtext('a:content', '', ATOM)
            ident = item.findtext('a:id', '', ATOM)
        else:
            url, title, body, published, ident = (item.findtext(name, '') for name in ('link', 'title', 'description', 'pubDate', 'guid'))
        row: dict = {'url': url, 'title': title, 'summary': body, 'published_at': published, 'source_type': 'paper' if paper else 'blog', 'authors': []}
        if paper:
            # arXiv versioned GUID identifies the announced revision; date is an announcement date.
            match = re.search(r'(\d{4}\.\d{4,5}v\d+)', ident + ' ' + body + ' ' + url)
            if match:
                row.update(arxiv_id=match[1], version=match[1], url='https://arxiv.org/abs/' + match[1])
            row['announcement_at'] = published
            row['announcement_type'] = next((child.text or '' for child in item if child.tag.endswith('announce_type')), '')
        rows.append(row)
    built = root.findtext('.//lastBuildDate', '') or root.findtext('a:updated', '', ATOM)
    return rows, built


def _clean_html_text(fragment: str) -> str:
    text = re.sub(r'<[^>]+>', ' ', fragment or '')
    text = html_lib.unescape(text)
    return re.sub(r'\s+', ' ', text).strip()


def arxiv_new_listing(raw: str, category: str = '') -> tuple[list[dict], list[dict], str]:
    """Parse official https://arxiv.org/list/<cat>/new HTML into (new_rows, replacements, batch_date)."""
    batch_date = ''
    date_match = re.search(r'Showing new listings for\s+([^<]+)', raw, re.I)
    if date_match:
        raw_date = _clean_html_text(date_match.group(1))
        for fmt in ('%A, %d %B %Y', '%a, %d %b %Y', '%d %B %Y', '%B %d, %Y'):
            try:
                batch_date = datetime.strptime(raw_date, fmt).date().isoformat()
                break
            except ValueError:
                continue
    # Split body by <h3> headings inside <dl id='articles'> (or whole page fallback)
    dl_start = raw.find("<dl")
    body = raw[dl_start:] if dl_start != -1 else raw
    headings = list(re.finditer(r'<h3[^>]*>(.*?)</h3>', body, re.S | re.I))
    new_rows: list[dict] = []
    replacements: list[dict] = []

    def parse_entries(section_html: str, section_kind: str) -> None:
        dts = list(re.finditer(r'<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>', section_html, re.S | re.I))
        for match in dts:
            dt_html, dd_html = match.group(1), match.group(2)
            id_match = re.search(r'/abs/(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+/\d{7}(?:v\d+)?)', dt_html, re.I)
            if not id_match:
                id_match = re.search(r'arXiv:(\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+/\d{7}(?:v\d+)?)', dt_html, re.I)
            if not id_match:
                continue
            raw_id = id_match.group(1).strip()
            base_id = re.sub(r'v\d+$', '', raw_id)
            title_m = re.search(r"<div\s+class=['\"]list-title[^'\"]*['\"]>(.*?)</div>", dd_html, re.S | re.I)
            title = _clean_html_text(re.sub(r'<span\s+class=["\']descriptor["\']>.*?</span>', '', title_m.group(1), flags=re.S | re.I)) if title_m else raw_id
            authors_m = re.search(r"<div\s+class=['\"]list-authors[^'\"]*['\"]>(.*?)</div>", dd_html, re.S | re.I)
            authors = [_clean_html_text(a) for a in re.findall(r'<a[^>]*>(.*?)</a>', authors_m.group(1), re.S | re.I)] if authors_m else []
            comments_m = re.search(r"<div\s+class=['\"]list-comments[^'\"]*['\"]>(.*?)</div>", dd_html, re.S | re.I)
            comments = _clean_html_text(re.sub(r'<span\s+class=["\']descriptor["\']>.*?</span>', '', comments_m.group(1), flags=re.S | re.I)) if comments_m else ''
            summary_m = re.search(r"<p\s+class=['\"]mathjax['\"]>(.*?)</p>", dd_html, re.S | re.I)
            summary = _clean_html_text(summary_m.group(1)) if summary_m else ''
            if section_kind == 'new':
                versioned = raw_id if re.search(r'v\d+$', raw_id) else base_id + 'v1'
                new_rows.append({
                    'title': title,
                    'url': f'https://arxiv.org/abs/{versioned}',
                    'arxiv_id': versioned,
                    'version': versioned,
                    'doi': '',
                    'authors': authors,
                    'published_at': batch_date,
                    'announcement_at': batch_date,
                    'announcement_type': 'new',
                    'summary': summary,
                    'comments': comments,
                    'category': category,
                })
            elif section_kind == 'replace':
                replacements.append({
                    'arxiv_id': base_id,
                    'title': title,
                    'url': f'https://arxiv.org/abs/{base_id}',
                    'announcement_at': batch_date,
                    'comments': comments,
                    'category': category,
                })

    for idx, heading in enumerate(headings):
        label = _clean_html_text(heading.group(1)).lower()
        seg_start = heading.end()
        seg_end = headings[idx + 1].start() if idx + 1 < len(headings) else len(body)
        segment = body[seg_start:seg_end]
        if label.startswith('new submissions'):
            parse_entries(segment, 'new')
        elif label.startswith('replacement'):
            parse_entries(segment, 'replace')
    return new_rows, replacements, batch_date


def _sciverse_link_and_ids(item: dict) -> tuple[str, str, str]:
    oa = item.get('access_oa_url')
    oa_url = next((u for u in oa if isinstance(u, str) and u.strip()), '') if isinstance(oa, list) else (oa.strip() if isinstance(oa, str) else '')
    locs = item.get('locations') or []
    loc_urls = [loc.get('url') or loc.get('landing_page_url') or loc.get('pdf_url') or '' for loc in locs if isinstance(loc, dict)]
    loc_url = next((u.strip() for u in loc_urls if isinstance(u, str) and u.strip()), '')
    doi = (item.get('doi') or '').strip()
    arxiv_id = (item.get('arxiv_id') or '').strip()
    for candidate_url in [oa_url, *loc_urls, doi]:
        if isinstance(candidate_url, str):
            m = re.search(r'(?:arxiv\.org/(?:abs|pdf)/|10\.48550/arXiv\.)(\d{4}\.\d{4,5}|[a-z-]+/\d{7})', candidate_url, re.I)
            if m and not arxiv_id:
                arxiv_id = m.group(1)
    link = oa_url or loc_url or (f'https://arxiv.org/abs/{arxiv_id}' if arxiv_id else (f'https://doi.org/{doi}' if doi else (item.get('url') or '').strip()))
    return link, doi, arxiv_id


def personal_digest_page(source: dict, progress: dict, end: str, get: Callable) -> dict:
    """Resolve only public paper identifiers; preserve an independent source cursor."""
    mode = source['mode']
    after = progress.get('last_digest_date', '')
    url = 'personal-digest://' + mode + '?' + urlencode({'end': end, 'after': after})
    raw = get(url)
    digest = json.loads(raw)
    latest = digest['latest']
    latest_date = date.fromisoformat(latest['date']).isoformat()
    if digest['mode'] != mode or latest_date > end:
        raise ValueError('Personal digest source/date mismatch')
    reports = digest['reports']
    drive = digest.get('origin') == 'google_drive'
    first = '' if drive else after
    if any(not first < date.fromisoformat(report['date']).isoformat() <= latest_date for report in reports):
        raise ValueError('Personal digest returned an invalid report date')
    ids = sorted(set(progress.get('pending_paper_ids', [])) | {ident for report in reports for ident in report['paper_ids']})
    if any(not re.fullmatch(r'\d{4}\.\d{4,5}(?:v\d+)?', ident) for ident in ids):
        raise ValueError('Invalid projected public paper identifier')
    rows = []
    pending = set(ids)
    for start in range(0, len(ids), 50):
        batch = ids[start:start + 50]
        metadata_url = 'https://export.arxiv.org/api/query?' + urlencode({'id_list': ','.join(batch), 'max_results': len(batch)})
        try:
            found, _ = arxiv_atom(get(metadata_url))
        except (OSError, ValueError, ET.ParseError):
            continue
        for row in found:
            version = row['arxiv_id']
            matched = {ident for ident in batch if ident == version or ident == re.sub(r'v\d+$', '', version)}
            if matched:
                rows.append(row)
                pending.difference_update(matched)
    digest.update(status='available', paper_count=len({ident for report in reports for ident in report['paper_ids']}), metadata_pending=len(pending))
    next_progress = {**progress, 'last_digest_date': max(after, latest_date), 'last_digest_meta': latest, 'pending_paper_ids': sorted(pending)}
    if drive:
        next_progress['drive_revisions'] = dict(progress.get('drive_revisions', {}))
        next_progress['drive_revisions'].update({report['date']: report['drive_revision'] for report in reports})
    return {'rows': rows, 'raw': raw, 'url': url, 'done': True, 'next': next_progress,
            'semantics': 'Completed personal source coverage dates and public paper leads; separate from paper publication dates',
            'snapshot': True, 'fetched_at': datetime.now(UTC).isoformat(), 'personal_digest': digest}



def papers_cool_venue_links(entry_id: str) -> tuple[str, str]:
    """Resolve a papers.cool venue entry ID to (canonical_url, direct_pdf_url)."""
    raw = (entry_id or '').strip()
    prefix = 'https://papers.cool/venue/'
    if not raw.startswith(prefix):
        return (raw, '')
    slug = raw[len(prefix):]
    if slug.endswith('@OpenReview'):
        oid = slug[:-len('@OpenReview')]
        if oid:
            return (f'https://openreview.net/forum?id={oid}', f'https://openreview.net/pdf?id={oid}')
    if slug.endswith('@ACL'):
        aid = slug[:-len('@ACL')]
        if aid:
            return (f'https://aclanthology.org/{aid}/', f'https://aclanthology.org/{aid}.pdf')
    if slug.endswith('@CVF'):
        body = slug[:-len('@CVF')]
        if '@' in body:
            paper_slug, conf_year = body.rsplit('@', 1)
            m = re.fullmatch(r'([A-Za-z]+)(\d{4})', conf_year)
            if m and paper_slug:
                conf, yr = m.group(1), m.group(2)
                html_u = f'https://openaccess.thecvf.com/content/{conf}{yr}/html/{paper_slug}_{conf}_{yr}_paper.html'
                pdf_u = f'https://openaccess.thecvf.com/content/{conf}{yr}/papers/{paper_slug}_{conf}_{yr}_paper.pdf'
                return (html_u, pdf_u)
    return (raw, '')


def papers_cool_venue_atom(raw: str, *, venue: str = '') -> tuple[str, list[dict]]:
    """Parse a papers.cool /venue/<VENUE>/feed Atom document."""
    root = ET.fromstring(raw)
    edition = (root.findtext('a:title', '', ATOM) or venue or '').strip()
    rows: list[dict] = []
    for entry in root.findall('a:entry', ATOM):
        entry_id = (entry.findtext('a:id', '', ATOM) or '').strip()
        link_el = entry.find('a:link', ATOM)
        feed_link = (link_el.attrib.get('href', '') if link_el is not None else '').strip() or entry_id
        title = ' '.join((entry.findtext('a:title', '', ATOM) or '').split())
        if not title or not feed_link:
            continue
        summary = ' '.join((entry.findtext('a:summary', '', ATOM) or '').split())
        authors = [
            ' '.join((el.text or '').split())
            for el in entry.findall('a:author/a:name', ATOM)
            if (el.text or '').strip()
        ]
        updated = (entry.findtext('a:updated', '', ATOM) or '').strip()
        canonical_url, pdf_url = papers_cool_venue_links(entry_id or feed_link)
        row: dict[str, Any] = {
            'url': canonical_url or feed_link,
            'title': title,
            'summary': summary,
            'authors': authors,
            'published_at': updated[:10] if len(updated) >= 10 else updated,
            'updated_at': updated,
            'source_type': 'paper',
            'venue_edition': edition,
            'papers_cool_url': feed_link,
        }
        if pdf_url:
            row['pdf_url'] = pdf_url
        rows.append(row)
    return edition, rows


def _extract_lexical_terms(raw_terms: list[str]) -> list[str]:
    stop = {
        'the', 'and', 'for', 'with', 'from', 'that', 'this', 'into', 'over', 'using', 'based',
        'via', 'towards', 'toward', 'paper', 'papers', 'study', 'method', 'methods', 'model',
        'models', 'approach', 'framework', 'learning', 'neural', 'deep', 'network', 'networks',
        'analysis', 'evaluation', 'benchmark', 'benchmarks', 'large', 'data', 'dataset', 'task',
        'tasks', 'system', 'systems', 'training', 'performance', 'results', 'high', 'new',
    }
    phrases: list[str] = []
    tokens: list[str] = []
    seen: set[str] = set()
    for item in raw_terms:
        text = str(item or '').strip().lower()
        if not text:
            continue
        words = [w for w in re.findall(r'[a-z0-9][a-z0-9_-]{1,}', text) if w not in stop and len(w) >= 2]
        if 2 <= len(words) <= 4:
            ph = ' '.join(words)
            if ph not in seen:
                seen.add(ph)
                phrases.append(ph)
        for w in words:
            if w not in seen and len(w) >= 3:
                seen.add(w)
                tokens.append(w)
    return phrases + tokens


def _lexical_rank_venue_rows(rows: list[dict], raw_terms: list[str], limit: int) -> list[dict]:
    """Fast lexical pre-filter for large conference feeds (2k-5k papers) before GPU ranking."""
    terms = _extract_lexical_terms(raw_terms)
    if not terms:
        return rows[:limit]
    phrases = [t for t in terms if ' ' in t]
    tokens = [t for t in terms if ' ' not in t]
    scored: list[tuple[float, int, dict]] = []
    for idx, row in enumerate(rows):
        title_l = (row.get('title') or '').lower()
        summ_l = (row.get('summary') or '').lower()
        score = 0.0
        for ph in phrases:
            if ph in title_l:
                score += 6.0
            elif ph in summ_l:
                score += 3.0
        title_words = set(re.findall(r'[a-z0-9][a-z0-9_-]{1,}', title_l))
        summ_words = set(re.findall(r'[a-z0-9][a-z0-9_-]{1,}', summ_l))
        for tok in tokens:
            if tok in title_words:
                score += 2.5
            elif tok in summ_words:
                score += 1.0
        if score > 0:
            scored.append((score, -idx, row))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [row for _, _, row in scored[:limit]]


def source_page(source: dict, progress: dict, end: str, get: Callable) -> dict:
    """Fetch one page. Caller persists raw/page/candidates before this progress."""
    kind = source['kind']
    if kind == 'personal_digest':
        return personal_digest_page(source, progress, end, get)
    size = int(source.get('page_size', 100))
    if kind == 'arxiv_submissions':
        start = progress['window_start']
        finish = progress.get('window_end', end)
        end_suffix = source.get('end_time', '2359')
        query = '(' + ' OR '.join('cat:' + c for c in source['categories']) + ') AND submittedDate:[' + start.replace('-', '') + '0000 TO ' + finish.replace('-', '') + end_suffix + ']'
        offset = int(progress.get('offset', 0))
        sort_order = source.get('sort_order', 'ascending')
        url = 'https://export.arxiv.org/api/query?' + urlencode({'search_query': query, 'start': offset, 'max_results': size, 'sortBy': 'submittedDate', 'sortOrder': sort_order})
        raw = get(url)
        rows, total = arxiv_atom(raw)
        if not rows and offset < total:
            raise ValueError('arXiv pagination returned an empty page before totalResults')
        saved_total = progress.get('total')
        if saved_total is not None and saved_total != total:
            # Re-query the current interval; do not certify a shifting sequence as complete.
            raise ValueError('arXiv totalResults changed during paging; restart the saved interval')
        done = offset + len(rows) >= total
        next_progress = {**progress, 'offset': offset + len(rows), 'total': total, 'window_end': finish}
        semantics = 'UTC first submission; replacement catch-up is NOT proven'
    elif kind == 'arxiv_new':
        categories = list(source.get('categories') or [])
        if not categories:
            raise ValueError('arxiv_new source requires categories')
        base_url = str(source.get('base_url') or 'https://arxiv.org/list').rstrip('/')
        rows_by_id: dict[str, dict] = {}
        replacements_by_id: dict[str, dict] = {}
        listing_dates: dict[str, str] = {}
        urls = []
        for cat in categories:
            cat_url = f'{base_url}/{cat}/new'
            urls.append(cat_url)
            cat_raw = get(cat_url)
            cat_rows, cat_repls, batch_date = arxiv_new_listing(cat_raw, category=cat)
            if batch_date:
                listing_dates[cat] = batch_date
            for row in cat_rows:
                base_id = re.sub(r'v\d+$', '', row['arxiv_id'])
                if base_id not in rows_by_id:
                    row['categories'] = [cat]
                    rows_by_id[base_id] = row
                else:
                    if cat not in rows_by_id[base_id]['categories']:
                        rows_by_id[base_id]['categories'].append(cat)
            for rep in cat_repls:
                base_id = rep['arxiv_id']
                if base_id not in replacements_by_id:
                    replacements_by_id[base_id] = rep
        rows = list(rows_by_id.values())
        replacements = list(replacements_by_id.values())
        latest_batch = max(listing_dates.values()) if listing_dates else ''
        url = urls[0]
        raw = json.dumps({'listing_dates': listing_dates, 'new_count': len(rows), 'replacement_count': len(replacements)}, ensure_ascii=False)
        done = True
        next_progress = {**progress, 'last_listing_date': latest_batch, 'listing_dates': listing_dates}
        semantics = 'official arXiv /list/<cat>/new announcement batch (New submissions only; Replacements emitted separately)'
        return {'rows': rows, 'replacements': replacements, 'raw': raw, 'url': url, 'done': done, 'next': next_progress,
                'semantics': semantics, 'snapshot': True, 'fetched_at': datetime.now(UTC).isoformat()}
    elif kind in {'arxiv_rss', 'rss'}:
        feeds = source.get('feeds')
        if feeds is not None:
            active_feeds = [feed for feed in feeds if isinstance(feed, dict) and feed.get('enabled', True) and feed.get('url')]
            if not active_feeds:
                raise ValueError('RSS source feeds list has no enabled feed with url')
            rows, built_list, raw_pages, seen_urls = [], [], [], set()
            for feed in active_feeds:
                feed_raw = get(feed['url'])
                raw_pages.append(feed_raw)
                feed_rows, built = rss_rows(feed_raw, paper=kind == 'arxiv_rss')
                if built:
                    built_list.append(built)
                for row in feed_rows:
                    if feed.get('name') and not row.get('feed_name'):
                        row['feed_name'] = feed['name']
                    if row['url'] and row['url'] not in seen_urls:
                        seen_urls.add(row['url'])
                        rows.append(row)
            url = active_feeds[0]['url']
            raw = json.dumps(raw_pages) if len(raw_pages) > 1 else raw_pages[0]
            done, next_progress = True, {**progress, 'last_build_date': built_list[-1] if built_list else ''}
            semantics = f'feed snapshot ({len(active_feeds)} feeds); retention and historical completeness unproven'
        else:
            url = source.get('url') or 'https://rss.arxiv.org/rss/' + '+'.join(source['categories'])
            raw = get(url)
            rows, built = rss_rows(raw, paper=kind == 'arxiv_rss')
            done, next_progress = True, {**progress, 'last_build_date': built}
            semantics = 'announcement snapshot, US Eastern; no historical cursor' if kind == 'arxiv_rss' else 'feed snapshot; retention and historical completeness unproven'
    elif kind == 'crossref':
        issn = source.get('issn')
        if not issn:
            raise ValueError('Crossref source requires an explicitly configured journal ISSN')
        cursor = progress.get('cursor', '*')
        date_field = source.get('date_field', 'pub')
        prefix_name = 'index-date' if date_field == 'index' else 'pub-date'
        fields = f'from-{prefix_name}:' + progress['window_start'] + f',until-{prefix_name}:' + progress.get('window_end', end)
        params = {'filter': fields, 'rows': size, 'cursor': cursor}
        url = 'https://api.crossref.org/journals/' + issn + '/works?' + urlencode(params)
        raw = get(url)
        payload = json.loads(raw)
        if payload.get('status') != 'ok':
            raise ValueError('Crossref response status is not ok')
        message = payload['message']
        rows = []
        for item in message['items']:
            rows.append({'url': item.get('URL', 'https://doi.org/' + item['DOI']), 'doi': item['DOI'], 'title': ' '.join(item.get('title', [])), 'summary': item.get('abstract', ''), 'authors': [' '.join([a.get('given', ''), a.get('family', '')]).strip() for a in item.get('author', [])], 'published_at': '-'.join(str(v).zfill(2) for v in item.get('published', {}).get('date-parts', [[]])[0]), 'updated_at': item.get('indexed', {}).get('date-time', ''), 'source_type': 'paper'})
        next_cursor = message.get('next-cursor', '')
        done = len(rows) < size or not next_cursor
        if not done and (not next_cursor or [row['doi'] for row in rows] == progress.get('last_page_ids')):
            raise ValueError('Crossref cursor did not advance')
        next_progress = {**progress, 'cursor': next_cursor, 'last_page_ids': [row['doi'] for row in rows], 'window_end': progress.get('window_end', end)}
        semantics = (
            'Crossref indexed metadata updates (inclusive), not publication or complete journal coverage'
            if date_field == 'index'
            else 'Crossref published-date query (inclusive), sorted newest first'
        )
    elif kind == 'hf_daily':
        base_url = (source.get('base_url') or 'https://huggingface.co/api/daily_papers').rstrip('?')
        def _decode_hf(raw_text: str) -> Any:
            parsed = json.loads(raw_text)
            if source.get('transport') == 'smart_search':
                if parsed.get('ok') is not True or not isinstance(parsed.get('content'), str):
                    raise ValueError('HF proxy response has no successful content')
                content = parsed['content'].strip()
                if content.startswith('```json' + chr(10)) and content.endswith(chr(10) + '```'):
                    content = content[8:-4]
                try:
                    parsed = json.loads(content)
                except json.JSONDecodeError:
                    # Web-extract wrappers may escape brackets/underscores in raw JSON text.
                    parsed = json.loads(re.sub(r'\\([\[\]_])', r'\1', content))
            return parsed
        use_latest = bool(source.get('use_latest') or not end)
        url = base_url if use_latest else (base_url + '?' + urlencode({'date': end}))
        raw = get(url)
        payload = _decode_hf(raw)
        if not use_latest and isinstance(payload, dict) and 'must be less than or equal to' in str(payload.get('error', '')):
            url = base_url
            raw = get(url)
            payload = _decode_hf(raw)
        if isinstance(payload, dict) and payload.get('error'):
            raise ValueError(f'HF daily endpoint error: {payload["error"]}')
        if not isinstance(payload, list):
            raise ValueError('HF experimental daily endpoint did not return a list')
        rows = [
            {
                'url': 'https://arxiv.org/abs/' + item['paper']['id'],
                'arxiv_id': item['paper']['id'],
                'title': item['paper']['title'],
                'summary': item['paper'].get('summary') or item['paper'].get('ai_summary', ''),
                'ai_summary': item['paper'].get('ai_summary', ''),
                'upvotes': item['paper'].get('upvotes', 0),
                'authors': [a.get('name', '') for a in item['paper'].get('authors', [])],
                'published_at': item['paper'].get('publishedAt', ''),
                'daily_submitted_at': item['paper'].get('submittedOnDailyAt', ''),
                'source_type': 'paper',
            }
            for item in payload
        ]
        done, next_progress, semantics = True, dict(progress), 'curated daily snapshot; experimental endpoint; no completeness claim'
    elif kind == 'openalex':
        window_start = progress.get('window_start', end)
        window_end = progress.get('window_end', end)
        base_filter = f'from_publication_date:{window_start},to_publication_date:{window_end}'
        raw_queries = source.get('queries')
        queries = [q.strip() for q in (raw_queries if isinstance(raw_queries, list) else []) if isinstance(q, str) and q.strip()]
        issns = [i.strip() for i in (source.get('issns') or []) if isinstance(i, str) and i.strip()]
        if not queries and not issns:
            raise ValueError('OpenAlex source requires non-empty queries or issns')
        request_specs: list[dict[str, Any]] = []
        if issns:
            request_specs.append({'filter': base_filter + ',primary_location.source.issn:' + '|'.join(issns), 'per-page': size, 'sort': 'publication_date:desc'})
        start_idx = int(progress.get('query_index', 0)) % len(queries) if queries else 0
        batch_size = max(1, int(source.get('max_queries_per_run', len(queries) or 1)))
        selected = [queries[(start_idx + offset) % len(queries)] for offset in range(min(batch_size, len(queries)))] if queries else []
        for q in selected:
            request_specs.append({'filter': base_filter, 'search': q, 'per-page': size, 'sort': 'publication_date:desc'})
        rows, raw_pages, seen = [], [], set()
        url = ''
        for params in request_specs:
            url = 'https://api.openalex.org/works?' + urlencode(params)
            page_raw = get(url)
            raw_pages.append(page_raw)
            payload = json.loads(page_raw)
            for item in payload.get('results') or []:
                title = (item.get('title') or item.get('display_name') or '').strip()
                if not title:
                    continue
                link, doi, arxiv_id = _openalex_link_and_ids(item)
                if not link:
                    continue
                dedupe = arxiv_id or doi.lower() or link
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                authors = [
                    ((a.get('author') or {}).get('display_name') or '').strip()
                    for a in (item.get('authorships') or [])
                    if isinstance(a, dict)
                ]
                rows.append({
                    'url': link,
                    'doi': doi,
                    'arxiv_id': arxiv_id,
                    'title': title,
                    'summary': _reconstruct_openalex_abstract(item.get('abstract_inverted_index')),
                    'authors': [a for a in authors if a],
                    'published_at': str(item.get('publication_date') or ''),
                    'cited_by_count': item.get('cited_by_count', 0),
                    'source_type': 'paper',
                })
        raw = json.dumps(raw_pages) if len(raw_pages) > 1 else (raw_pages[0] if raw_pages else '')
        next_idx = (start_idx + len(selected)) % len(queries) if queries else 0
        done, next_progress, semantics = True, {**progress, 'query_index': next_idx}, 'OpenAlex publication-date filtered snapshot (inclusive)'
    elif kind == 's2_recommendations':
        if not source.get('positive_ids'):
            raise ValueError('Semantic Scholar recommendations require explicit positive seed IDs')
        url = 'https://api.semanticscholar.org/recommendations/v1/papers?' + urlencode({'limit': size, 'fields': 'paperId,title,abstract,authors,externalIds,url,publicationDate'})
        raw = get(url, {'positivePaperIds': source['positive_ids'], 'negativePaperIds': source.get('negative_ids', [])})
        payload = json.loads(raw)
        cutoff = progress.get('window_start', '') if source.get('filter_by_window') else ''
        rows = []
        for row in payload['recommendedPapers']:
            pub_date = row.get('publicationDate') or ''
            if cutoff and (not pub_date or pub_date < cutoff):
                continue
            ids = row.get('externalIds') or {}
            arxiv = ids.get('ArXiv', '')
            rows.append({'url': 'https://arxiv.org/abs/' + arxiv if arxiv else row['url'], 'doi': ids.get('DOI', ''), 'arxiv_id': arxiv, 'title': row['title'], 'summary': row.get('abstract') or '', 'authors': [a['name'] for a in row.get('authors', [])], 'published_at': pub_date, 'source_type': 'paper'})
        done, next_progress, semantics = True, dict(progress), 'seed recommendation snapshot; no pagination/completeness claim'
    elif kind == 's2_citations':
        seeds = source.get('positive_ids') or []
        if not seeds:
            raise ValueError('Semantic Scholar citations require explicit positive seed IDs')
        batch_size = max(1, int(source.get('max_seeds_per_run', len(seeds))))
        start_idx = int(progress.get('seed_index', 0)) % len(seeds)
        selected = [seeds[(start_idx + offset) % len(seeds)] for offset in range(min(batch_size, len(seeds)))]
        cutoff = progress.get('window_start', '')
        rows, raw_pages, seen = [], [], set()
        url = ''
        for seed in selected:
            url = 'https://api.semanticscholar.org/graph/v1/paper/' + quote(seed, safe='') + '/citations?' + urlencode({'offset': 0, 'limit': size, 'fields': 'citingPaper.paperId,citingPaper.title,citingPaper.abstract,citingPaper.authors,citingPaper.externalIds,citingPaper.url,citingPaper.publicationDate'})
            page_raw = get(url)
            raw_pages.append(page_raw)
            for item in json.loads(page_raw).get('data', []):
                paper = item.get('citingPaper') or {}
                if not paper.get('title'):
                    continue
                pub_date = paper.get('publicationDate') or ''
                if cutoff and pub_date and pub_date < cutoff:
                    continue
                ids = paper.get('externalIds') or {}
                arxiv = ids.get('ArXiv', '')
                doi = ids.get('DOI', '')
                link = ('https://arxiv.org/abs/' + arxiv) if arxiv else (paper.get('url') or (f'https://doi.org/{doi}' if doi else ''))
                if not link:
                    continue
                dedupe = arxiv or doi.lower() or link
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                rows.append({'url': link, 'doi': doi, 'arxiv_id': arxiv, 'title': paper['title'], 'summary': paper.get('abstract') or '', 'authors': [a.get('name', '') for a in paper.get('authors', []) if a.get('name')], 'published_at': pub_date, 'source_type': 'paper'})
        raw = json.dumps(raw_pages) if len(raw_pages) > 1 else (raw_pages[0] if raw_pages else '')
        next_idx = (start_idx + len(selected)) % len(seeds)
        done, next_progress, semantics = True, {**progress, 'seed_index': next_idx}, 'seed citation snapshot; bounded per-run seed rotation'
    elif kind in {'sciverse_search', 'sciverse_semantic'}:
        raw_queries = source.get('queries')
        queries = [q.strip() for q in (raw_queries if isinstance(raw_queries, list) else ([source.get('query', '')] if source.get('query') else [])) if isinstance(q, str) and q.strip()]
        if not queries:
            raise ValueError(f'{kind} requires query or non-empty queries')
        batch_size = max(1, int(source.get('max_queries_per_run', len(queries))))
        start_idx = int(progress.get('query_index', 0)) % len(queries)
        selected = [queries[(start_idx + offset) % len(queries)] for offset in range(min(batch_size, len(queries)))]
        rows, raw_pages, seen = [], [], set()
        url = ''
        for query in selected:
            params: dict[str, Any] = {'query': query, 'size': size}
            if source.get('year_from'):
                params['year_from'] = source['year_from']
            if source.get('journals'):
                params['journals'] = source['journals']
            url = f'smart-search://{kind.replace("_", "-")}?' + urlencode(params)
            page_raw = get(url)
            raw_pages.append(page_raw)
            payload = json.loads(page_raw)
            if payload.get('ok') is False:
                raise ValueError(payload.get('error') or f'{kind} returned ok=false')
            raw_obj = payload.get('raw') or {}
            items = raw_obj.get('results') if kind == 'sciverse_search' else raw_obj.get('hits')
            if items is None:
                items = payload.get('results') or payload.get('hits') or []
            seen_hits: set[str] = set()
            for item in items:
                title = (item.get('title') or '').strip()
                if not title:
                    continue
                doc_key = (item.get('doc_id') or '').strip() or title.lower()
                if doc_key in seen_hits:
                    continue
                seen_hits.add(doc_key)
                link, doi, arxiv_id = _sciverse_link_and_ids(item)
                if not link and kind == 'sciverse_semantic':
                    try:
                        lookup = json.loads(get('smart-search://sciverse-search?' + urlencode({'title_contains': title, 'size': 1})))
                        match = (((lookup.get('raw') or {}).get('results') or lookup.get('results') or [{}])[0])
                        link, lookup_doi, lookup_arxiv = _sciverse_link_and_ids(match)
                        doi = doi or lookup_doi
                        arxiv_id = arxiv_id or lookup_arxiv
                    except (ValueError, KeyError, OSError, IndexError):
                        link = ''
                if not link:
                    continue
                dedupe = arxiv_id or doi.lower() or link
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                authors = item.get('author') or item.get('authors') or []
                year = item.get('publication_published_year') or item.get('year') or ''
                row = {'url': link, 'doi': doi, 'arxiv_id': arxiv_id, 'title': title, 'summary': item.get('abstract') or '', 'authors': [a.get('name', a) if isinstance(a, dict) else str(a) for a in authors], 'published_at': str(item.get('publication_date') or item.get('publication_published_date') or year or ''), 'source_type': 'paper'}
                if item.get('doc_id'):
                    row['sciverse_doc_id'] = item['doc_id']
                rows.append(row)
        raw = json.dumps(raw_pages) if len(raw_pages) > 1 else (raw_pages[0] if raw_pages else '')
        next_idx = (start_idx + len(selected)) % len(queries)
        done, next_progress, semantics = True, {**progress, 'query_index': next_idx}, f'{kind} snapshot via Smart Search CLI'
    elif kind == 'papers_cool_venue':
        venues = [str(v).strip() for v in (source.get('venues') or []) if str(v).strip()]
        if not venues:
            raise ValueError('papers_cool_venue source requires non-empty venues list')
        base_url = str(source.get('base_url') or 'https://papers.cool/venue').rstrip('/')
        max_per_venue = max(1, int(source.get('max_candidates_per_venue', 30)))
        max_new_per_run = max(1, int(source.get('max_new_venues_per_run', 2)))
        min_year = int(source.get('min_year', 2026))
        seen_editions = dict(progress.get('seen_editions') or {})
        raw_terms = list(source.get('topic_terms') or source.get('keywords') or [])
        rows, raw_summary, seen_urls = [], [], set()
        new_ingested = 0
        url = f'{base_url}/{venues[0]}/feed'
        for venue in venues:
            v_url = f'{base_url}/{venue}/feed'
            url = v_url
            feed_raw = get(v_url)
            edition, venue_rows = papers_cool_venue_atom(feed_raw, venue=venue)
            if not edition:
                continue
            if seen_editions.get(venue) == edition:
                raw_summary.append({'venue': venue, 'edition': edition, 'status': 'already_seen', 'total': len(venue_rows), 'emitted': 0})
                continue
            yr_match = re.search(r'(20\d{2})', edition)
            edition_year = int(yr_match.group(1)) if yr_match else 0
            if edition_year and edition_year < min_year:
                seen_editions[venue] = edition
                raw_summary.append({'venue': venue, 'edition': edition, 'status': 'skipped_before_min_year', 'total': len(venue_rows), 'emitted': 0})
                continue
            if new_ingested >= max_new_per_run:
                raw_summary.append({'venue': venue, 'edition': edition, 'status': 'deferred_to_next_run', 'total': len(venue_rows), 'emitted': 0})
                continue
            filtered = _lexical_rank_venue_rows(venue_rows, raw_terms, max_per_venue)
            emitted = 0
            for row in filtered:
                if row['url'] not in seen_urls:
                    seen_urls.add(row['url'])
                    rows.append(row)
                    emitted += 1
            seen_editions[venue] = edition
            new_ingested += 1
            raw_summary.append({'venue': venue, 'edition': edition, 'status': 'ingested', 'total': len(venue_rows), 'emitted': emitted})
        raw = json.dumps({'venues': raw_summary}, ensure_ascii=False)
        done = True
        next_progress = {**progress, 'seen_editions': seen_editions, 'last_venue_summary': raw_summary}
        semantics = 'papers.cool venue Atom feed (incremental per conference edition + lexical pre-filter before GPU ranking)'
    else:
        raise ValueError('Unsupported source kind: ' + kind)
    result = {'rows': rows, 'raw': raw, 'url': url, 'done': done, 'next': next_progress, 'semantics': semantics, 'snapshot': kind in {'arxiv_rss', 'rss', 'hf_daily', 'openalex', 's2_recommendations', 's2_citations', 'sciverse_search', 'sciverse_semantic', 'papers_cool_venue'}, 'fetched_at': datetime.now(UTC).isoformat()}
    if kind == 'arxiv_rss':
        rss_repls = []
        for row in rows:
            if str(row.get('announcement_type') or '').lower().startswith('replace') and row.get('arxiv_id'):
                base_id = re.sub(r'v\d+$', '', row['arxiv_id'])
                rss_repls.append({
                    'arxiv_id': base_id,
                    'title': row.get('title') or base_id,
                    'url': f'https://arxiv.org/abs/{base_id}',
                    'announcement_at': str(row.get('announcement_at') or ''),
                    'comments': str(row.get('comments') or ''),
                    'category': str(row.get('category') or ''),
                })
        if rss_repls:
            result['replacements'] = rss_repls
    return result


def acquisition_scope(url: str, text: str) -> str:
    """Classify known acquisition shells independently of model reading labels."""
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    host = (parsed.hostname or '').lower()
    if host == 'exa.ai' and parsed.path.startswith('/library/publication/') and 'Showing the abstract' in text:
        return 'abstract'
    if host in {'semanticscholar.org', 'www.semanticscholar.org'} and parsed.path.startswith('/paper/'):
        return 'abstract'
    if host == 'dl.acm.org':
        if 'Reader environment loaded' in text and 'Loading publication' in text:
            return 'unavailable'
        if re.search(r'(?im)^#{1,6}\s+Abstract\s*$', text) and not re.search(r'(?im)^#{1,6}\s+(?:\d[. ]*)?(?:Introduction|Methods?|Experiments?|Results)\b', text):
            return 'abstract'
    return 'body'


def assessment_scope(candidate: dict, item: dict) -> str:
    """Only evidence cited by this assessment can establish its body scope."""
    from pathlib import Path

    paths = {entry.get('path') for entry in item.get('evidence', [])}
    scopes = []
    for read in candidate.get('reads', []):
        if read.get('path') not in paths or (candidate.get('version') and read.get('version') != candidate['version']):
            continue
        path = Path(read['path'])
        try:
            if path.is_file() and path.stat().st_size:
                scopes.append(acquisition_scope(read.get('url') or candidate.get('url', ''), path.read_text(encoding='utf-8')))
        except (OSError, UnicodeError):
            continue
    return 'body' if 'body' in scopes else ('abstract' if 'abstract' in scopes else 'unavailable')


def correct_assessment_scope(candidate: dict, item: dict) -> dict:
    """Return an honest saved assessment without discarding its raw card/evidence."""
    scope = assessment_scope(candidate, item)
    if item.get('read_level') not in {'key_body', 'body_and_figures'} or scope == 'body':
        return item
    corrected = dict(item)
    corrected['scope_correction'] = {'available': scope, 'reason': '已获取摘要包装页或阅读器空壳，尚未获取论文正文。' if scope == 'abstract' else '所引用的同版本正文不存在、为空或不可用，正文与实验待重新核验。', 'original_read_level': item['read_level'], 'original_card': item.get('card')}
    corrected.update(read_level='search_summary', focus=False, curated=False, figures_required=False, card=None)
    corrected['curation_criteria'] = {key: False for key in item.get('curation_criteria', {})}
    corrected['conditions'] = '仅摘要或页面元数据，正文与实验未核验；需获取论文正文。'
    return corrected


def canonical_saved_url(candidate: dict) -> str:
    """Honor GitHub's canonical chrome on saved renamed issue pages."""
    from pathlib import Path
    from urllib.parse import urlsplit, urlunsplit

    url = candidate.get('url', '')
    parsed = urlsplit(url)
    if parsed.hostname == 'github.com':
        for read in reversed(candidate.get('reads', [])):
            path = Path(read.get('path', ''))
            if not path.is_file():
                continue
            match = re.search(r'^\[Skip to content\]\((https://github\.com/[^\s)]+)#start-of-content\)', path.read_text(encoding='utf-8')[:2000], re.MULTILINE)
            if match:
                parsed = urlsplit(match[1])
                break
        return urlunsplit(('https', 'github.com', parsed.path.rstrip('/').lower(), '', ''))
    return url


def saved_abstract(candidate: dict) -> str:
    """Extract an explicit abstract, never treat the whole fetched page as one."""
    from pathlib import Path

    values = [candidate.get('summary', '')]
    for read in candidate.get('reads', []):
        path = Path(read.get('path', ''))
        if path.is_file():
            values.append(path.read_text(encoding='utf-8'))
    abstracts = []
    for text in values:
        match = re.search(r'(?im)^[ \t]*(?:#{1,6}\s*)?(?:\*\*)?ABSTRACT(?:\*\*)?[ \t]*\n', text)
        if not match:
            continue
        rest = text[match.end():]
        rest = re.split(r'(?im)^\s*(?:#{1,6}\s*)?(?:1\s*[. ]*INTRODUCTION|Introduction|## Page \d+)\b|Showing the abstract', rest, maxsplit=1)[0]
        # Metadata pages delimit paragraphs; PDF extraction uses line-wrapped prose.
        if '## Page ' not in text:
            rest = re.split(r'\n\s*\n', rest.strip(), maxsplit=1)[0]
        rest = re.split(r'(?i)project\s+page\s*:', rest, maxsplit=1)[0]
        rest = re.sub(r'-\s*\n\s*', '', rest)
        normalized = re.sub(r'[^a-z0-9]', '', rest.lower())
        if len(normalized) >= 150:
            abstracts.append(normalized)
    return max(abstracts, key=len, default='')


def saved_aliases(candidates: dict) -> dict[str, str]:
    """Deduplicate supported identities; unrelated title matches remain separate."""
    aliases: dict[str, str] = {}
    identities: dict[tuple[str, str], str] = {}
    for key, candidate in candidates.items():
        doi = candidate.get('doi', '').lower().removeprefix('https://doi.org/')
        work = 'doi:' + doi if doi and candidate.get('source_type') not in {'blog', 'web', 'engineering'} else canonical_saved_url(candidate)
        token = (work, candidate.get('version', ''))
        if work and token in identities:
            aliases[key] = identities[token]
        else:
            identities[token] = key
    papers = [(key, candidate) for key, candidate in candidates.items() if key.startswith('arxiv:')]
    for key, candidate in candidates.items():
        if not candidate.get('url', '').startswith('https://exa.ai/library/publication/'):
            continue
        abstract = saved_abstract(candidate)
        if not abstract:
            continue
        matches = [paper_key for paper_key, paper in papers if re.sub(r'\W', '', candidate.get('title', '').lower()) == re.sub(r'\W', '', paper.get('title', '').lower()) and abstract in saved_abstract(paper)]
        if len(matches) == 1:
            aliases[key] = matches[0]
    return aliases
