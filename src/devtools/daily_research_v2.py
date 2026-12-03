"""Connected v2 pipeline on the existing resumable Linux lifecycle."""
from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import re
import signal
import time
import uuid
from contextlib import contextmanager
from datetime import date, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from xml.etree.ElementTree import ParseError

from . import daily_research_observer as observer
from .daily_research_digest import (
    CallError,
    ResearchDeadline,
    Runner,
    article_worker,
    arxiv_versioned_id,
    extracted_results,
    http_url,
    identity,
    lock,
    now,
    process_birth,
    read_json,
    read_token,
    source_image_urls,
    stop_article_worker,
    write_json,
)
from .daily_research_citations import (
    extract_reference_index,
    prepare_deep_read_body,
    resolve_bare_citations,
)
from .daily_research_pdf_crop import crop_selected_visuals, extract_pdf_visuals, index_pdf_visuals
from .daily_research_ranking import Ranking
from .daily_research_sources import (
    acquisition_scope,
    arxiv_submission_window_days,
    correct_assessment_scope,
    discovery_summary,
    is_fresh_for_daily,
    source_page,
)

SEEN_STATUS_ORDER = {'seen': 0, 'skipped_abstract': 1, 'read': 2, 'deep_read': 3, 'reported': 4}


def _visual_page_number(path: str | Path) -> int | None:
    stem = Path(path).stem
    if stem.startswith('page-'):
        rest = stem.removeprefix('page-')
        return int(rest) if rest.isdigit() else None
    m = re.match(r'^crop-p(\d+)-', stem)
    return int(m.group(1)) if m else None


def _auto_select_deep_read_visuals(
    available: list[dict],
    sections: dict[str, str],
    requested: list[dict] | None = None,
    *,
    require_existing_path: bool = True,
) -> list[dict]:
    """Validate model-chosen visuals against full-PDF index/crops, with deterministic Q3/Q4 fallback."""
    if not available:
        return []
    by_id = {
        v['visual_id']: v
        for v in available
        if (not require_existing_path) or (v.get('path') and Path(v['path']).is_file())
    }
    pool = [by_id[v['visual_id']] for v in available if v['visual_id'] in by_id]
    main_pool = [v for v in pool if v.get('section', 'main') == 'main'] or pool
    selected: list[dict] = []
    used_ids: set[str] = set()
    for item in (requested or []):
        vid = str(item.get('visual_id') or '').strip()
        placement = str(item.get('placement') or '').strip()
        if vid in by_id and vid not in used_ids and placement in {'method', 'experiments'}:
            v = by_id[vid]
            selected.append({
                **v,
                'placement': placement,
                'caption_zh': str(item.get('caption_zh') or v.get('pdf_caption') or v.get('label') or '').strip(),
            })
            used_ids.add(vid)

    def _find_mentioned(text: str, kind: str) -> list[dict]:
        pat = r'(?:Table|Tab\.?|表)\s*(\d+[a-zA-Z]?)' if kind == 'table' else r'(?:Figure|Fig\.?|图)\s*(\d+[a-zA-Z]?)'
        nums = [m.lower() for m in re.findall(pat, text or '', re.I)]
        out: list[dict] = []
        for num in nums:
            for v in main_pool + pool:
                if v['visual_id'] not in used_ids and v['kind'] == kind and str(v.get('number', '')).lower() == num and v not in out:
                    out.append(v)
                    break
        return out

    # Ensure at least 1 method figure in Q3 if available
    if not any(v['placement'] == 'method' for v in selected):
        method_figs = _find_mentioned(sections.get('method', ''), 'figure')
        if not method_figs:
            method_figs = [v for v in main_pool if v['kind'] == 'figure' and v['visual_id'] not in used_ids]
        if method_figs:
            v = method_figs[0]
            selected.append({**v, 'placement': 'method', 'caption_zh': f"{v['label']}（第 {v['page']} 页）：{v.get('pdf_caption', '')[:160]}"})
            used_ids.add(v['visual_id'])

    # Ensure up to 2 experimental tables (or result figures) in Q4 if available
    exp_count = sum(1 for v in selected if v['placement'] == 'experiments')
    if exp_count == 0:
        exp_cands = _find_mentioned(sections.get('experiments', ''), 'table')
        if len(exp_cands) < 2:
            for v in main_pool:
                if v['kind'] == 'table' and v['visual_id'] not in used_ids and v not in exp_cands:
                    exp_cands.append(v)
        if not exp_cands:
            exp_cands = _find_mentioned(sections.get('experiments', ''), 'figure')
        for v in exp_cands[:2]:
            if v['visual_id'] not in used_ids:
                selected.append({**v, 'placement': 'experiments', 'caption_zh': f"{v['label']}（第 {v['page']} 页）：{v.get('pdf_caption', '')[:160]}"})
                used_ids.add(v['visual_id'])

    return selected[:4]



@contextmanager
def source_connection(runner, request, timeout):
    if not re.match(r'https?://(?:export\.|rss\.|www\.)?arxiv\.org/', request.full_url):
        with urlopen(request, timeout=timeout) as response:
            yield response
        return
    folder = Path(runner.config['lock_dir'])
    acquired = False
    while not acquired:
        if runner.remaining_research_seconds() <= 0:
            raise ResearchDeadline('Waiting for arXiv connection deadline')
        try:
            handle = lock(folder / 'arxiv-rate.lock', blocking=False)
            handle.__enter__()
            acquired = True
        except BlockingIOError:
            time.sleep(0.05)
    try:
        last = read_json(folder / 'arxiv-rate.json', {}).get('at', 0)
        pause = max(0, 3 - (time.time() - last))
        if runner.remaining_research_seconds() <= pause:
            raise ResearchDeadline('arXiv request spacing deadline')
        time.sleep(pause)
        write_json(folder / 'arxiv-rate.json', {'at': time.time()})
        with urlopen(request, timeout=runner.research_timeout(timeout)) as response:
            yield response
    finally:
        handle.__exit__(None, None, None)


def validate_config(config: dict) -> None:
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', config.get('instance_id', '')):
        raise ValueError('v2 requires a safe stable instance_id')
    topics = config.get('topics', [])
    if not topics or len({t['id'] for t in topics}) != len(topics) or any(not t.get('description') or not t.get('name') for t in topics):
        raise ValueError('v2 requires unique topics with name and description')
    sources = config.get('source_adapters', [])
    if len({s['id'] for s in sources}) != len(sources):
        raise ValueError('Source IDs must be unique')
    config['sources'] = [s['id'] for s in sources if s.get('enabled', True)]
    for field in ('article_workers', 'abstract_batch_size'):
        if not isinstance(config.get(field), int) or config[field] < 1:
            raise ValueError(field + ' must be a positive integer')
    if config.get('pipeline_mode') != 'community' and config.get('ranking', {}).get('dimensions', 0) < 1:
        raise ValueError('Explicit verified embedding dimensions required')
    queries = config.get('weekly_queries', [])
    if len({q['id'] for q in queries}) != len(queries):
        raise ValueError('Weekly query IDs must be unique')
    for source in sources:
        if int(source.get('page_size', 100)) < 1:
            raise ValueError('Source page_size must be positive')
    if len(config['instance_id']) > 40:
        raise ValueError('Instance ID too long')


class ArticlePool:
    """Coordinator-owned continuously refilled process pool, with durable gates."""
    def __init__(self, runner, *, deep_read: bool = False):
        self.runner = runner
        self.deep_read = deep_read
        self.active: dict = {}
        self.waiting: list[dict] = []
        self.assigned: set[str] = set()
        runner.recover_article_jobs()

    def aliases(self, key: str) -> set[str]:
        candidate = self.runner.state['candidates'][key]
        values = {identity(candidate)[0]}
        if candidate.get('doi'):
            values.add('doi:' + candidate['doi'].lower())
        values.update(alias['identity'] for alias in candidate.get('aliases', []))
        return values

    def add(self, actions: list[dict]) -> None:
        for action in actions:
            token = action['candidate_id'] if self.deep_read else read_token(action['candidate_id'], action['url'], action.get('pages', []), action.get('image_urls', []))
            if token in self.assigned:
                continue
            self.assigned.add(token)
            candidate = self.runner.state['candidates'][action['candidate_id']]
            if not self.deep_read and action not in candidate.setdefault('pending_reads', []):
                candidate['pending_reads'].append(action)
            self.waiting.append(action)
        self.runner.save()
        self.poll()

    def poll(self) -> None:
        r = self.runner
        for job_id, (process, job) in list(self.active.items()):
            if not process.is_alive():
                process.join()
                r.merge_article_job(job)
                if not self.deep_read:
                    for key in job['candidate_ids']:
                        r.record_read_outcome(key)
                del self.active[job_id]
        while self.waiting and len(self.active) < r.config['article_workers']:
            if r.remaining_research_seconds() <= 0:
                raise ResearchDeadline('Article dispatch deadline')
            busy = set().union(*(self.aliases(key) for _, job in self.active.values() for key in job['candidate_ids']))
            eligible = next((i for i, action in enumerate(self.waiting) if not self.aliases(action['candidate_id']) & busy), None)
            if eligible is None:
                break
            action = self.waiting.pop(eligible)
            aliases = self.aliases(action['candidate_id'])
            actions = [action]
            # Queued scopes of one work run sequentially in one worker.
            for other in list(self.waiting):
                if self.aliases(other['candidate_id']) & aliases:
                    actions.append(other)
                    aliases.update(self.aliases(other['candidate_id']))
                    self.waiting.remove(other)
            keys = list(dict.fromkeys(item['candidate_id'] for item in actions))
            job_id = ('deep-read-' if self.deep_read else 'article-') + uuid.uuid4().hex[:12]
            job = {'id': job_id, 'candidate_ids': keys, 'work': str(r.work / 'articles' / job_id), 'logs': str(r.logs / 'articles' / job_id), 'evidence': str(r.evidence / 'articles' / job_id), 'context_path': str(r.work / 'research-context.json'), 'status': 'running', 'started_at': now(), 'owner_pid': os.getpid()}
            context = multiprocessing.get_context('fork')
            gate = context.Event()
            process = context.Process(target=article_worker, args=(r, job, actions, gate))
            process.start()
            assert process.pid is not None
            job.update(pid=process.pid, process_birth=process_birth(process.pid))
            job['kind'] = 'deep_read' if self.deep_read else 'body_read'
            r.state.setdefault('article_jobs', {})[job_id] = job
            self.active[job_id] = (process, job)
            if not self.deep_read:
                for key in keys:
                    r.ledger['backlog'].setdefault(key, {})['status'] = 'running'
            r.checkpoint()
            gate.set()

    def drain(self) -> None:
        while self.waiting or self.active:
            if self.runner.remaining_research_seconds() <= 0:
                raise ResearchDeadline('Article completion deadline')
            self.poll()
            time.sleep(0.05)

    def stop(self) -> None:
        signal.setitimer(signal.ITIMER_REAL, 0)
        for process, job in self.active.values():
            stop_article_worker(process.pid, job.get('process_birth'), Path(job['work']))
            process.join()
            self.runner.merge_article_job(job)
            if not self.deep_read:
                for key in job['candidate_ids']:
                    self.runner.record_read_outcome(key)
        self.active.clear()
        self.runner.checkpoint()


