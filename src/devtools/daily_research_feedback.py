"""Durable user feedback and evidence-labelled, leakage-checked replay."""
from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path

from .daily_research_digest import (
    Runner,
    identity,
    initial_state,
    lock,
    now,
    read_json,
    write_json,
)


def feedback(config: dict, payload: dict) -> dict:
    if config.get('pipeline_version') != 2:
        raise ValueError('Feedback requires an explicit v2 instance config')
    request = payload.get('request_id')
    if not isinstance(request, str) or not request.strip() or payload.get('kind') not in {'useful', 'not_useful', 'read'}:
        raise ValueError('Feedback requires request_id and kind useful/not_useful/read')
    if payload.get('topic') and payload['topic'] not in {t['id'] for t in config['topics']}:
        raise ValueError('Unknown feedback topic')
    known = {}
    for folder in [config['report_dir'], *config.get('history_report_dirs', [])]:
        for path in (Path(folder) / '.runs').glob('*/state.json'):
            state = read_json(path)
            for key, candidate in state.get('candidates', {}).items():
                work_id, _ = identity(candidate)
                known[work_id] = candidate
                if key == payload.get('candidate_id') and (not payload.get('run_id') or payload['run_id'] == state['run_id']):
                    payload = {**payload, 'work_id': work_id}
    work_id = str(payload.get('work_id') or '')
    if work_id not in known:
        raise ValueError('Feedback must resolve to a previously discovered work_id/candidate_id')
    content = {key: payload.get(key) for key in ('request_id', 'work_id', 'kind', 'topic', 'reason', 'supersedes')}
    path = Path(config['v2_state_dir']) / 'feedback.json'
    with lock(path.with_suffix('.lock')):
        data = read_json(path, {'events': []})
        prior = next((event for event in data['events'] if event['request_id'] == request), None)
        if prior:
            if any(prior.get(key) != value for key, value in content.items()):
                raise ValueError('Feedback request_id conflicts with saved content')
            return {**prior, 'idempotent': True}
        if content['supersedes'] and not any(event['request_id'] == content['supersedes'] and event['work_id'] == work_id for event in data['events']):
            raise ValueError('Correction supersedes an unknown/different work feedback')
        event = {**content, 'date': now(), 'title': known[work_id].get('title', ''), 'instance_id': config['instance_id']}
        data['events'].append(event)
        write_json(path, data)
        return {**event, 'idempotent': False, 'path': str(path), 'read_is_negative_feedback': False}


