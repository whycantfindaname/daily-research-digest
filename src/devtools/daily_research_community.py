"""Research support for the verified Google Drive inputs."""
from __future__ import annotations

import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from .daily_research_digest import CallError, read_json, write_json
from .daily_research_mac_projection import SIGNALS, URL, paper_id, public_news_url
from .daily_research_sources import acquisition_scope


def input_entries(folder: Path, mode: str, day: str, consumed: dict | None = None) -> list[dict]:
    files = sorted(path for path in (folder / mode).glob('????-??-??.json') if path.stem <= day)
    records = []
    for path in files:
        revision = path.stat().st_mtime_ns
        if (consumed or {}).get(path.stem) == revision:
            continue
        records.append({**read_json(path), 'staged_revision': revision})
    return records


def project(folder: Path, mode: str, day: str, progress: dict) -> dict:
    """Extract formal paper leads and coverage without embedding raw reports in state."""
    reports = []
    for entry in input_entries(folder, mode, day, progress.get('drive_revisions')):
        metadata = entry['source']
        info = {'date': metadata['date'], 'drive_revision': entry['staged_revision']}
        if mode == 'wechat':
            raw = json.loads(entry['body'])
            info['generated_at'] = raw['report']['generated_at']
            info['window_start'] = raw['extraction']['window']['since']
            info['window_end'] = raw['extraction']['window']['until']
            urls = [item['url'] for item in raw.get('resources', []) if item.get('url')]
            for item in raw['messages']:
                urls.extend(URL.findall(item['original']['content']))
        else:
            urls = URL.findall(entry['body'])
            captured = re.search(r'(?m)^captured_at:\s*(.+)$', entry['body'])
            if captured:
                info['generated_at'] = captured[1].strip().strip('\"\'')
        reports.append({**info, 'paper_ids': sorted({ident for url in urls if (ident := paper_id(url))}),
                        'news': []})
    available = [report for report in [progress.get('last_digest_meta'), *reports] if report]
    if not available:
        raise ValueError('No matching Google Drive input has been staged')
    latest = max(reversed(available), key=lambda report: report['date'])
    return {'mode': mode, 'latest': latest, 'reports': reports, 'origin': 'google_drive'}


def public_site(url: str) -> str:
    parts = urlsplit(url)
    recognized = public_news_url(url)
    if recognized:
        return recognized
    if parts.scheme == 'https' and parts.hostname in {
        'github.com', 'huggingface.co', 'modelscope.cn', 'mp.weixin.qq.com',
        'concordia-ai.com', 'www.concordia-ai.com',
    } and parts.path not in {'', '/'}:
        return f'https://{parts.hostname}{parts.path}'
    return ''


def collect_evidence(entries: list[dict]) -> tuple[dict, dict]:
    evidence = {}
    public_urls = {}
    topic_matches = re.compile(r'图像质量|多模态|评估|蒸馏|生成|视觉|copilot|agent|benchmark|inference|reasoning|multimodal|LLM', re.I)
    for entry in entries:
        source = entry['source']
        day = source['date']
        if source['mode'] == 'wechat':
            data = json.loads(entry['body'])
            relevant = []
            for item in data['messages']:
                text = item['original']['content'].strip()
                score = 2 * len(topic_matches.findall(text)) + len(SIGNALS.findall(text))
                if len(text) >= 18 and score:
                    relevant.append((score, item['source_ref'], text[:600]))
            for _, locator, text in sorted(relevant, key=lambda row: -row[0])[:60]:
                key = f'group-{len(evidence)+1}'
                evidence[key] = {'kind': 'group_discussion', 'date': day, 'file_id': source['file_id'],
                                 'locator': locator, 'text': text}
            urls = [item['url'] for item in data.get('resources', []) if item.get('url')]
        else:
            urls = []
            for line_no, line in enumerate(entry['body'].splitlines(), 1):
                if not line.startswith('- '):
                    continue
                links = URL.findall(line)
                urls.extend(links)
                if links and not any(paper_id(link) for link in links):
                    key = f'index-{len(evidence)+1}'
                    evidence[key] = {'kind': 'digest_lead', 'date': day, 'file_id': source['file_id'],
                                     'locator': line_no, 'text': line[2:]}
        for url in urls:
            if not paper_id(url) and (public := public_site(url)):
                public_urls.setdefault(public, day)
    return evidence, public_urls