class V2Runner(Runner):
    def __init__(self, config: dict, state: dict):
        super().__init__(config, state)
        self.ledger_path = Path(config['v2_state_dir']) / 'ledger.json'
        self.seen_path = Path(config['v2_state_dir']) / 'seen_papers.json'
        self.ledger = read_json(self.ledger_path, {'version': 2, 'instance_id': config['instance_id'], 'sources': {}, 'weeks': {}, 'backlog': {}})
        if self.ledger.get('instance_id') != config['instance_id']:
            raise ValueError('v2 state directory belongs to another instance')
        self.ledger.setdefault("candidates", {})
        self.state['pipeline_version'] = 2
        self.ledger['weeks'].setdefault(state['weekly_due'], {'queries': {}, 'plan': config.get('weekly_queries', [])})
        self.seen = self._load_seen()

    def _pipeline_mode(self) -> str:
        return str(self.config.get('pipeline_mode') or 'full')

    def _drive_inputs_dir(self) -> Path:
        configured = self.config.get('drive_inputs_dir')
        return Path(configured) if configured else Path(self.config['v2_state_dir']) / 'drive-inputs'

    def _is_backfill(self) -> bool:
        return bool(self.state.get('backfill'))

    def _strict_daily_mode(self) -> bool:
        return bool(self.config.get('daily_strict_recency')) and not self._is_backfill()

    def _persistent_seen_enabled(self) -> bool:
        return bool(self.config.get('persistent_seen_dedup', self.config.get('daily_strict_recency', False))) and not self._is_backfill()

    def _recency_days(self) -> int:
        if self.state.get('recency_days') is not None:
            return max(0, int(self.state['recency_days']))
        return max(0, int(self.config.get('daily_recency_days', 1)))

    def _weekly_enabled(self) -> bool:
        if self._is_backfill():
            return True
        if 'weekly_exploration_enabled' in self.config:
            return bool(self.config['weekly_exploration_enabled'])
        return not self._strict_daily_mode()

    def _backlog_enabled(self) -> bool:
        if self._is_backfill():
            return True
        if 'load_historical_backlog' in self.config:
            return bool(self.config['load_historical_backlog'])
        return not self._strict_daily_mode()

    def _source_kind(self, source_id: str) -> str:
        if source_id == 'weekly':
            return 'weekly'
        for adapter in self.config.get('source_adapters', []):
            if adapter.get('id') == source_id:
                return str(adapter.get('kind', ''))
        return ''

    @staticmethod
    def _arxiv_version_num(version: str) -> int | None:
        match = re.search(r'v(\d+)$', version or '')
        return int(match.group(1)) if match else None

    @classmethod
    def _is_newer_version(cls, old_version: str, new_version: str) -> bool:
        old_n = cls._arxiv_version_num(old_version)
        new_n = cls._arxiv_version_num(new_version)
        return old_n is not None and new_n is not None and new_n > old_n

    def _load_seen(self) -> dict:
        if self.seen_path.is_file():
            data = read_json(self.seen_path, {})
            if data.get('instance_id') != self.config['instance_id']:
                raise ValueError('seen_papers.json belongs to another instance')
            data.setdefault('works', {})
            data.setdefault('doi_index', {})
            return data
        data = {'version': 1, 'instance_id': self.config['instance_id'], 'works': {}, 'doi_index': {}}
        # Bootstrap once from historical ledger candidates and prior runs when persistent dedup is active.
        if self.config.get('persistent_seen_dedup', self.config.get('daily_strict_recency', False)):
            default_prior = (date.fromisoformat(self.state['date']) - timedelta(days=1)).isoformat()
            for cand in self.ledger.get('candidates', {}).values():
                if isinstance(cand, dict) and cand.get('url'):
                    self._merge_seen_record(data, cand, seen_date=default_prior)
            for row in self.history():
                cand = row.get('candidate')
                if not isinstance(cand, dict) or not cand.get('url'):
                    continue
                status = 'reported' if row.get('reported') else ('read' if (row.get('assessment') or {}).get('read_level') in {'key_body', 'body_and_figures'} else 'seen')
                self._merge_seen_record(
                    data, cand,
                    seen_date=row.get('date') or default_prior,
                    status=status,
                    reported_date=row.get('date') if row.get('reported') else None,
                    ingested_uuid=(row.get('ingest') or {}).get('id'),
                )
        return data

    def _merge_seen_record(
        self,
        store: dict,
        candidate: dict,
        *,
        seen_date: str,
        channel: str = '',
        status: str | None = None,
        reported_date: str | None = None,
        ingested_uuid: str | None = None,
        update_version: bool = True,
    ) -> None:
        ident, version = identity(candidate)
        doi = str(candidate.get('doi') or '').strip().lower()
        works = store['works']
        doi_index = store['doi_index']
        work_key = ident
        if work_key not in works and doi and doi in doi_index and doi_index[doi] in works:
            work_key = doi_index[doi]
        existing = works.get(work_key)
        if existing is None:
            channels = sorted(set((candidate.get('channels') or []) + ([channel] if channel else [])))
            existing = {
                'work_id': work_key,
                'version': version,
                'doi': doi,
                'title': (candidate.get('title') or '')[:300],
                'published_at': str(candidate.get('published_at') or ''),
                'first_seen_date': seen_date,
                'last_seen_date': seen_date,
                'channels': channels,
                'status': status or 'seen',
                'reported_date': reported_date,
                'deep_read_version': version if status in {'deep_read', 'reported'} else None,
                'deep_read_date': (reported_date or seen_date) if status in {'deep_read', 'reported'} else None,
                'ingested_uuid': ingested_uuid,
            }
            works[work_key] = existing
        else:
            if update_version and version and (not existing.get('version') or self._is_newer_version(existing['version'], version)):
                existing['version'] = version
            if doi and not existing.get('doi'):
                existing['doi'] = doi
            if seen_date and seen_date < (existing.get('first_seen_date') or seen_date):
                existing['first_seen_date'] = seen_date
            if seen_date and seen_date > (existing.get('last_seen_date') or ''):
                existing['last_seen_date'] = seen_date
            if channel and channel not in existing.setdefault('channels', []):
                existing['channels'].append(channel)
            if status and SEEN_STATUS_ORDER.get(status, 0) > SEEN_STATUS_ORDER.get(existing.get('status', 'seen'), 0):
                existing['status'] = status
            if status in {'deep_read', 'reported'}:
                if version and not existing.get('deep_read_version'):
                    existing['deep_read_version'] = version
                if seen_date and not existing.get('deep_read_date'):
                    existing['deep_read_date'] = reported_date or seen_date
            if reported_date:
                existing['reported_date'] = reported_date
            if ingested_uuid:
                existing['ingested_uuid'] = ingested_uuid
        if doi:
            doi_index[doi] = work_key

    def _seen_lookup(self, ident: str, doi: str) -> tuple[str | None, dict | None]:
        works = self.seen.get('works', {})
        if ident in works:
            return ident, works[ident]
        norm_doi = (doi or '').strip().lower()
        if norm_doi:
            mapped = self.seen.get('doi_index', {}).get(norm_doi)
            if mapped and mapped in works:
                return mapped, works[mapped]
        return None, None

    def check_deep_read_revisions(self, replacements: list[dict], source_id: str) -> list[dict]:
        """Match daily arXiv replacements strictly against previously deep-read/reported papers (O(1), zero GPU/LLM)."""
        if not replacements or not self.seen.get('works'):
            return []
        works = self.seen['works']
        existing_alerts = self.state.setdefault('deep_read_updates', [])
        alerted_ids = {item.get('work_id') for item in existing_alerts}
        matched: list[dict] = []
        for rep in replacements:
            raw_id = str(rep.get('arxiv_id') or '').strip()
            if not raw_id:
                continue
            base_id = re.sub(r'v\d+$', '', raw_id)
            work_id = 'arxiv:' + base_id
            entry = works.get(work_id)
            if not entry or entry.get('status') not in {'deep_read', 'reported'}:
                continue
            update_date = str(rep.get('announcement_at') or self.state['date'])
            if entry.get('last_revision_alert_date') == update_date or work_id in alerted_ids:
                continue
            entry['latest_replacement_date'] = update_date
            if rep.get('comments'):
                entry['latest_replacement_comment'] = str(rep['comments'])[:300]
            entry['last_revision_alert_date'] = update_date
            alert = {
                'work_id': work_id,
                'arxiv_id': base_id,
                'title': rep.get('title') or entry.get('title') or base_id,
                'url': rep.get('url') or f'https://arxiv.org/abs/{base_id}',
                'deep_read_version': entry.get('deep_read_version') or entry.get('version') or 'v1',
                'deep_read_date': entry.get('deep_read_date') or entry.get('reported_date') or entry.get('first_seen_date') or '',
                'update_date': update_date,
                'comment': str(rep.get('comments') or '')[:300],
                'source': source_id,
            }
            existing_alerts.append(alert)
            alerted_ids.add(work_id)
            matched.append(alert)
        if matched:
            self.save()
        return matched


    def _record_seen(
        self,
        candidate: dict,
        channel: str = '',
        status: str | None = None,
        *,
        reported_date: str | None = None,
        ingested_uuid: str | None = None,
        update_version: bool = True,
    ) -> None:
        self._merge_seen_record(
            self.seen,
            candidate,
            seen_date=self.state['date'],
            channel=channel,
            status=status,
            reported_date=reported_date,
            ingested_uuid=ingested_uuid,
            update_version=update_version,
        )

    def checkpoint(self) -> None:
        self.state['v2_progress'] = {'sources': self.ledger['sources'], 'weeks': self.ledger['weeks'], 'backlog': {k: {field: v.get(field) for field in ('status', 'reason', 'retry_after', 'version')} for k, v in self.ledger['backlog'].items()}, 'ledger_path': str(self.ledger_path), 'seen_papers_path': str(self.seen_path), 'seen_papers_count': len(self.seen.get('works', {}))}
        if not self._strict_daily_mode():
            self.ledger["candidates"].update(self.state["candidates"])
        self.save()  # Candidates/results always precede acquisition pointers.
        if not getattr(self, 'article_job', False):
            write_json(self.ledger_path, self.ledger)
            if self.seen.get('works') or self._persistent_seen_enabled():
                write_json(self.seen_path, self.seen)

    def history(self) -> list[dict]:
        if hasattr(self, '_history'):
            return self._history
        rows = []
        directories = [self.config['report_dir'], *self.config.get('history_report_dirs', [])]
        paths = sorted({path for folder in directories for path in (Path(folder) / '.runs').glob('*/state.json')})
        for path in paths:
            if path.resolve() == self.path.resolve() or path.parent.name > self.state['date']:
                continue
            prior = read_json(path, {})
            selected = {item['candidate_id']: item for item in (prior.get('analysis') or {}).get('items', [])}
            for key, candidate in prior.get('candidates', {}).items():
                candidate = dict(candidate)
                ident, version = identity(candidate)
                if ident.startswith('arxiv:') and not re.search(r'v\d+$', version):
                    # v1 sometimes kept a bare candidate while the successful reader
                    # journal recorded the actual revision. Use only that evidence.
                    verified = []
                    for read in candidate.get('reads', []):
                        actual = read.get('version', '')
                        assessment = read.get('assessment') or {}
                        token = read.get('action_token') or read_token(key, read['url'], read.get('pages', []), read.get('image_urls', []))
                        if re.fullmatch(re.escape(ident.removeprefix('arxiv:')) + r'v\d+', actual) and assessment.get('read_level') in {'key_body', 'body_and_figures'} and any(e.get('path') == read['path'] for e in assessment.get('evidence', [])) and prior.get('actions', {}).get(token, {}).get('status') == 'success' and Path(read['path']).is_file():
                            verified.append(actual)
                    if verified:
                        candidate['version'] = verified[-1]
                saved = selected.get(key) or candidate.get('assessment')
                saved = correct_assessment_scope(candidate, saved) if saved else saved
                rows.append({'date': prior.get('date', path.parent.name), 'candidate_id': key, 'candidate': candidate, 'assessment': saved, 'reported': key in selected and not (saved or {}).get('scope_correction') and prior.get('report_status') in {'written', 'manual_edit_preserved'}, 'ingest': prior.get('ingest', {}).get(key, {}), 'actions': prior.get('actions', {}), 'report': prior.get('report_path', str(Path(self.config['report_dir']) / (path.parent.name + '.md')))})
        self._history = rows
        return rows

    def apply_history(self, candidate: dict) -> None:
        topic_update = candidate.get('history_status') == 'topic_update' and candidate.get('topic_update_run_id') == self.state['run_id']
        super().apply_history(candidate)
        if topic_update and candidate.get('history_status') == 'already_reported':
            candidate['history_status'] = 'topic_update'

    def open_url(self, request, *, timeout):
        return source_connection(self, request, timeout)

    def get_source(self, url: str, payload: dict | None = None) -> str:
        if url.startswith('personal-digest://'):
            parsed = urlsplit(url)
            mode = parsed.netloc
            params = parse_qs(parsed.query)
            target = date.fromisoformat(params['end'][0]).isoformat()
            if mode not in {'wechat', 'aihot'}:
                raise ValueError('Unknown personal digest mode')
            host = self.config.get('personal_digest_ssh_host')
            if not host:
                from .daily_research_community import project
                source = next(row for row in self.config['source_adapters'] if row.get('mode') == mode)
                folder = self._drive_inputs_dir()
                progress = self.ledger['sources'].get(source['id'], {})
                return json.dumps(project(folder, mode, target, progress), ensure_ascii=False)
            after = date.fromisoformat(params['after'][0]).isoformat() if params.get('after') else '-'
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', host):
                raise ValueError('Invalid Mac digest configuration')
            projection = Path(__file__).with_name('daily_research_mac_projection.py').read_text(encoding='utf-8')
            return self.call(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host,
                              'python3', '-', mode, target, after], 'mac-digest-' + mode, stdin=projection, timeout=60)
        if url.startswith('smart-search://'):
            parsed = urlsplit(url)
            qs = parse_qs(parsed.query)
            cmd = parsed.netloc
            query = qs.get('query', [''])[0]
            argv = [self.config['smart_search'], cmd]
            if query:
                argv.append(query)
            if cmd == 'sciverse-search':
                argv.extend(['--page-size', qs.get('size', ['20'])[0]])
                if qs.get('title_contains'):
                    argv.extend(['--title-contains', qs['title_contains'][0]])
                if qs.get('year_from'):
                    argv.extend(['--year-from', qs['year_from'][0]])
                if qs.get('journals'):
                    argv.extend(['--journals', qs['journals'][0]])
            elif cmd == 'sciverse-semantic':
                argv.extend(['--top-k', qs.get('size', ['20'])[0]])
            argv.extend(['--format', 'json'])
            return self.call(argv, cmd)
        http_url(url)
        if '/api/daily_papers' in url and any(source.get('kind') == 'hf_daily' and source.get('transport') == 'smart_search' for source in self.config['source_adapters']):
            return self.call([self.config['smart_search'], 'fetch', url, '--format', 'json'], 'hf-proxy-fetch')
        request = Request(url, data=json.dumps(payload).encode() if payload is not None else None, headers={'User-Agent': 'daily-research-digest/2.0 (personal research)', 'Content-Type': 'application/json'})
        with self.open_url(request, timeout=self.research_timeout()) as response:
            return response.read().decode('utf-8')

    def profiles(self) -> list[dict]:
        feedback = read_json(Path(self.config['v2_state_dir']) / 'feedback.json', {'events': []})
        superseded = {event.get('supersedes') for event in feedback['events']}
        feedback['events'] = [event for event in feedback['events'] if event['request_id'] not in superseded]
        confirmed_by_topic: dict[str, list[str]] = {}
        ann_ref = self.config.get('annotations_file')
        if ann_ref:
            ann_path = Path(ann_ref).expanduser()
            if ann_path.is_file():
                for line in ann_path.read_text(encoding='utf-8').splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    for topic_entry in row.get('topics', []):
                        if topic_entry.get('source') in {'manual', 'confirmed'} and row.get('title'):
                            confirmed_by_topic.setdefault(topic_entry['id'], []).append(row['title'])
        profiles = []
        records = None
        for topic in self.config['topics']:
            text = topic['name'] + '\n' + topic['description']
            text += '\n关注：' + '; '.join(topic.get('preferences', []))
            text += '\n排除偏好：' + '; '.join(topic.get('exclusions', []))
            text += '\n关注作者：' + '; '.join(topic.get('authors', []))
            seeds = topic.get('seed_ids', [])
            if seeds:
                if records is None:
                    records = self.records()
                for record in records:
                    if identity(record)[0] in seeds:
                        text += '\n种子：' + record.get('title', '') + '\n' + record.get('abstract', '')
            for title in confirmed_by_topic.get(topic['id'], [])[:12]:
                text += '\n已确认正例：' + title
            latest = {}
            for event in feedback['events']:
                if event.get('topic') in {None, topic['id']} and event['kind'] in {'useful', 'not_useful'}:
                    latest[event['work_id']] = event
            for event in latest.values():
                text += '\n反馈 ' + event['kind'] + '：' + event.get('title', event['work_id']) + '；' + (event.get('reason') or '')
            revision = hashlib.sha256(text.encode()).hexdigest()[:16]
            profiles.append({'id': topic['id'], 'text': text, 'seed_ids': seeds, 'revision': revision})
        write_json(self.work / 'topic-profiles.json', profiles)
        return profiles

    def add_candidates(self, rows: list[dict], source: str, path: Path, topics: list[str] | None = None) -> list[str]:
        added = []
        source_kind = self._source_kind(source)
        strict_daily = self._strict_daily_mode()
        persistent_seen = self._persistent_seen_enabled()
        recency_days = self._recency_days()
        stats = self.state.setdefault('filtering_stats', {'skipped_stale': 0, 'skipped_seen': 0, 'admitted': 0, 'by_source': {}})
        src_stats = stats['by_source'].setdefault(source, {'fetched': 0, 'skipped_stale': 0, 'skipped_seen': 0, 'admitted': 0})
        for row in rows:
            src_stats['fetched'] += 1
            if strict_daily and not is_fresh_for_daily(row, self.state['date'], recency_days, source_kind=source_kind):
                stats['skipped_stale'] += 1
                src_stats['skipped_stale'] += 1
                continue
            candidate = {**row, 'url': http_url(row['url']), 'title': row.get('title') or row['url'], 'doi': row.get('doi', ''), 'arxiv_id': row.get('arxiv_id', ''), 'authors': row.get('authors', []), 'published_at': row.get('published_at', ''), 'summary': row.get('summary', ''), 'sources': [str(path)], 'channels': [source], 'topics': topics or [t['id'] for t in self.config['topics']], 'read_level': 'search_summary', 'reads': []}
            if candidate.get('source_type') in {'blog', 'web', 'engineering'}:
                candidate['referenced_ids'] = {name: candidate[name] for name in ('doi', 'arxiv_id') if candidate.get(name)}
                candidate['doi'] = candidate['arxiv_id'] = ''
            ident, version = identity(candidate)
            candidate.update(identity=ident, version=version)
            if persistent_seen:
                _, seen_entry = self._seen_lookup(ident, candidate.get('doi', ''))
                if seen_entry is not None and (seen_entry.get('first_seen_date') or '') < self.state['date']:
                    allow_reentry = bool(self.config.get('allow_version_reentry', False))
                    if not (allow_reentry and self._is_newer_version(seen_entry.get('version', ''), version)):
                        self._record_seen(candidate, source, update_version=False)
                        stats['skipped_seen'] += 1
                        src_stats['skipped_seen'] += 1
                        continue
            key = ident + '@' + version
            # DOI aliases bridge metadata in either arrival order. An actual
            # publisher body with unknown version remains distinct evidence.
            if candidate['doi']:
                matching = [(k, c) for k, c in self.state['candidates'].items() if c.get('doi', '').lower() == candidate['doi'].lower()]
                compatible = next(((k, c) for k, c in matching if not version or c.get('version') == version), None)
                if compatible:
                    key = compatible[0]
                elif version:
                    unversioned = next(((k, c) for k, c in matching if not c.get('version') and not c.get('reads') and not c.get('pending_reads')), None)
                    if unversioned:
                        old_key, current = unversioned
                        active = any(old_key in job['candidate_ids'] and job.get('status') != 'merged' for job in self.state.get('article_jobs', {}).values())
                        if not active:
                            candidate['sources'] = sorted(set(candidate['sources'] + current['sources']))
                            candidate['channels'] = sorted(set(candidate['channels'] + current['channels']))
                            candidate['aliases'] = current.get('aliases', []) + [{'url': current['url'], 'identity': current['identity'], 'version': '', 'source': 'publisher metadata; body not read'}]
                            self.state['candidates'].pop(old_key)
                            self.ledger['candidates'].pop(old_key, None)
                            self.ledger['backlog'].pop(old_key, None)
            if key in self.state['candidates']:
                current = self.state['candidates'][key]
                current['sources'] = sorted(set(current['sources'] + [str(path)]))
                current['channels'] = sorted(set(current['channels'] + [source]))
                if not current.get('summary') and candidate.get('summary'):
                    current['summary'] = candidate['summary']
                current.setdefault('aliases', []).append({'url': candidate['url'], 'identity': ident, 'version': version, 'source': source})
            else:
                self.apply_history(candidate)
                self.state['candidates'][key] = candidate
                added.append(key)
                stats['admitted'] += 1
                src_stats['admitted'] += 1
            self._record_seen(candidate, source, status='seen')
        self.save()
        return added

    def acquisition(self, pool: ArticlePool, ranker: Ranking | None, profiles: list[dict], *, personal_only: bool = False) -> None:
        planned = date.fromisoformat(self.state['date'])
        waiting = []
        strict_daily = self._strict_daily_mode()
        daily_start = (planned - timedelta(days=self._recency_days())).isoformat()
        for source in self.config['source_adapters']:
            if (source['kind'] == 'personal_digest') != personal_only:
                continue
            progress = self.ledger['sources'].setdefault(source['id'], {})
            if not source.get('enabled', True):
                progress.update(status='deferred', reason=source.get('deferred_reason', 'Configuration/access not verified'))
                continue
            if source.get('backfill_only') and not self._is_backfill():
                progress.update(status='backfill_only', reason='Skipped in daily-only mode; pass --backfill to enable')
                continue
            drive_input = personal_only and not self.config.get('personal_digest_ssh_host')
            if not drive_input and (progress.get('last_snapshot_date') == self.state['date'] or progress.get('covered_until', '') >= self.state['date']):
                if personal_only:
                    self.state.setdefault('personal_digests', {}).setdefault(source['id'], {
                        'mode': source['mode'], 'status': 'available',
                        'latest': progress.get('last_digest_meta', {}), 'reports': [],
                        'paper_count': 0, 'metadata_pending': len(progress.get('pending_paper_ids', [])),
                    })
                continue
            if strict_daily:
                eff_days = arxiv_submission_window_days(self.state['date'], self._recency_days()) if source['kind'] == 'arxiv_submissions' else self._recency_days()
                src_daily_start = (planned - timedelta(days=eff_days)).isoformat()
                if progress.get('window_end') != self.state['date'] or progress.get('window_start') != src_daily_start:
                    for field in ('offset', 'total', 'cursor', 'last_page_ids'):
                        progress.pop(field, None)
                    progress['window_start'] = src_daily_start
                    progress['window_end'] = self.state['date']
            else:
                start = progress.get('covered_until') or (planned - timedelta(days=7)).isoformat()
                if source['kind'] == 'arxiv_submissions' and progress.get('covered_until'):
                    # Submission dates can precede public announcement by a long weekend.
                    start = (date.fromisoformat(start) - timedelta(days=4)).isoformat()
                progress.setdefault('window_start', start)
                progress.setdefault('window_end', self.state['date'])
            waiting.append(source)
        self.checkpoint()
        while waiting:
            next_round = []
            # Each source gets one saved page per round; weekly gets one query when enabled.
            if not personal_only and self._weekly_enabled():
                self.explore(pool, ranker, profiles)
            for source in waiting:
                observer.mark(self, 'acquisition')
                sid = source['id']
                progress = self.ledger['sources'][sid]
                try:
                    eff_source = source
                    if source.get('kind') == 'papers_cool_venue' and not source.get('topic_terms') and not source.get('keywords'):
                        terms: list[str] = []
                        for t in self.config.get('topics', []):
                            terms.extend([t.get('name', ''), t.get('description', ''), *(t.get('preferences') or [])])
                        for q in self.config.get('weekly_queries', []):
                            if q.get('query'):
                                terms.append(q['query'])
                        for sa in self.config.get('source_adapters', []):
                            for q in (sa.get('queries') or []):
                                terms.append(q)
                        eff_source = {**source, 'topic_terms': terms}
                    page = source_page(eff_source, progress, self.state['date'], self.get_source)
                    path = self.evidence / 'sources' / sid / (uuid.uuid4().hex + '.json')
                    write_json(path, page)
                    self.add_candidates(page['rows'], sid, path, source.get('topics'))
                    if page.get('replacements'):
                        self.check_deep_read_revisions(page['replacements'], sid)
                    if page.get('personal_digest'):
                        self.state.setdefault('personal_digests', {})[sid] = page['personal_digest']
                    progress.update(page['next'], semantics=page['semantics'], last_page_path=str(path), last_success=page['fetched_at'], status='saved')
                    progress.pop('error', None)
                    self.state['errors'] = [error for error in self.state['errors'] if not error.startswith('Acquisition ' + sid + ':')]
                    if page['done']:
                        progress['status'] = 'snapshot' if page['snapshot'] else 'complete'
                        if page['snapshot']:
                            prior = progress.get('last_snapshot_date')
                            if source['kind'] == 'arxiv_rss' and (not prior or date.fromisoformat(prior) < planned - timedelta(days=1)):
                                progress.setdefault('gaps', []).append({'start': prior or progress['window_start'], 'end': self.state['date'], 'reason': 'RSS history/replacement announcements not provably recoverable'})
                            progress['last_snapshot_date'] = self.state['date']
                        else:
                            progress['covered_until'] = progress['window_end']
                            for field in ('offset', 'total', 'cursor', 'window_start', 'window_end'):
                                progress.pop(field, None)
                    else:
                        next_round.append(source)
                    self.checkpoint()
                except (OSError, ValueError, KeyError, ParseError, CallError) as exc:
                    if 'totalResults changed' in str(exc):
                        progress.pop('offset', None)
                        progress.pop('total', None)
                    progress.update(status='failed', error=str(exc), failed_at=now())
                    self.state['errors'].append('Acquisition ' + sid + ': ' + str(exc))
                    if personal_only:
                        self.state.setdefault('personal_digests', {})[sid] = {'mode': source['mode'], 'status': 'unavailable', 'latest': progress.get('last_digest_meta', {}), 'reports': []}
                    self.checkpoint()
                    continue
                if not personal_only:
                    pool.poll()
            # Save one page per source before starting a GPU ranking batch (unless global pool waits for all sources).
            if not personal_only and not self.config.get('ranking_global_pool'):
                self.judge_pending(pool, ranker, profiles)
            waiting = next_round

    def explore(self, pool: ArticlePool, ranker: Ranking | None, profiles: list[dict]) -> bool:
        unfinished = [(key, value) for key, value in sorted(self.ledger['weeks'].items()) if not value.get('completed') and key <= self.state['weekly_due']]
        eligible = [(key, value) for key, value in unfinished if any(value.get('queries', {}).get(q['id'], {}).get('status') != 'done' and value.get('queries', {}).get(q['id'], {}).get('attempt_run_id') != self.state['run_id'] for q in value.setdefault('plan', self.config.get('weekly_queries', [])))]
        week_key, week = eligible[0] if eligible else (self.state['weekly_due'], self.ledger['weeks'][self.state['weekly_due']])
        plan = week.setdefault('plan', self.config.get('weekly_queries', []))
        attempted = False
        for query in plan:
            prior = week['queries'].get(query['id'], {})
            if prior.get('status') == 'done' or prior.get('attempt_run_id') == self.state['run_id']:
                continue
            if attempted:
                continue
            attempted = True
            observer.mark(self, 'weekly_exploration')
            try:
                output = self.call([self.config['smart_search'], 'exa-search', query['query'], '--format', 'json', '--include-text'], 'weekly-search')
                payload = json.loads(output)
                rows = extracted_results(payload)
                page_path = self.evidence / 'weekly' / week_key / (query['id'] + '.json')
          
                write_json(page_path, {'query': query, 'response': payload, 'at': now()})
                candidates = [{**r, 'url': r.get('url') or r['link'], 'summary': discovery_summary(r), 'published_at': r.get('publishedDate', ''), 'source_type': query.get('source_type', 'web')} for r in rows]
                self.add_candidates(candidates, 'weekly', page_path, query.get('topics'))
                self.state['errors'] = [error for error in self.state['errors'] if not error.startswith('Exploration ' + query['id'] + ':')]
                week['queries'][query['id']] = {'status': 'done', 'saved_page': str(page_path), 'candidate_count': len(rows), 'at': now(), 'query': query['query'], 'attempt_run_id': self.state['run_id']}
                self.checkpoint()
            except (ValueError, KeyError, CallError, OSError) as exc:
                week['queries'][query['id']] = {'status': 'failed', 'error': str(exc), 'query': query['query'], 'attempt_run_id': self.state['run_id']}
                self.state['errors'].append('Exploration ' + query['id'] + ': ' + str(exc))
                self.checkpoint()
        week['completed'] = all(week['queries'].get(q['id'], {}).get('status') == 'done' for q in plan)
        self.checkpoint()
        return attempted

    def merge_article_job(self, job: dict) -> None:
        # Source pages/feedback scopes may arrive while this private reader runs.
        latest = {key: dict(self.state['candidates'][key]) for key in job['candidate_ids']}
        super().merge_article_job(job)
        for key, previous in latest.items():
            current = self.state['candidates'][key]
            for field in ('sources', 'channels', 'aliases'):
                for value in previous.get(field, []):
                    if value not in current.setdefault(field, []):
                        current[field].append(value)
            for field in ('abstract_revision', 'abstract_judgment', 'topic_judgments', 'ranking', 'topics'):
                if field in previous:
                    current[field] = previous[field]
            for action in previous.get('pending_reads', []):
                token = read_token(key, action['url'], action.get('pages', []), action.get('image_urls', []))
                if self.state['actions'].get(token, {}).get('status') != 'success' and action not in current.setdefault('pending_reads', []):
                    current['pending_reads'].append(action)
        self.save()

    def queue_read(self, key: str, pool: ArticlePool, action: dict | None = None) -> None:
        candidate = self.state['candidates'][key]
        existing = self.ledger['backlog'].get(key, {})
        if existing.get('status') == 'done' and not action:
            return
        if existing.get('status') == 'blocked' and not action:
            return
        if existing.get('retry_after', '') > self.state['date'] and not action:
            return
        url = (
            'https://arxiv.org/pdf/' + arxiv_versioned_id(candidate['identity'], candidate['version'])
            if candidate['identity'].startswith('arxiv:')
            else (candidate.get('pdf_url') or candidate['url'])
        )
        action = action or {'candidate_id': key, 'url': url, 'pages': [], 'image_urls': [], 'reason': '核验问题、方法、实验条件与局限，提取关键正文和原图。'}
        self.ledger['backlog'][key] = {**existing, 'status': 'pending', 'candidate': candidate, 'version': candidate['version'], 'action': action, 'run_id': self.state['run_id'], 'at': now()}
        self.checkpoint()
        pool.add([action])

    def judge_pending(self, pool: ArticlePool, ranker: Ranking | None, profiles: list[dict]) -> None:
        adjustments = observer.consume(self)
        for request in adjustments:
            for key in request['candidate_ids']:
                if not observer.evidence_complete(self.state, key):
                    self.queue_read(key, pool, {'candidate_id': key, 'url': self.state['candidates'][key]['url'], 'pages': [], 'image_urls': [], 'reason': request['instruction']})
        revision = ':'.join(p['revision'] for p in profiles) + json.dumps(adjustments, ensure_ascii=False)
        if getattr(self, '_ranking_failed', False):
            return
        profile_revisions = {p['id']: p['revision'] for p in profiles}
        scopes = {}
        for key, candidate in self.state['candidates'].items():
            saved = candidate.setdefault('topic_judgments', {})
            if candidate.get('history_status') == 'already_reported' and not saved:
                previous = candidate.get('previous_assessment') or candidate.get('assessment') or {}
                # Migration has no profile versions. Adopt only already assessed
                # topic IDs as the baseline; new topic IDs still require judgment.
                for topic in previous.get('topics', []):
                    if topic in profile_revisions:
                        saved[topic] = {'profile_revision': profile_revisions[topic], 'basis': 'legacy assessed topic baseline'}
            changed = [topic for topic, value in profile_revisions.items() if saved.get(topic, {}).get('profile_revision') != value]
            if changed:
                scopes[key] = changed
        pending = sorted(
            scopes,
            key=lambda key: (
                self.state['candidates'][key].get('history_status') == 'already_reported',
                -max((v.get('rerank', 0.0) for v in (self.state['candidates'][key].get('ranking') or {}).values()), default=0.0),
                -max((v.get('similarity', -1.0) for v in (self.state['candidates'][key].get('ranking') or {}).values()), default=-1.0),
            ),
        )
        size = self.config['abstract_batch_size']
        # Global single-pass GPU embedding + top-K reranking across all daily candidates
        if (
            self.config.get('ranking_global_pool')
            and ranker is not None
            and hasattr(ranker, 'rank_pool')
            and len(pending) > size
        ):
            unranked = [
                k for k in pending
                if any(
                    self.state['candidates'][k].get('ranking', {}).get(pid, {}).get('profile_revision') != profile_revisions[pid]
                    for pid in scopes[k]
                )
            ]
            if unranked:
                observer.mark(self, 'ranking')
                try:
                    rerank_k = max(size, int(self.config.get('ranking_rerank_pool_size', 120)))
                    ranker.rank_pool(unranked, profiles, rerank_top_k=rerank_k)
                except (ValueError, OSError, KeyError, CallError) as exc:
                    self.state['ranking_pending'] = pending
                    self._ranking_failed = True
                    self.state['errors'].append('Ranking: ' + str(exc))
                    self.save()
                    return
                self.state['errors'] = [error for error in self.state['errors'] if not error.startswith('Ranking:')]
                self.save()
            # Sort globally by (rerank, similarity) descending and prune low-scoring tail cleanly
            pending = sorted(
                scopes,
                key=lambda key: (
                    self.state['candidates'][key].get('history_status') == 'already_reported',
                    -max((v.get('rerank', 0.0) for v in (self.state['candidates'][key].get('ranking') or {}).values()), default=0.0),
                    -max((v.get('similarity', -1.0) for v in (self.state['candidates'][key].get('ranking') or {}).values()), default=-1.0),
                ),
            )
            max_abs = int(self.config.get('ranking_max_abstract_candidates', 0))
            if max_abs > 0 and len(pending) > max_abs:
                tail = pending[max_abs:]
                pending = pending[:max_abs]
                for key in tail:
                    candidate = self.state['candidates'][key]
                    skip_row = {'candidate_id': key, 'topics': [], 'decision': 'skip', 'reason': '全局向量与重排得分低于当日初筛阈值，自动跳过。'}
                    candidate.setdefault('topic_judgments', {}).update({
                        topic: {'profile_revision': profile_revisions[topic], 'decision': 'skip', 'related': False, 'reason': skip_row['reason']}
                        for topic in scopes[key]
                    })
                    candidate.update(abstract_judgment=skip_row, abstract_revision=revision)
                    if not candidate.get('assessment') and candidate.get('history_status') != 'already_reported':
                        candidate['assessment'] = self.summary_assessment(key, skip_row)
                    self._record_seen(candidate, status='skipped_abstract')
                self.save()

        for offset in range(0, min(len(pending), size), size):
            keys = pending[offset:offset + size]
            batch_profiles = [p for p in profiles if any(p['id'] in scopes[key] for key in keys)]
            if ranker is None:
                self.state['ranking_pending'] = pending[offset:]
                self.save()
                return
            already_ranked = all(
                all(
                    self.state['candidates'][k].get('ranking', {}).get(p['id'], {}).get('profile_revision') == p['revision']
                    for p in batch_profiles
                )
                for k in keys
            )
            if already_ranked:
                keys = sorted(
                    keys,
                    key=lambda k: (
                        max((v.get('rerank', 0.0) for v in (self.state['candidates'][k].get('ranking') or {}).values()), default=0.0),
                        max((v.get('similarity', -1.0) for v in (self.state['candidates'][k].get('ranking') or {}).values()), default=-1.0),
                    ),
                    reverse=True,
                )
            else:
                observer.mark(self, 'ranking')
                try:
                    keys = ranker.rank(keys, batch_profiles)
                except (ValueError, OSError, KeyError, CallError) as exc:
                    self.state['ranking_pending'] = pending[offset:]
                    self._ranking_failed = True
                    self.state['errors'].append('Ranking: ' + str(exc))
                    self.save()
                    return
            self.state['errors'] = [error for error in self.state['errors'] if not error.startswith('Ranking:')]
            observer.mark(self, 'abstract_judgment')
            records = [{'candidate_id': key, 'title': self.state['candidates'][key]['title'], 'abstract': self.state['candidates'][key].get('summary', ''), 'source_type': self.state['candidates'][key].get('source_type'), 'ranking': self.state['candidates'][key].get('ranking'), 'topics_to_assess': scopes[key]} for key in keys]
            payload = {'profiles': batch_profiles, 'user_adjustments': adjustments, 'candidates': records}
            try:
                result = self.model('abstract', payload)
                self.validate_abstract_result(result, payload)
            except (CallError, ValueError) as exc:
                self._ranking_failed = True
                self.state['ranking_pending'] = pending[offset:]
                self.state['errors'].append('Abstract judgment: ' + str(exc))
                self.save()
                return
            self.state['errors'] = [error for error in self.state['errors'] if not error.startswith('Abstract judgment:')]
            allowed = {p['id'] for p in profiles}
            for row in result['items']:
                key = row['candidate_id']
                candidate = self.state['candidates'][key]
                was_reported = candidate.get('history_status') == 'already_reported'
                known_topics = set(candidate['topic_judgments'])
                new_topics = set(row['topics']) - known_topics
                candidate['topic_judgments'].update({topic: {'profile_revision': profile_revisions[topic], 'decision': row['decision'], 'related': topic in row['topics'], 'reason': row['reason']} for topic in scopes[key]})
                topics = [topic for topic in candidate.get('topics', []) if topic not in scopes[key] and topic in allowed] + row['topics']
                candidate.update(abstract_judgment=row, abstract_revision=revision, topics=list(dict.fromkeys(topics)))
                existing = candidate.get('assessment')
                if was_reported and not existing:
                    previous = candidate.get('previous_assessment') or {}
                    if previous.get('read_level') in {'key_body', 'body_and_figures'}:
                        prior = next((r for r in reversed(self.history()) if identity(r['candidate']) == identity(candidate) and r.get('assessment') == previous), None)
                        if prior:
                            candidate['reads'] = [read for read in prior['candidate'].get('reads', []) if Path(read['path']).is_file()]
                            candidate['sources'] = sorted(set(candidate['sources'] + prior['candidate'].get('sources', [])))
                            if prior['candidate'].get('notes_path'):
                                candidate['notes_path'] = prior['candidate']['notes_path']
                            candidate['assessment'] = existing = json.loads(json.dumps(previous))
                            existing['candidate_id'] = key
                if existing and existing.get('read_level') in {'key_body', 'body_and_figures'}:
                    existing['topics'] = candidate['topics']
                    card = existing.get('card')
                    if card:
                        card['relations'] = [relation for relation in card['relations'] if relation['topic'] not in scopes[key] and relation['topic'] in allowed]
                        card['relations'].extend({'topic': topic, 'reason': '摘要关联复核；共用既有篇级证据：' + row['reason'], 'action': '浏览'} for topic in row['topics'])
                    if was_reported and new_topics and row['decision'] == 'read':
                        candidate['history_status'] = 'topic_update'
                        candidate['topic_update_run_id'] = self.state['run_id']
                    continue
                if was_reported and not (new_topics and row['decision'] == 'read'):
                    continue
                if was_reported:
                    candidate['history_status'] = 'topic_update'
                    candidate['topic_update_run_id'] = self.state['run_id']
                if row['decision'] == 'read':
                    self.queue_read(key, pool)
                else:
                    candidate['assessment'] = self.summary_assessment(key, row)
                    self._record_seen(candidate, status='skipped_abstract')
            if len(pending) > size:
                self.state['ranking_pending'] = pending[size:]
            else:
                self.state.pop('ranking_pending', None)
            self.save()
            pool.poll()

    def summary_assessment(self, key: str, row: dict) -> dict:
        candidate = self.state['candidates'][key]
        return {'candidate_id': key, 'topics': row['topics'], 'focus': False, 'curated': False, 'curation_criteria': {k: False for k in ('specific_connection', 'key_body_checked', 'reusable_value', 'verifiable_identity')}, 'read_level': 'search_summary', 'figures_required': False, 'authors': candidate['authors'], 'published_at': candidate['published_at'], 'source_type': 'paper' if (candidate.get('source_type') == 'paper' or (candidate.get('source_type') not in {'blog', 'web', 'engineering'} and key.startswith(('arxiv:', 'doi:')))) else 'blog', 'doi': candidate.get('doi', ''), 'explanation': row['reason'], 'relevance': row['reason'], 'conditions': '仅摘要判断，正文和实验未核验。', 'quality_reason': row['decision'], 'evidence': [], 'change_summary': ''}

    def record_read_outcome(self, key: str) -> None:
        candidate = self.state['candidates'][key]
        entry = self.ledger['backlog'].setdefault(key, {})
        assessed = candidate.get('assessment', {})
        success = observer.evidence_complete(self.state, key)
        if assessed.get('scope_correction'):
            entry.update(status='blocked', candidate=candidate, version=candidate['version'], reason=assessed['scope_correction']['reason'])
            entry.pop('retry_after', None)
            self.checkpoint()
            return
        if success and not (assessed.get('figures_required') and assessed.get('read_level') != 'body_and_figures'):
            entry.update(status='done', candidate=candidate, version=candidate['version'], completed_at=now())
            entry.pop('retry_after', None)
            self._record_seen(candidate, status='read')
        else:
            failures = [a.get('error', '') for a in self.state['actions'].values() if a.get('candidate_id') == key and a.get('status') == 'failed']
            reason = '\n'.join(failures) or 'Required evidence incomplete or worker interrupted'
            blocked = bool(re.search('404|another paper|differs from|identity conflict', reason))
            entry.update(status='blocked' if blocked else 'retryable', candidate=candidate, version=candidate['version'], reason=reason, retry_after=(date.fromisoformat(self.state['date']) + timedelta(days=1)).isoformat())
        self.checkpoint()

    def prepare_image_evidence(self, body: Path, pdf: Path | None, url: str) -> dict:
        limit = int(self.config.get('figure_batch_size', 4))
        if pdf:
            import fitz
            with fitz.open(pdf) as doc:
                pages = [page.number + 1 for page in doc if re.search(r'(?:Figure|Fig\.|Table)\s*\d', page.get_text(), re.IGNORECASE) and (page.get_images() or page.get_drawings())]
            return {'pages': pages[:limit], 'image_urls': []}
        urls = source_image_urls(body.read_text(encoding='utf-8'), url)
        return {'pages': [], 'image_urls': urls[:limit]}

    def body_assessment(self, candidate_id: str, text_path: Path, url: str, scope: str, notes: dict, library_show: str, images: list[str]) -> dict:
        candidate = self.state['candidates'][candidate_id]
        body = text_path.read_text(encoding='utf-8')
        if acquisition_scope(url, body) != 'body':
            row = candidate.get('abstract_judgment') or {'topics': candidate.get('topics', []), 'reason': '已获取摘要包装页，尚待论文正文。', 'decision': 'read'}
            item = self.summary_assessment(candidate_id, row)
            item['evidence'] = [{'path': str(text_path), 'url': url, 'location': 'acquired abstract/metadata page'}]
            item['scope_correction'] = {'available': acquisition_scope(url, body), 'reason': '已获取摘要包装页或阅读器空壳，尚未获取论文正文。'}
            return {'items': [item]}
        # Full paragraphs/pages are selected; omitted ranges remain explicit.
        matches = list(re.finditer(r'^#{1,6}\s+.+$', body, re.MULTILINE))
        starts = sorted({0, *[m.start() for m in matches], len(body)})
        sections: list[dict[str, Any]] = [{'start': a, 'end': b, 'content': body[a:b]} for a, b in pairwise(starts) if b > a]
        if len(sections) == 1:
            sections = []
            cursor = 0
            for paragraph in re.split(r'(\n\s*\n)', body):
                if paragraph:
                    sections.append({'start': cursor, 'end': cursor + len(paragraph), 'content': paragraph})
                    cursor += len(paragraph)
        context = self.reading_context(read_json(self.work / 'research-context.json', {}))
        payload = {'mode': 'evidence_card', 'research_context': context, 'topics': self.config['topics'], 'candidate_id': candidate_id, 'candidate': self.candidate_view(candidate_id, candidate), 'existing_notes': notes, 'verified_library_identity': library_show, 'requested_scope': scope, 'body_path': str(text_path), 'source_url': url, 'total_characters': len(body), 'previous_assessment': candidate.get('previous_assessment'), 'body_sections': [], 'supplied_images': []}
        remaining = self.prompt_limit() - len(json.dumps(payload, ensure_ascii=False)) - 28000
        if remaining <= 0:
            raise CallError('Card context exceeds input transport boundary')
        priority = sorted(sections, key=lambda s: (bool(re.search(r'abstract|introduction|method|approach|experiment|results|limitation|conclusion', s['content'][:200], re.IGNORECASE)), -s['start']), reverse=True)
        selected = []
        for section in priority:
            cost = len(json.dumps(section, ensure_ascii=False))
            if cost <= remaining:
                selected.append(section)
                remaining -= cost
        if not selected:
            raise CallError('No complete source section fits the card input')
        selected.sort(key=lambda s: s['start'])
        payload['body_sections'] = selected
        payload['omitted_ranges'] = [[s['start'], s['end']] for s in sections if s not in selected]
        locations = ['characters ' + str(s['start']) + ':' + str(s['end']) for s in selected]
        payload['body_evidence_refs'] = [{'path': str(text_path), 'url': url, 'location': location} for location in locations]
        for path in images:
            read = candidate['reads'][-1]
            source = next((r['url'] for r in read.get('image_sources', []) if r['path'] == path), url)
            page = _visual_page_number(path)
            payload['supplied_images'].append({'path': path, 'url': source, 'page': page, 'version': candidate['version'], 'location': 'page ' + str(page) if page else 'source image'})
        write_json(text_path.parent / ('card-input-' + uuid.uuid4().hex[:8] + '.json') if text_path.is_relative_to(self.evidence) else self.evidence / ('card-input-' + uuid.uuid4().hex[:8] + '.json'), payload)
        result = self.model('card', payload, images=images)
        if len(result['items']) != 1 or result['items'][0]['candidate_id'] != candidate_id:
            raise ValueError('Card must assess its one supplied candidate')
        item = result['items'][0]
        if candidate.get('source_type') in {'blog', 'web', 'engineering'}:
            item['doi'] = ''  # References in a web body never identify this document.
        allowed = {(r['path'], r['url'], r['location']) for r in payload['body_evidence_refs'] + payload['supplied_images']}
        if any((e['path'], e['url'], e['location']) not in allowed for e in item['evidence']):
            raise ValueError('Card cites a source range outside supplied evidence')
        if not any(e['path'] == str(text_path) for e in item['evidence']):
            raise ValueError('Card needs actually supplied body references')
        if item.get('doi') and item['doi'].lower() != candidate.get('doi', '').lower() and item['doi'].lower() not in body.lower():
            raise ValueError('Card DOI absent from source metadata/body')
        item['read_scope'] = {'body_ranges': [[s['start'], s['end']] for s in selected], 'omitted_ranges': payload['omitted_ranges'], 'images': payload['supplied_images'], 'version': candidate['version']}
        if item['focus'] and item['read_level'] == 'search_summary':
            raise ValueError('Focused card requires actual body assessment')
        self.validate_analysis(result)
        return result

    def validate_analysis(self, analysis: dict) -> None:
        super().validate_analysis(analysis)
        configured = {topic['id'] for topic in self.config['topics']}
        for item in analysis['items']:
            if (item.get('scope_correction') or {}).get('available') == 'unavailable':
                raise ValueError('Assessment lacks accessible same-version body evidence')
            if not set(item['topics']).issubset(configured):
                raise ValueError('Assessment refers to unconfigured topic')
            card = item.get('card')
            if not card:
                continue  # Read-only migration keeps legacy labels distinguishable.
            candidate = self.state['candidates'][item['candidate_id']]
            if any(relation['topic'] not in configured for relation in card['relations']):
                raise ValueError('Card relation has unconfigured topic')
            figure = card['key_figure']
            if figure:
                images = [image for read in candidate['reads'] for image in read.get('images', [])]
                if not figure.get('verified') or figure['path'] not in images or not Path(figure['path']).is_file():
                    raise ValueError('Figure pixels were not actually provided')
                reads = [read for read in candidate['reads'] if figure['path'] in read.get('images', [])]
                urls = {read['url'] for read in reads} | {s['url'] for read in reads for s in read.get('image_sources', []) if s['path'] == figure['path']}
                if figure['url'] not in urls:
                    raise ValueError('Figure source URL does not match supplied image')
                actual_page = _visual_page_number(figure['path'])
                if figure['page'] != actual_page:
                    raise ValueError('Figure page differs from supplied image')
                if not figure['caption'].strip() or not figure['figure'].strip():
                    raise ValueError('Figure requires a qualified caption and figure/page label')

    def remaining_research_seconds(self) -> float:
        return super().remaining_research_seconds() - getattr(self, '_deep_read_reserve_seconds', 0)

    def deep_read(self, key: str, selection_run_id: str) -> None:
        """Read the original saved paper with the exact 12-section prompt."""
        from .daily_research_report import _figure
        candidate = self.state['candidates'][key]
        item = candidate['assessment']
        saved = candidate['deep_read']
        try:
            evidence_paths = {entry['path'] for entry in item.get('evidence', [])}
            read = next((
                read for read in reversed(candidate.get('reads', []))
                if read.get('path') in evidence_paths
                and read.get('version') == candidate['version']
                and Path(read['path']).is_file()
                and Path(read['path']).stat().st_size
                and acquisition_scope(read['url'], Path(read['path']).read_text(encoding='utf-8')) == 'body'
            ), None)
            if not read:
                raise CallError('Deep reading requires saved same-version paper body evidence')
            full_body = Path(read['path']).read_text(encoding='utf-8')
            ref_map = extract_reference_index(full_body)
            max_body_chars = min(165_000, max(60_000, self.prompt_limit() - 45_000))
            body = prepare_deep_read_body(full_body, max_body_chars)

            # Stage 1: Fast full-PDF visual indexing (main body + appendix, no pre-cropping cap)
            pdf_candidate = read.get('pdf_path') or candidate.get('pdf_path')
            if not pdf_candidate or not Path(pdf_candidate).is_file():
                sibling_pdfs = list(Path(read['path']).parent.glob('*.pdf'))
                pdf_candidate = str(sibling_pdfs[0]) if sibling_pdfs else None
            indexed_visuals: list[dict] = []
            if pdf_candidate and Path(pdf_candidate).is_file():
                try:
                    indexed_visuals = index_pdf_visuals(
                        pdf_candidate,
                        include_appendix=True,
                        max_total=40,
                    )
                except Exception:
                    indexed_visuals = []

            images = [path for path in read.get('images', []) if Path(path).is_file()]
            figure, _ = _figure(candidate, item)
            if figure and str(figure) not in images:
                images.append(str(figure))
            supplied_images = []
            for path in images:
                source = next(
                    (source['url'] for entry in candidate['reads']
                     for source in entry.get('image_sources', []) if source['path'] == path),
                    read['url'],
                )
                supplied_images.append({'path': path, 'url': source})
            payload = {
                'candidate_id': key,
                'title': candidate['title'],
                'version': candidate['version'],
                'source_url': read['url'],
                'body_path': read['path'],
                'source_body': body,
                'reference_lookup': {str(k): v for k, v in ref_map.items()},
                'available_visuals': [
                    {k: v[k] for k in ('visual_id', 'kind', 'label', 'page', 'section', 'pdf_caption')}
                    for v in indexed_visuals
                ],
                'supplied_images': supplied_images,
                'research_context': self.reading_context(read_json(self.work / 'research-context.json', {})),
            }
            input_path = self.evidence / 'deep-read-input.json'
            write_json(input_path, payload)
            saved.update(body_path=read['path'], body_characters=len(full_body), supplied_images=supplied_images, input_path=str(input_path))
            self.save()
            result = self.model('deep_read', payload, images=images)
            if result['candidate_id'] != key or not result.get('sections') or not all(str(value).strip() for value in result['sections'].values()):
                raise ValueError('Deep reading must contain all required nonempty sections for its selected paper')
            # Safety-net post-processing: resolve any remaining bare numeric citations [22,23] to real paper names
            cleaned_sections = {
                sec_k: resolve_bare_citations(str(sec_v), ref_map) if ref_map else str(sec_v)
                for sec_k, sec_v in result['sections'].items()
            }
            result['sections'] = cleaned_sections
            if result.get('one_liner') and ref_map:
                result['one_liner'] = resolve_bare_citations(str(result['one_liner']), ref_map)
            # Stage 2: On-demand precision cropping ONLY for the figures/tables chosen by the model!
            planned_visuals = _auto_select_deep_read_visuals(
                indexed_visuals, cleaned_sections, result.get('visuals'), require_existing_path=False
            )
            chosen_visuals: list[dict] = []
            if planned_visuals and pdf_candidate and Path(pdf_candidate).is_file():
                try:
                    cropped_list = crop_selected_visuals(
                        pdf_candidate,
                        self.evidence / 'visuals',
                        indexed_visuals,
                        [v['visual_id'] for v in planned_visuals],
                    )
                    cropped_by_id = {v['visual_id']: v for v in cropped_list}
                    for pv in planned_visuals:
                        if pv['visual_id'] in cropped_by_id:
                            chosen_visuals.append({
                                **cropped_by_id[pv['visual_id']],
                                'placement': pv['placement'],
                                'caption_zh': pv['caption_zh'],
                            })
                except Exception:
                    chosen_visuals = []
            output_path = self.evidence / 'deep-read-result.json'
            write_json(output_path, result)
            saved.update(
                status='completed',
                run_id=selection_run_id,
                sections=cleaned_sections,
                visuals=chosen_visuals,
                result_path=str(output_path),
                completed_at=now(),
            )
            if result.get('one_liner'):
                saved['one_liner'] = result['one_liner']
            if result.get('relevance_level'):
                saved['relevance_level'] = result['relevance_level']
            if result.get('feishu_brief'):
                saved['feishu_brief'] = result['feishu_brief']
                saved['format_version'] = 'q5_v1'
            elif set(result.get('sections') or ()) == {'problem', 'related_work', 'method', 'experiments', 'future_and_limitations', 'summary_and_fit'}:
                saved['format_version'] = 'q6_v1'
                saved.pop('feishu_brief', None)
            saved.pop('error', None)
            self._record_seen(candidate, status='deep_read')
        except (ResearchDeadline, CallError, OSError, ValueError) as exc:
            saved.update(status='pending', error=str(exc))
            raise
        finally:
            self.save()

    def deep_read_selected(self) -> bool:
        from .daily_research_report import completed_deep_read, featured_rows
        rows = featured_rows(self.config, self.state)
        if not self.state.get('deep_read_selection'):
            self.state['deep_read_selection'] = [key for key, _, _ in rows]
        actions = []
        for key, candidate, _ in rows:
            if completed_deep_read(self.state, candidate):
                continue
            candidate['deep_read'] = {
                'status': 'pending', 'run_id': self.state['run_id'],
                'version': candidate['version'],
            }
            actions.append({'candidate_id': key, 'kind': 'deep_read', 'selection_run_id': self.state['run_id']})
        self.checkpoint()
        observer.mark(self, 'deep_read')
        pool = ArticlePool(self, deep_read=True)
        try:
            pool.add(actions)
            pool.drain()
        finally:
            pool.stop()
            for key in self.state['deep_read_selection']:
                candidate = self.state['candidates'].get(key)
                if candidate is not None and not completed_deep_read(self.state, candidate):
                    candidate.setdefault('deep_read', {}).setdefault('error', 'Deep reading did not finish within the current research attempt')
            self.checkpoint()
        return all(completed_deep_read(self.state, self.state['candidates'].get(key, {})) for key in self.state['deep_read_selection'])

    def run_community_research(self) -> None:
        """Run Drive-backed WeChat + AI daily analysis independently before heavy paper research."""
        if self.config.get('personal_digest_ssh_host'):
            return
        personal_sources = [s for s in self.config.get('source_adapters', []) if s.get('kind') == 'personal_digest' and s.get('enabled', True)]
        if not personal_sources:
            return
        from .daily_research_community import analyze, input_entries
        folder = self._drive_inputs_dir()
        revisions = self.ledger.setdefault('community_revisions', {})
        observer.mark(self, 'community_sources')
        try:
            profiles = self.profiles()
            if not self.state.get('personal_digests'):
                # Project staged Drive inputs so coverage metadata & paper leads are recorded early.
                pool = ArticlePool(self)
                try:
                    self.acquisition(pool, None, profiles, personal_only=True)
                finally:
                    pool.stop()
            entries = []
            for digest in self.state.get('personal_digests', {}).values():
                if digest.get('origin') != 'google_drive':
                    continue
                entries.extend(input_entries(folder, digest['mode'], self.state['date'], revisions.get(digest['mode'])))
            if not entries:
                return
            titles = self.ledger.get('reported_community_titles', [])
            items = analyze(self, entries, profiles, titles)
        except (CallError, OSError, ValueError, KeyError) as exc:
            self.state['errors'].append('Community research: ' + str(exc))
            self.save()
            return
        self.state.setdefault('community_results', []).extend(items)
        self.ledger['reported_community_titles'] = list(dict.fromkeys(titles + [item['title'] for item in items]))[-100:]
        for entry in entries:
            source = entry['source']
            revisions.setdefault(source['mode'], {})[source['date']] = entry['staged_revision']
        self.checkpoint()

    def run_community_lane(self) -> None:
        """Dedicated CPU-only WeChat + AI daily lane: no GPU, no paper discovery, clean late-arrival supplement support."""
        from .daily_research_community import analyze, input_entries, project
        observer.mark(self, 'community_sources')
        self.state['research_status'] = 'running'
        personal_sources = [s for s in self.config.get('source_adapters', []) if s.get('kind') == 'personal_digest' and s.get('enabled', True)]
        folder = self._drive_inputs_dir()
        revisions = self.ledger.setdefault('community_revisions', {})
        profiles = self.profiles()
        digests = self.state.setdefault('personal_digests', {})
        all_leads = self.state.setdefault('community_paper_leads', [])
        seen_lead_keys = {(item.get('arxiv_id'), item.get('source'), item.get('date')) for item in all_leads}
        new_entries: list[dict] = []
        new_leads: list[dict] = []
        newly_arrived_modes: list[str] = []
        today = self.state['date']

        for source in personal_sources:
            sid = source['id']
            mode = source['mode']
            progress = self.ledger['sources'].setdefault(sid, {'status': 'pending'})
            try:
                proj = project(folder, mode, today, progress)
                reports = proj.get('reports') or []
                latest = proj.get('latest') or {}
                paper_ids = sorted({pid for rep in reports for pid in rep.get('paper_ids', [])})
                proj.update(status='available', paper_count=len(paper_ids), metadata_pending=0)
                digests[sid] = proj
                progress.update(
                    status='snapshot',
                    last_snapshot_date=today,
                    last_digest_date=max(progress.get('last_digest_date', ''), latest.get('date', '')),
                    last_digest_meta=latest,
                    last_success=now(),
                )
                drive_revs = progress.setdefault('drive_revisions', {})
                for rep in reports:
                    drive_revs[rep['date']] = rep['drive_revision']
                    for pid in rep.get('paper_ids', []):
                        lead_key = (pid, mode, rep['date'])
                        if lead_key not in seen_lead_keys:
                            lead = {
                                'arxiv_id': pid,
                                'url': f'https://arxiv.org/abs/{pid}',
                                'source': mode,
                                'source_label': 'Dive into GenAI 群聊' if mode == 'wechat' else '个人 AI 日报',
                                'date': rep['date'],
                            }
                            all_leads.append(lead)
                            new_leads.append(lead)
                            seen_lead_keys.add(lead_key)
                self.state['errors'] = [e for e in self.state['errors'] if not e.startswith('Acquisition ' + sid + ':')]
                unconsumed = input_entries(folder, mode, today, revisions.get(mode))
                if unconsumed:
                    new_entries.extend(unconsumed)
                    if mode not in newly_arrived_modes:
                        newly_arrived_modes.append(mode)
            except (OSError, ValueError, KeyError) as exc:
                digests[sid] = {
                    'mode': mode,
                    'status': 'unavailable',
                    'latest': progress.get('last_digest_meta', {}),
                    'reports': [],
                    'paper_count': 0,
                }
                progress.update(status='unavailable', error=str(exc), failed_at=now())

        arrived_today = [
            s['id'] for s in personal_sources
            if digests.get(s['id'], {}).get('status') == 'available'
            and (digests.get(s['id'], {}).get('latest') or {}).get('date') == today
        ]
        missing_today = [s['id'] for s in personal_sources if s['id'] not in arrived_today]

        if not new_entries and not arrived_today and not self.state.get('community_results'):
            self.state['community_input_status'] = 'waiting_inputs'
            self.state['research_status'] = 'partial'
            self.state['analysis'] = {'items': [], 'mode': 'community'}
            self.state['stop_reason'] = '今日群聊与 AI 日报均未到达，等待上游同步后补跑，不发送空日报。'
            observer.close(self, self.state['stop_reason'])
            self.checkpoint()
            return

        new_items: list[dict] = []
        if new_entries:
            try:
                titles = self.ledger.get('reported_community_titles', [])
                new_items = analyze(self, new_entries, profiles, titles)
                self.state.setdefault('community_results', []).extend(new_items)
                self.ledger['reported_community_titles'] = list(dict.fromkeys(titles + [item['title'] for item in new_items]))[-100:]
                for entry in new_entries:
                    src = entry['source']
                    revisions.setdefault(src['mode'], {})[src['date']] = entry['staged_revision']
                self.state['errors'] = [e for e in self.state['errors'] if not e.startswith('Community research:')]
            except (CallError, OSError, ValueError, KeyError) as exc:
                self.state['errors'].append('Community research: ' + str(exc))
                self.state['community_input_status'] = 'partial_inputs' if arrived_today else 'waiting_inputs'
                self.state['research_status'] = 'partial'
                self.state['analysis'] = {'items': [], 'mode': 'community'}
                self.state['stop_reason'] = '资讯联合分析失败，已保留现场以便重跑。'
                observer.close(self, self.state['stop_reason'])
                self.checkpoint()
                return

        if self.state.get('notification_status') == 'sent' and (new_entries or newly_arrived_modes):
            sig_parts = sorted(f"{e['source']['mode']}:{e['source']['date']}:{e['staged_revision']}" for e in new_entries)
            fingerprint = hashlib.sha1('|'.join(sig_parts or newly_arrived_modes).encode('utf-8')).hexdigest()[:10]
            self.state['pending_supplement'] = {
                'revision': 'supplement-' + fingerprint,
                'sources': newly_arrived_modes,
                'items': new_items,
                'paper_leads': new_leads,
            }

        self.state['community_input_status'] = 'complete_inputs' if not missing_today else 'partial_inputs'
        self.state['analysis'] = {'items': [], 'mode': 'community'}
        if not missing_today and not self.state.get('errors'):
            self.state['research_status'] = 'completed'
            self.state['stop_reason'] = '群聊与 AI 日报均已到达并完成联合分析。'
        else:
            self.state['research_status'] = 'partial'
            label_map = {'dive-into-genai': '群聊日报', 'personal-ai-daily': 'AI 日报'}
            missing_labels = '、'.join(label_map.get(m, m) for m in missing_today) or '待核查'
            self.state['stop_reason'] = f'已分析到达来源（缺失：{missing_labels}），后续补齐后可重跑追加补充版。'
        observer.close(self, self.state['stop_reason'])
        self.checkpoint()

    def research(self) -> None:
        if self._pipeline_mode() == 'community':
            self.run_community_lane()
            return
        if self._pipeline_mode() != 'papers':
            # Legacy combined mode: process community news first with isolated error handling.
            self.run_community_research()
        self._ranking = None
        try:
            super().research()
        finally:
            if self._ranking is not None:
                try:
                    self._ranking.close_gpu_worker()
                except (CallError, OSError, ValueError, KeyError) as exc:
                    self.state['errors'].append('Ranking GPU release: ' + str(exc))
                    self.save()

    def research_until_converged(self) -> None:
        cap = self.config.get('notification', {}).get('max_cards')
        deep_mode = isinstance(cap, int) and cap > 0
        self._deep_read_reserve_seconds = 60 * self.config.get('notification', {}).get('deep_read_reserve_minutes', 0) if deep_mode else 0
        cutoff = False
        try:
            remaining = self.remaining_research_seconds()
            if remaining <= 0:
                raise ResearchDeadline('Discovery time reserved for deep reading')
            if self.research_active:
                signal.setitimer(signal.ITIMER_REAL, remaining)
            self.discover()
        except ResearchDeadline:
            if not self._deep_read_reserve_seconds:
                raise
            cutoff = True
        finally:
            self._deep_read_reserve_seconds = 0
        remaining = self.remaining_research_seconds()
        if remaining <= 0:
            raise ResearchDeadline('Research deadline reached')
        if self.research_active:
            signal.setitimer(signal.ITIMER_REAL, remaining)
        self.collect_analysis()
        deep_complete = self.deep_read_selected() if deep_mode else True
        active_backlog = {k: v for k, v in self.ledger['backlog'].items() if self._backlog_enabled() or k in self.state['candidates']}
        pending = any(v['status'] != 'done' for v in active_backlog.values()) or bool(self.state.get('ranking_pending')) or any(v.get('pending_paper_ids') for v in self.ledger['sources'].values())
        active_source_ids = {s['id'] for s in self.config.get('source_adapters', []) if s.get('enabled', True) and (self._is_backfill() or not s.get('backfill_only'))}
        failures = any(v.get('status') == 'failed' for sid, v in self.ledger['sources'].items() if not active_source_ids or sid in active_source_ids)
        complete_week = True if not self._weekly_enabled() else all(week.get('completed', not week.get('plan')) for week in self.ledger['weeks'].values())
        self.state['research_status'] = 'partial' if cutoff or pending or failures or not complete_week or not deep_complete else 'completed'
        self.state['stop_reason'] = '已进入预留深读时间，未完成发现和阅读保留待办。' if cutoff else '配置来源批次与有限周查询已遍历；阅读待办、快照缺口分别保存。'
        if not deep_complete:
            self.state['stop_reason'] += ' 部分精选深读未完成，保留证据与失败记录。'
        observer.close(self, self.state['stop_reason'])
        self.checkpoint()

    def discover(self) -> None:
        observer.mark(self, 'acquisition')
        self.context()
        backlog_enabled = self._backlog_enabled()
        if backlog_enabled:
            for key, candidate in self.ledger["candidates"].items():
                self.state["candidates"].setdefault(key, candidate)
            self.carry_pending()
        self.history()
        if backlog_enabled:
            for key, entry in self.ledger['backlog'].items():
                if entry.get('status') != 'done' and key not in self.state['candidates'] and entry.get('candidate'):
                    self.state['candidates'][key] = entry['candidate']
        for candidate in self.state['candidates'].values():
            self.apply_history(candidate)
        self.state['research_status'] = 'running'
        profiles = self.profiles()
        try:
            ranker = Ranking(self, keep_gpu_for_run=True)
            self._ranking = ranker
            self.state['errors'] = [error for error in self.state['errors'] if not error.startswith('Ranking configuration unavailable:')]
        except (OSError, ValueError, KeyError, CallError) as exc:
            ranker = None
            self.state['errors'].append('Ranking configuration unavailable: ' + str(exc))
        pool = ArticlePool(self)
        try:
            if not self.state.get('personal_digests'):
                self.acquisition(pool, ranker, profiles, personal_only=True)
            for key, candidate in self.state['candidates'].items():
                actions = candidate.get('pending_reads') or ([candidate['pending_read']] if candidate.get('pending_read') else [])
                if candidate.get('history_status') != 'already_reported' and (actions or (backlog_enabled and key in self.ledger['backlog'])):
                    if actions and self.ledger['backlog'].get(key, {}).get('status') != 'blocked':
                        for action in actions:
                            self.queue_read(key, pool, action)
                    else:
                        self.queue_read(key, pool)
            self.acquisition(pool, ranker, profiles)
            self.judge_pending(pool, ranker, profiles)
            if self._weekly_enabled():
                while self.explore(pool, ranker, profiles):
                    self.judge_pending(pool, ranker, profiles)
                    pool.poll()
            while self.state.get('ranking_pending') and ranker:
                previous = list(self.state['ranking_pending'])
                self.judge_pending(pool, ranker, profiles)
                if self.state.get('ranking_pending') == previous:
                    break
            observer.mark(self, 'reading')
            pool.drain()
        finally:
            pool.stop()
    def correct_saved_scopes(self) -> None:
        """Recover saved wrapper claims locally; preserve ingestion/publication receipts."""
        for key, candidate in self.state['candidates'].items():
            if not candidate.get('assessment'):
                continue
            corrected = correct_assessment_scope(candidate, candidate['assessment'])
            candidate['assessment'] = corrected
            candidate['read_level'] = corrected['read_level']
            for read in candidate.get('reads', []):
                if read.get('assessment'):
                    read['assessment'] = correct_assessment_scope(candidate, read['assessment'])
            if corrected.get('scope_correction'):
                if candidate.get('history_status') == 'already_reported':
                    candidate['history_status'] = 'continuation'
                self.ledger['backlog'].setdefault(key, {}).update(status='blocked', candidate=candidate, version=candidate.get('version', ''), reason=corrected['scope_correction']['reason'])
                self.ledger['backlog'][key].pop('retry_after', None)
        if self.state.get('analysis'):
            self.state['analysis']['items'] = [correct_assessment_scope(self.state['candidates'][item['candidate_id']], item) for item in self.state['analysis']['items']]

    def finalize_research(self, reason: str) -> None:
        self.correct_saved_scopes()
        super().finalize_research(reason)

    def collect_analysis(self) -> None:
        self.correct_saved_scopes()
        items = []
        for key, candidate in self.state['candidates'].items():
            if not candidate.get('assessment') or candidate.get('history_status') == 'already_reported':
                continue
            item = {**candidate['assessment'], 'candidate_id': key}
            try:
                self.validate_analysis({'items': [item]})
                identity(candidate)
            except (ValueError, OSError, KeyError) as exc:
                error = '收口未采用未充分核验的评估 ' + key + ': ' + str(exc)
                if error not in self.state['errors']:
                    self.state['errors'].append(error)
                self.ledger['backlog'].setdefault(key, {}).update(status='pending', candidate=candidate, version=candidate.get('version', ''), reason=str(exc))
                self.ledger['backlog'][key].pop('retry_after', None)
                continue
            items.append(item)
        self.store_analysis({'overview': '逐篇材料依据实际正文与图像生成；仅摘要判断单列，跨主题关系放在文末。', 'items': items})

    def watermarks(self) -> None:
        ingest = self.state.get('ingest') or {}
        for item in (self.state.get('analysis') or {}).get('items', []):
            key = item.get('candidate_id')
            candidate = self.state['candidates'].get(key) if key else None
            if candidate is not None:
                self._record_seen(
                    candidate,
                    status='reported',
                    reported_date=self.state['date'],
                    ingested_uuid=(ingest.get(key) or {}).get('id'),
                )
        self.checkpoint()

    def render(self) -> str:
        from .daily_research_report import render_markdown
        events = read_json(Path(self.config['v2_state_dir']) / 'feedback.json', {'events': []})['events']
        superseded = {event.get('supersedes') for event in events}
        for candidate in self.state['candidates'].values():
            applicable = [event for event in events if event['request_id'] not in superseded and event['work_id'] == identity(candidate)[0]]
            evaluation = [event['kind'] for event in applicable if event['kind'] != 'read']
            candidate['user_feedback'] = {'read': any(event['kind'] == 'read' for event in applicable), 'evaluation': evaluation[-1] if evaluation else None}
        return render_markdown(self.config, self.state)

    def report(self) -> None:
        from .daily_research_report import write_bundle, write_paper_reports
        if self.config.get('split_paper_reports') and self._pipeline_mode() != 'community':
            agg_path = Path(self.state.get('report_path') or (Path(self.config['report_dir']) / (self.state['date'] + '.md')))
            write_paper_reports(self.config, self.state, agg_path)
            self.save()
        super().report()
        self.state['report_bundle'] = write_bundle(self.config, self.state, Path(self.state['report_path']))
        self.save()

    def ingest(self) -> None:
        if self._pipeline_mode() == 'community':
            return
        super().ingest()

    def notify(self) -> None:
        from .daily_research_publication import publish
        if self._pipeline_mode() == 'community':
            if self.state.get('community_input_status') == 'waiting_inputs' and self.state.get('notification_status') != 'sent':
                self.state['notification_status'] = 'waiting_inputs'
                self.save()
                return
            sup = self.state.get('pending_supplement')
            if sup and self.state.get('notification_status') == 'sent':
                rev = sup['revision']
                publish(self, revision=rev, edition_label='（补充版）', supplement_only=True)
                ed = (self.state.get('publication_revisions') or {}).get(rev) or {}
                if ed.get('status') == 'sent':
                    self.state.pop('pending_supplement', None)
                    self.save()
                return
        publish(self)