def replay(config: dict, corpus: dict, *, online: bool = False, judgments: bool = False) -> dict:
    profile = corpus['profile']
    date.fromisoformat(corpus['date'])
    if profile['available_at'][:10] > corpus['date']:
        raise ValueError('Profile postdates replay availability boundary')
    candidates = corpus['candidates']
    if len({c['candidate_id'] for c in candidates}) != len(candidates):
        raise ValueError('Replay candidates must have unique identities')
    seeds = set(profile.get('seed_ids', []))
    for row in candidates:
        if row['candidate_id'] in seeds or row['candidate_id'].split('@')[0] in seeds:
            raise ValueError('Test candidate included in its own profile seed set')
        if row['available_at'][:10] > corpus['date']:
            raise ValueError('Candidate postdates frozen replay boundary')
    measured = [dict(row) for row in candidates]
    calls = []
    if online or judgments:
        from .daily_research_ranking import Ranking
        root = Path(config['evidence_dir']) / 'replay' / (corpus.get('split', 'sample') + '-' + corpus['date'] + '-' + uuid.uuid4().hex[:10])
        root.mkdir(parents=True)
        temporary = str(root)
        local = {**config, 'report_dir': temporary + '/reports', 'evidence_dir': temporary + '/evidence', 'log_dir': temporary + '/logs', 'v2_state_dir': temporary + '/cache', 'lock_dir': temporary + '/locks', 'notification': {'enabled': False}, 'weekly_queries': []}
        state = initial_state(local, corpus['date'])
        runner = Runner(local, state)
        runner.snapshot_attempt(capture_context=False)
        runner.research_active = True
        ranker = Ranking(runner) if online else None
        profiles = [{'id': profile['id'], 'text': profile['text'], 'revision': profile['revision']}]
        batch = int(config.get('abstract_batch_size', 24))
        for offset in range(0, len(measured), batch):
            rows = measured[offset:offset + batch]
            keys = [row['candidate_id'] for row in rows]
            runner.state['candidates'] = {r['candidate_id']: {'title': r['title'], 'summary': r['summary']} for r in rows}
            if ranker:
                ranker.rank(keys, profiles)
                for row in rows:
                    value = runner.state['candidates'][row['candidate_id']]['ranking'][profile['id']]
                    row.update(similarity=value['similarity'], rerank=value['rerank'])
            if judgments:
                result = runner.model('abstract', {'profiles': profiles, 'user_adjustments': [], 'candidates': [{'candidate_id': r['candidate_id'], 'title': r['title'], 'abstract': r['summary']} for r in rows]})
                if len(result['items']) != len(keys) or {r['candidate_id'] for r in result['items']} != set(keys):
                    raise ValueError('Replay abstract output must cover every row')
                for judgment in result['items']:
                    row = next(r for r in rows if r['candidate_id'] == judgment['candidate_id'])
                    row.update(abstract_selected=judgment['decision'] == 'read', abstract_reason=judgment['reason'])
        calls = runner.state.get('service_calls', []) + runner.state.get('model_calls', [])
    for field in ('similarity', 'rerank'):
        ranked = sorted([row for row in measured if row.get(field) is not None], key=lambda row: row[field], reverse=True)
        for position, row in enumerate(ranked, 1):
            row[field + '_position'] = position
    positive = [r for r in measured if r.get('known_positive')]
    metrics = {}
    for stage, field in [('source', 'source_available'), ('vector', 'similarity'), ('rerank', 'rerank'), ('abstract', 'abstract_selected'), ('card', 'card_valid')]:
        observed = [r for r in measured if r.get(field) is not None]
        def keep(row, field=field, stage=stage):
            return bool(row[field]) if stage in {'source', 'abstract', 'card'} else True
        known = [r for r in positive if r.get(field) is not None]
        retained = [r for r in observed if keep(r)]
        misses = [{'candidate_id': r['candidate_id'], 'title': r['title'], 'reason': r.get('abstract_reason') or ('source/evidence unavailable' if stage in {'source', 'card'} else 'recorded decision excluded')} for r in known if not keep(r)]
        metrics[stage] = {'observed': len(observed), 'unmeasured': len(measured) - len(observed), 'retained': len(retained), 'retention_rate': len(retained) / len(observed) if observed else None, 'known_positive_observed': len(known), 'recall': (len(known) - len(misses)) / len(known) if known else None, 'misses': misses}
    labeled = [r for r in measured if isinstance(r.get('human_label'), bool) and r.get('abstract_selected') is True]
    cross = [r for r in measured if r.get('cross_domain')]
    result = {'date': corpus['date'], 'basis': corpus['basis'], 'split': corpus.get('split'), 'profile_revision': profile['revision'], 'candidate_count': len(measured), 'known_positive_count': len(positive), 'stages': metrics, 'precision': sum(r['human_label'] for r in labeled) / len(labeled) if labeled else None, 'precision_basis': 'explicit human labels' if labeled else 'unavailable; unlabeled distractors are not negatives', 'cross_domain': [{'candidate_id': r['candidate_id'], 'abstract_selected': r.get('abstract_selected'), 'reason': r.get('abstract_reason')} for r in cross], 'threshold_policy': 'provisional: vector/rerank order every available candidate; no calibrated hard cutoff', 'calls': calls, 'candidates': measured}
    result['rank_recall_at'] = {field: {str(n): {'recall': sum(r.get(field + '_position', float('inf')) <= n for r in positive if r.get(field) is not None) / sum(r.get(field) is not None for r in positive) if any(r.get(field) is not None for r in positive) else None, 'misses': [r['candidate_id'] for r in positive if r.get(field) is not None and r.get(field + '_position', float('inf')) > n]} for n in (10, 25, 50)} for field in ('similarity', 'rerank')}
    if online or judgments:
        result['execution_path'] = str(root)
    destination = Path(config['evidence_dir']) / 'replay' / (corpus.get('split', 'sample') + '-' + corpus['date'] + '.json')
    write_json(destination, result)
    result['result_path'] = str(destination)
    return result