def analyze(runner, entries: list[dict], profiles: list[dict], prior_titles: list[str]) -> list[dict]:
    evidence, public_urls = collect_evidence(entries)
    errors = []
    for url, day in public_urls.items():
        try:
            raw = runner.call([runner.config['smart_search'], 'fetch', url, '--format', 'json'],
                              'community-original', timeout=12)
            page = json.loads(raw)
            body = page.get('content')
            if page.get('ok') is False or page.get('error') or not isinstance(body, str) or len(body.strip()) < 220:
                raise ValueError('Original page body is missing or incomplete')
            gate = r'^(?:#+\s*)?(?:just a moment|sign in to continue|access denied|verify you are human|enable javascript|环境异常|访问受限)'
            if acquisition_scope(url, body) != 'body' or re.search(gate, body.lstrip()[:400], re.I):
                raise ValueError('Original site returned a wrapper or access page')
        except (CallError, OSError, ValueError) as exc:
            errors.append({'url': url, 'reason': str(exc)[:180]})
            continue
        key = f'page-{len(evidence)+1}'
        path = runner.evidence / 'community' / f'{key}.json'
        write_json(path, {'url': url, 'fetched': page})
        evidence[key] = {'kind': 'fetched_page', 'date': day, 'url': url, 'evidence_path': str(path), 'text': body[:6000]}

    return synthesize(runner, evidence, profiles, prior_titles, errors)


def synthesize(runner, evidence: dict, profiles: list[dict], prior_titles: list[str], errors: list[dict]) -> list[dict]:
    if not evidence:
        return []
    # Source locators and URLs are attached by the renderer from evidence IDs.
    # The model only needs the text already collected by the runner.
    model_evidence = {
        key: {'kind': row['kind'], 'date': row['date'],
              'text': URL.sub('[链接见来源]', row['text'])}
        for key, row in evidence.items()
    }
    payload = {'topics': [{'id': profile['id'], 'text': profile['text']} for profile in profiles],
               'reported_titles': prior_titles, 'evidence': model_evidence,
               'unavailable_page_count': len(errors)}
    raw_result = runner.model('community', payload)
    accepted, rejected = attach_sources(raw_result, evidence, profiles)
    flashes = attach_flashes(raw_result, evidence)
    daily_tldr = str(raw_result.get('daily_tldr') or '').strip()
    if hasattr(runner, 'state') and isinstance(runner.state, dict):
        if daily_tldr:
            runner.state['community_tldr'] = daily_tldr
        if flashes:
            runner.state['community_flashes'] = flashes
    write_json(runner.evidence / 'community' / 'result.json',
               {'daily_tldr': daily_tldr, 'items': accepted, 'general_flashes': flashes, 'unavailable': errors, 'rejected': rejected})
    return accepted


def attach_sources(result: dict, evidence: dict, profiles: list[dict]) -> tuple[list[dict], list[dict]]:
    accepted = []
    rejected = []
    configured = {profile['id'] for profile in profiles}
    for item in result['items']:
        refs = item['evidence_ids']
        if not set(refs) <= evidence.keys() or not set(item['topics']) <= configured:
            rejected.append({'title': item['title'], 'evidence_ids': refs, 'reason': 'Unknown evidence or topics'})
            continue
        sources = [{k: v for k, v in evidence[ref].items() if k != 'text'} for ref in refs]
        original_links = [source['url'] for source in sources if source['kind'] == 'fetched_page']
        if item['verified_details'] and not original_links:
            rejected.append({'title': item['title'], 'evidence_ids': refs, 'reason': 'Verified details lack original page evidence'})
            continue
        source_kinds = {source.get('kind') for source in sources}
        category = item.get('category') or ('ai_news' if ({'digest_lead', 'fetched_page'} & source_kinds) else 'group_insight')
        tag = item.get('tag') or ('行业动态' if category == 'ai_news' else '群聊观点')
        accepted.append({**item, 'category': category, 'tag': tag, 'sources': sources,
                         'url': original_links[0] if original_links else '',
                         'date': max(source['date'] for source in sources)})
    return accepted, rejected


def attach_flashes(result: dict, evidence: dict) -> list[dict]:
    flashes = []
    for entry in (result.get('general_flashes') or [])[:3]:
        refs = entry.get('evidence_ids') or []
        if not refs or not set(refs) <= evidence.keys():
            continue
        sources = [{k: v for k, v in evidence[ref].items() if k != 'text'} for ref in refs]
        original_links = [source['url'] for source in sources if source.get('kind') == 'fetched_page' and source.get('url')]
        if not original_links:
            # Allow verified public URL present in digest_lead evidence line
            for ref in refs:
                found = [u for u in URL.findall(evidence[ref].get('text', '')) if public_site(u)]
                if found:
                    original_links.append(found[0])
                    break
        flashes.append({
            'tag': str(entry.get('tag') or '行业快讯').strip(),
            'headline': str(entry.get('headline') or '').strip(),
            'url': original_links[0] if original_links else '',
            'date': max(source['date'] for source in sources),
            'sources': sources,
        })
    return flashes
