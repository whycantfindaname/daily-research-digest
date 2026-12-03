"""Isolated v2 integration: page persistence, independent ledgers and receipts."""
import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from devtools import daily_research_digest as d
from devtools import daily_research_publication as pub
from devtools import daily_research_v2 as v2
from devtools.daily_research_feedback import feedback, replay
from devtools.daily_research_ranking import Ranking, cosine
from devtools.daily_research_sources import arxiv_atom, source_page


@pytest.fixture
def runner(tmp_path):
    config = d.load_config(d.ROOT / 'configs/materials/daily_research_digest.example.json')
    for key, suffix in [('report_dir', 'reports'), ('evidence_dir', 'evidence'), ('log_dir', 'logs'), ('lock_dir', 'locks'), ('v2_state_dir', 'v2')]:
        config[key] = str(tmp_path / suffix)
    config.update(context_files=[], history_report_dirs=[], topics=[{'id': 'ocean', 'name': '海洋生态', 'description': '珊瑚恢复与可迁移的时序观测方法', 'seed_ids': []}], source_adapters=[], sources=[], weekly_queries=[], article_workers=2, abstract_batch_size=2, daily_strict_recency=False, load_historical_backlog=True, weekly_exploration_enabled=True, persistent_seen_dedup=False, pipeline_mode=None, ranking_global_pool=False)
    config['notification'] = {'enabled': False, 'identity': 'bot', 'receive_id': 'ou_test'}
    config['scholaraio_config'] = str(tmp_path / 'library/config.yaml')
    state = d.initial_state(config, '2026-10-10')
    r = v2.V2Runner(config, state)
    r.context()
    return r


def row(n=1, **extra):
    return {'url': f'https://arxiv.org/abs/2610.1000{n}v1', 'title': f'Paper {n}', 'summary': 'Coral study abstract', 'source_type': 'paper', **extra}


def add(runner, n=1):
    path = runner.evidence / 'page.json'
    d.write_json(path, {'rows': [row(n)]})
    return runner.add_candidates([row(n)], 'feed', path)[0]


def assessed(runner, key):
    candidate = runner.state['candidates'][key]
    folder = runner.evidence / 'body'
    folder.mkdir(exist_ok=True)
    path = folder / (key.replace('/', '_') + '.md')
    path.write_text('Verified body and method experiment conditions')
    item = runner.summary_assessment(key, {'topics': ['ocean'], 'decision': 'read', 'reason': 'Study problem'})
    item.update(read_level='key_body', focus=True, evidence=[{'path': str(path), 'url': candidate['url'], 'location': 'characters 0:20'}], card={'tldr': 'Coral recovery experiment', 'problem': 'A problem', 'prior_gap': 'A gap', 'intuition': 'Idea', 'method': ['A method'], 'takeaways': ['A takeaway'], 'experiments': [{'question': 'Q', 'setup': 'Dataset and control', 'result': 'Conditioned result'}], 'limitations': ['Limit'], 'key_figure': None, 'relations': [{'topic': 'ocean', 'reason': 'Study ecosystem', 'action': '浏览'}]})
    candidate.update(assessment=item, reads=[{'path': str(path), 'url': candidate['url'], 'images': [], 'version': candidate['version'], 'assessment': item}], pending_reads=[])
    return item


def test_blog_reference_is_separate_identity():
    ident, version = d.identity({'url': 'https://blog.example/article', 'source_type': 'blog', 'arxiv_id': '2610.10001', 'doi': '10.123/a'})
    assert (ident, version) == ('url:https://blog.example/article', '')


def test_arxiv_version_dates_are_distinct():
    raw = '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:o="http://a9.com/-/spec/opensearch/1.1/"><o:totalResults>1</o:totalResults><entry><id>http://arxiv.org/abs/2610.10270v2</id><title>A Paper</title><published>2026-10-07T15:40:02Z</published><updated>2026-10-08T06:19:12Z</updated><summary>A</summary></entry></feed>'
    rows, total = arxiv_atom(raw)
    assert total == 1
    assert rows[0]['version'] == '2610.10270v2'
    assert rows[0]['published_at'] != rows[0]['updated_at']
    page = source_page({'kind': 'arxiv_submissions', 'categories': ['cs.CV'], 'page_size': 2}, {'window_start': '2026-10-07'}, '2026-10-09', lambda url: raw)
    assert page['done'] and not page['snapshot']
    assert 'replacement catch-up is NOT proven' in page['semantics']


def test_crossref_terminal_and_repeat_cursor_new_entries():
    payload = {'status': 'ok', 'message': {'items': [{'DOI': '10.1/new', 'title': ['New']}], 'next-cursor': 'same'}}
    source = {'kind': 'crossref', 'issn': '12345678', 'page_size': 2}
    page = source_page(source, {'window_start': '2026-10-01', 'cursor': 'same', 'last_page_ids': ['10.1/old']}, '2026-10-10', lambda url: json.dumps(payload))
    assert page['done']  # short page is terminal even if cursor exists
    source['page_size'] = 1
    assert not source_page(source, {'window_start': '2026-10-01', 'cursor': 'same', 'last_page_ids': ['10.1/old']}, '2026-10-10', lambda url: json.dumps(payload))['done']
    payload['message'].pop('next-cursor')
    assert source_page(source, {'window_start': '2026-10-01'}, '2026-10-10', lambda url: json.dumps(payload))['done']


def test_page_success_survives_downstream_failure(runner, monkeypatch):
    runner.config['source_adapters'] = [{'id': 'a', 'kind': 'rss'}, {'id': 'b', 'kind': 'rss'}]
    pool = Mock()
    def fetch(source, progress, end, get):
        if source['id'] == 'b':
            raise OSError('Unavailable B')
        return {'rows': [row()], 'raw': 'raw', 'url': 'https://feed.example', 'done': True, 'next': {}, 'semantics': 'snapshot', 'snapshot': True, 'fetched_at': d.now()}
    monkeypatch.setattr(v2, 'source_page', fetch)
    runner.judge_pending = Mock()
    runner.acquisition(pool, None, [])
    ledger = d.read_json(runner.ledger_path)
    assert ledger['sources']['a']['status'] == 'snapshot'
    assert ledger['sources']['b']['status'] == 'failed'
    assert len(ledger['candidates']) == 1
    assert Path(ledger['sources']['a']['last_page_path']).exists()


def test_changed_arxiv_total_restarts_only_current_window(runner, monkeypatch):
    runner.config['source_adapters'] = [{'id': 'a', 'kind': 'arxiv_submissions'}]
    runner.ledger['sources']['a'] = {'window_start': '2026-10-01', 'window_end': '2026-10-10', 'offset': 24, 'total': 100}
    key = add(runner)
    monkeypatch.setattr(v2, 'source_page', Mock(side_effect=ValueError('arXiv totalResults changed during paging; restart the saved interval')))
    runner.acquisition(Mock(), None, [])
    progress = runner.ledger['sources']['a']
    assert 'offset' not in progress and 'total' not in progress
    assert progress['window_start'] == '2026-10-01'
    assert key in runner.state['candidates']


def test_weekly_success_is_independent_of_reading(runner):
    runner.config['weekly_queries'] = [{'id': 'neighbors', 'query': 'coral temporal reasoning', 'topics': ['ocean']}]
    runner.ledger['weeks'][runner.state['weekly_due']]['plan'] = runner.config['weekly_queries']
    runner.call = Mock(return_value=json.dumps({'results': [row()]}))
    runner.explore(Mock(), None, [])
    key = next(iter(runner.state['candidates']))
    runner.ledger['backlog'][key] = {'status': 'blocked', 'reason': '404'}
    runner.checkpoint()
    assert d.initial_state(runner.config, '2026-10-11')['weekly']  # new Sunday cycle
    new = d.initial_state(runner.config, '2026-10-10')
    assert not new['weekly']
    resumed = v2.V2Runner(runner.config, new)
    resumed.call = Mock(side_effect=AssertionError('Already completed weekly query'))
    resumed.explore(Mock(), None, [])
    assert resumed.ledger['weeks'][new['weekly_due']]['completed']


def test_round_robin_sources_and_weekly(runner, monkeypatch):
    runner.config['source_adapters'] = [{'id': 'a', 'kind': 'arxiv_submissions'}, {'id': 'b', 'kind': 'rss'}]
    seen = []
    def fetch(source, progress, end, get):
        sid = source['id']
        seen.append(sid)
        offset = progress.get('offset', 0)
        return {'rows': [], 'raw': '', 'url': 'https://feed.example', 'done': sid == 'b' or offset == 2, 'next': {'offset': offset + 1}, 'semantics': 'window', 'snapshot': sid == 'b', 'fetched_at': d.now()}
    monkeypatch.setattr(v2, 'source_page', fetch)
    runner.judge_pending = Mock()
    runner.explore = Mock(side_effect=lambda *args: seen.append('weekly'))
    runner.acquisition(Mock(), None, [])
    assert seen == ['weekly', 'a', 'b', 'weekly', 'a', 'weekly', 'a']


def test_same_day_read_only_history_dedup(runner, tmp_path):
    old_dir = tmp_path / 'production'
    candidate = {**row(), 'identity': 'arxiv:2610.10001', 'version': '2610.10001v1', 'reads': [], 'sources': [], 'channels': [], 'topics': []}
    key = candidate['identity'] + '@' + candidate['version']
    path = old_dir / '.runs/2026-10-10/state.json'
    old = {'date': '2026-10-10', 'run_id': '2026-10-10-old', 'candidates': {key: candidate}, 'analysis': {'items': [{'candidate_id': key, 'curated': False}]}, 'report_status': 'written', 'notification_status': 'sent', 'message_id': 'om_old'}
    d.write_json(path, old)
    original = path.read_bytes()
    runner.config['history_report_dirs'] = [str(old_dir)]
    runner.apply_history(candidate)
    assert candidate['history_status'] == 'already_reported'
    assert path.read_bytes() == original
    runner.state.update(notification_status='sent', message_id='om_old')
    runner.call = Mock(side_effect=AssertionError('Never resend imported notification'))
    runner.notify()
    assert runner.state['message_id'] == 'om_old'


def test_embedding_cache_space_isolated_and_bad_dimension_rejected(runner, tmp_path):
    reference = tmp_path / 'credentials.json'
    d.write_json(reference, {'INTENT_EMBEDDING_API_KEY': 'test-secret', 'INTENT_EMBEDDING_API_URL': 'https://vector.test/v1/embeddings', 'INTENT_EMBEDDING_MODEL': 'model-a'})
    runner.config['ranking'] = {'credential_config': str(reference), 'embedding_model': 'model-a', 'dimensions': 2, 'reranking_model': 'rank', 'embedding_batch_size': 2}
    ranking = Ranking(runner)
    ranking.post = Mock(return_value={'data': [{'index': 0, 'embedding': [1, 0]}]})
    assert ranking.vectors(['text']) == [[1, 0]]
    assert ranking.vectors(['text']) == [[1, 0]]
    assert ranking.post.call_count == 1
    runner.config['ranking']['embedding_model'] = 'model-b'
    changed = Ranking(runner)
    assert changed.cache != ranking.cache
    changed.post = Mock(return_value={'data': [{'index': 0, 'embedding': [1]}]})
    with pytest.raises(d.CallError, match='dimension'):
        changed.vectors(['text'])
    assert 'test-secret' not in runner.path.read_text()
    with pytest.raises(ValueError, match='different dimensions'):
        cosine([1], [1, 0])


def test_card_cannot_claim_unprovided_image(runner, tmp_path):
    key = add(runner)
    item = assessed(runner, key)
    image = tmp_path / 'not-supplied.png'
    image.write_bytes(b'pixels')
    item['card']['key_figure'] = {'path': str(image), 'url': 'https://source.test/image.png', 'figure': 'Fig 1', 'page': 1, 'caption': 'Caption', 'verified': True}
    with pytest.raises(ValueError, match='pixels'):
        runner.validate_analysis({'items': [item]})


def test_feedback_read_is_independent_and_corrections_idempotent(runner):
    key = add(runner)
    runner.save()
    work = runner.state['candidates'][key]['identity']
    first = feedback(runner.config, {'request_id': 'one', 'work_id': work, 'kind': 'useful'})
    assert not first['idempotent']
    feedback(runner.config, {'request_id': 'read', 'work_id': work, 'kind': 'read'})
    assert 'useful' in runner.profiles()[0]['text']
    correction = {'request_id': 'two', 'work_id': work, 'kind': 'not_useful', 'supersedes': 'one'}
    feedback(runner.config, correction)
    assert feedback(runner.config, correction)['idempotent']
    assert 'not_useful' in runner.profiles()[0]['text']
    with pytest.raises(ValueError, match='conflicts'):
        feedback(runner.config, {**correction, 'kind': 'read'})


def test_replay_leakage_misses_and_unlabeled_precision(runner):
    sample = {'date': '2026-10-10', 'basis': 'approximate_offline', 'split': 'holdout', 'profile': {'id': 'ocean', 'text': 'Frozen coral task', 'revision': 'v1', 'available_at': '2026-10-01', 'seed_ids': []}, 'candidates': [{'candidate_id': 'arxiv:2610.10001', 'title': 'Independent method', 'summary': 'Abstract', 'available_at': '2026-10-09', 'known_positive': True, 'cross_domain': True, 'human_label': None, 'source_available': True, 'similarity': 0.4, 'rerank': 0.1, 'abstract_selected': False, 'card_valid': None}]}
    result = replay(runner.config, sample)
    assert result['stages']['abstract']['recall'] == 0
    assert result['stages']['abstract']['misses'][0]['candidate_id'] == 'arxiv:2610.10001'
    assert result['stages']['card']['recall'] is None
    assert result['precision'] is None
    assert result['candidates'][0]['rerank_position'] == 1
    sample['profile']['seed_ids'] = ['arxiv:2610.10001']
    with pytest.raises(ValueError, match='own profile'):
        replay(runner.config, sample)


def test_connected_pipeline_uses_only_abstract_and_article_stages(runner, monkeypatch):
    runner.config['source_adapters'] = [{'id': 'a', 'kind': 'rss'}, {'id': 'b', 'kind': 'rss'}]
    runner.config['sources'] = ['a', 'b']
    runner.config['weekly_queries'] = [{'id': 'q', 'query': 'coral restoration', 'topics': ['ocean']}]
    runner.ledger['weeks'][runner.state['weekly_due']]['plan'] = runner.config['weekly_queries']
    def fetch(source, progress, end, get):
        if source['id'] == 'b':
            raise OSError('Source B unavailable')
        return {'rows': [row(1), row(2), row(3)], 'raw': 'raw', 'url': 'https://feed.test', 'done': True, 'next': {}, 'semantics': 'snapshot', 'snapshot': True, 'fetched_at': d.now()}
    class FakeRank:
        def __init__(self, r, **kwargs):
            pass
        def rank(self, keys, profiles):
            return keys
        def close_gpu_worker(self):
            pass
    def judgment(stage, payload, **kwargs):
        assert stage == 'abstract'
        return {'items': [{'candidate_id': r['candidate_id'], 'topics': ['ocean'], 'decision': 'read', 'reason': 'Useful mechanism'} for r in payload['candidates']]}
    def reading(worker, action):
        key = action['candidate_id']
        assessed(worker, key)
        worker.state['actions'][d.read_token(key, action['url'], [])] = {'status': 'success', 'candidate_id': key}
        worker.state['calls'] += 1
        worker.save()
    monkeypatch.setattr(v2, 'source_page', fetch)
    monkeypatch.setattr(v2, 'Ranking', FakeRank)
    monkeypatch.setattr(v2.V2Runner, 'read', reading)
    runner.model = Mock(side_effect=judgment)
    runner.call = Mock(return_value=json.dumps({'results': []}))
    runner.research()
    assert runner.state['research_status'] == 'partial'
    assert len(runner.state['analysis']['items']) == 3
    assert all(v['status'] == 'done' for v in runner.ledger['backlog'].values())
    assert runner.ledger['weeks'][runner.state['weekly_due']]['completed']
    assert runner.ledger['sources']['a']['status'] == 'snapshot'
    assert runner.ledger['sources']['b']['status'] == 'failed'
    assert len(runner.state['article_jobs']) == 3
    assert all(job['status'] == 'merged' for job in runner.state['article_jobs'].values())
    assert runner.model.call_count == 2  # batch size, no total quota or planner
    runner.report()
    assert Path(runner.state['report_bundle']['bundle_path']).exists()
    assert '海洋' in Path(runner.state['report_path']).read_text() or 'Coral' in Path(runner.state['report_path']).read_text()


def test_publication_sends_native_posts_without_bundle_or_file_upload(runner):
    key = add(runner)
    runner.state.update(analysis={'items': [assessed(runner, key)]}, research_status='partial')
    runner.config['notification']['enabled'] = True
    runner.call = Mock(return_value=json.dumps({'ok': True, 'data': {'message_id': 'om_brief', 'chat_id': 'oc_test'}}))
    runner.notify()
    assert runner.state['notification_status'] == 'sent'
    parts = runner.state['publication']['partial']
    assert set(parts) == {'brief'} and parts['brief']['msg_type'] == 'post'
    assert all('+messages-send' in call.args[0] for call in runner.call.call_args_list)
    assert all(call.args[0][call.args[0].index('--msg-type') + 1] == 'post' for call in runner.call.call_args_list)


@pytest.mark.parametrize('attachment_status', ['pending', 'sending', 'unknown'])
def test_resume_skips_frozen_old_attachment_and_keeps_sent_post(runner, attachment_status):
    sent_report(runner)
    runner.state['notification_status'] = 'unknown'
    attachment = runner.state['publication']['partial']['attachment']
    attachment.update(status=attachment_status)
    prior = deepcopy(runner.state['publication'])
    runner.call = Mock(side_effect=AssertionError('No old file or sent post may be sent again'))
    pub.publish(runner)
    assert runner.state['notification_status'] == 'sent'
    assert runner.state['publication'] == prior
    assert not runner.call.called


def test_publication_crash_receipt_recovery_does_not_send(runner):
    runner.state['publication'] = {'partial': {'brief': {'status': 'sending', 'content': {'text': 'x'}, 'started_at': d.now()}}}
    parts = runner.state['publication']['partial']
    d.write_json(runner.logs / '0001-send-partial-brief.stdout', {'ok': True, 'data': {'message_id': 'om_saved'}})
    runner.call = Mock(side_effect=AssertionError('No network resend'))
    assert pub.send(runner, parts, 'brief', 'partial', {'text': 'x'}, 'text')
    assert parts['brief']['message_id'] == 'om_saved'


def test_doi_metadata_merges_in_both_orders_without_equating_bodies(runner):
    page = runner.evidence / 'aliases.json'
    publisher = {'url': 'https://doi.org/10.123/example', 'doi': '10.123/example', 'title': 'Publisher metadata', 'source_type': 'paper'}
    preprint = row(1, doi='10.123/example')
    runner.add_candidates([publisher, preprint], 'journal', page)
    assert list(runner.state['candidates']) == ['arxiv:2610.10001@2610.10001v1']
    current = next(iter(runner.state['candidates'].values()))
    assert current['version'] == '2610.10001v1'
    assert current['aliases'][0]['version'] == ''
    runner.state['candidates'].clear()
    runner.add_candidates([preprint, publisher], 'journal', page)
    assert len(runner.state['candidates']) == 1
    runner.add_candidates([row(1, url='https://arxiv.org/abs/2610.10001v2', doi='10.123/example')], 'arxiv', page)
    assert len(runner.state['candidates']) == 2  # two confirmed versions
    runner.state['candidates'].clear()
    key = runner.add_candidates([publisher], 'journal', page)[0]
    runner.state['candidates'][key]['reads'] = [{'path': 'publisher-body.md', 'version': ''}]
    runner.add_candidates([preprint], 'arxiv', page)
    assert len(runner.state['candidates']) == 2  # unknown publisher body is not v1


def test_old_week_failure_does_not_starve_current_finite_queries(runner):
    old = {'id': 'old', 'query': 'old question', 'topics': ['ocean']}
    new = {'id': 'new', 'query': 'new question', 'topics': ['ocean']}
    runner.ledger['weeks']['2026-09-27'] = {'plan': [old], 'queries': {'old': {'status': 'failed', 'attempt_run_id': runner.state['run_id']}}}
    runner.ledger['weeks'][runner.state['weekly_due']]['plan'] = [new]
    runner.call = Mock(return_value=json.dumps({'results': []}))
    runner.explore(Mock(), None, [])
    assert runner.ledger['weeks'][runner.state['weekly_due']]['completed']
    assert not runner.ledger['weeks']['2026-09-27'].get('completed', False)


def test_scoped_malformed_feed_failure_preserves_other_sources(runner, monkeypatch):
    runner.config['source_adapters'] = [{'id': 'bad', 'kind': 'rss'}, {'id': 'good', 'kind': 'rss'}]
    def fetch(source, *args):
        if source['id'] == 'bad':
            raise v2.ParseError('Invalid XML feed')
        return {'rows': [], 'raw': '', 'url': 'https://feed.test', 'done': True, 'next': {}, 'semantics': 'snapshot', 'snapshot': True, 'fetched_at': d.now()}
    monkeypatch.setattr(v2, 'source_page', fetch)
    runner.acquisition(Mock(), None, [])
    assert runner.ledger['sources']['bad']['status'] == 'failed'
    assert runner.ledger['sources']['good']['status'] == 'snapshot'


def test_post_readback_flattening_keeps_exact_rows_and_title(runner):
    content = {'zh_cn': {'title': '研究报告 2026-10-10', 'content': [[{'tag': 'md', 'text': 'Original'}], [{'tag': 'img', 'image_key': 'img_test'}]]}}
    part = {'msg_type': 'post', 'content': content, 'status': 'unknown', 'chat_id': 'oc_test', 'started_at': d.now()}
    assert pub.same_content(content['zh_cn'], part)
    assert not pub.same_content({**content['zh_cn'], 'title': 'Other'}, part)
    assert not pub.same_content({'title': content['zh_cn']['title'], 'content': content['zh_cn']['content'][:1]}, part)
    runner.call = Mock(return_value=json.dumps({'ok': True, 'data': {'items': [{'message_id': 'om_post', 'body': {'content': json.dumps(content['zh_cn'])}}], 'has_more': False}}))
    assert pub.reconcile(runner, part, 'post')
    assert part['message_id'] == 'om_post'


def test_publication_uploads_verified_bundle_copy_only(runner):
    key = add(runner)
    item = assessed(runner, key)
    item['card']['key_figure'] = {'verified': True, 'path': '/unchecked/original.png', 'caption': 'Unchecked', 'url': 'https://source.test/original'}
    asset = runner.work / 'verified-asset.png'
    asset.write_bytes(b'isolated upload stub')
    bundle = runner.work / 'bundle.zip'
    bundle.write_bytes(b'zip')
    runner.state.update(analysis={'items': [item]}, research_status='completed', report_path='/report.md', report_bundle={'bundle_path': str(bundle), 'assets': [{'candidate_id': key, 'path': str(asset), 'caption': 'Verified caption', 'source_url': 'https://source.test/verified'}]})
    runner.config['notification']['enabled'] = True
    def transport(argv, label):
        field = 'image_key' if '-img-' in label else 'file_key'
        if label.startswith('upload-'):
            return json.dumps({'ok': True, 'data': {field: 'key_test'}})
        return json.dumps({'ok': True, 'data': {'message_id': 'om_test', 'chat_id': 'oc_test'}})
    runner.call = Mock(side_effect=transport)
    runner.notify()
    assert runner.state['notification_status'] == 'sent'
    image_part = next(part for part in runner.state['publication']['completed'].values() if 'image_key' in part)
    assert image_part['path'] == str(asset)
    assert 'attachment' not in runner.state['publication']['completed']
    assert all('/open-apis/im/v1/files' not in call.args[0] for call in runner.call.call_args_list)
    assert all(call.args[0][call.args[0].index('--msg-type') + 1] == 'post' for call in runner.call.call_args_list if '+messages-send' in call.args[0])
    rows = runner.state['publication']['completed']['brief']['content']['zh_cn']['content']
    assert [{'tag': 'text', 'text': 'Verified caption'}] in rows


def sent_report(runner):
    key = add(runner)
    item = assessed(runner, key)
    runner.state.update(analysis={'items': [item]}, research_status='partial')
    runner.report()
    runner.config['notification']['enabled'] = True
    old = {'brief': {'status': 'sent', 'msg_type': 'post', 'content': {'zh_cn': {'title': 'Old saved edition', 'content': [[{'tag': 'text', 'text': 'Old saved text'}]]}}, 'message_id': 'om_old'}, 'attachment': {'status': 'sent', 'msg_type': 'file', 'content': {'file_key': 'file_old'}, 'message_id': 'om_old_file'}}
    runner.state.update(notification_status='sent', publication={'partial': old}, notification_receipt={'multipart': deepcopy(old)}, message_id='om_old', chat_id='oc_test')
    return key


def test_sent_publication_never_resends_after_report_or_kind_changes(runner):
    sent_report(runner)
    prior = deepcopy(runner.state['publication'])
    runner.state.update(research_finalized=True, research_status='completed')
    runner.call = Mock(side_effect=AssertionError('Successful notification stays immutable'))
    pub.publish(runner)
    assert runner.state['publication'] == prior


def test_explicit_revision_is_separate_and_stable_on_retry(runner):
    sent_report(runner)
    prior = deepcopy(runner.state['publication'])
    receipt = deepcopy(runner.state['notification_receipt'])
    def transport(argv, label):
        if label.startswith('upload-'):
            return json.dumps({'ok': True, 'data': {'file_key': 'file_revision'}})
        return json.dumps({'ok': True, 'data': {'message_id': 'om_' + label, 'chat_id': 'oc_test'}})
    runner.call = Mock(side_effect=transport)
    pub.publish(runner, revision='paper-format-v2')
    edition = deepcopy(runner.state['publication_revisions']['paper-format-v2'])
    assert edition['status'] == 'sent'
    assert runner.state['publication'] == prior and runner.state['notification_receipt'] == receipt
    assert runner.state['notification_status'] == 'sent' and runner.state['message_id'] == 'om_old'
    payload = json.dumps(edition['parts']['brief']['content'])
    assert 'A problem' in payload and 'Dataset and control' in payload and 'Conditioned result' in payload
    assert '格式修订版' in edition['parts']['brief']['content']['zh_cn']['title']
    assert all('revision-paper-format-v2' in call.args[1] for call in runner.call.call_args_list)
    runner.call = Mock(side_effect=AssertionError('Same edition must not send again'))
    pub.publish(runner, revision='paper-format-v2')
    pub.publish(runner)
    assert runner.state['publication_revisions']['paper-format-v2'] == edition


def test_unknown_revision_uses_frozen_parts_and_cannot_be_bypassed(runner):
    key = sent_report(runner)
    def transport(argv, label):
        if label.startswith('upload-'):
            return json.dumps({'ok': True, 'data': {'file_key': 'file_revision'}})
        raise d.CallError('Ambiguous send result')
    runner.call = Mock(side_effect=transport)
    pub.publish(runner, revision='paper-format-v2')
    edition = runner.state['publication_revisions']['paper-format-v2']
    assert edition['status'] == 'unknown'
    original = deepcopy(edition['parts']['brief']['content'])
    runner.state['analysis']['items'][0]['card']['problem'] = 'Later changed problem'
    runner.state['candidates'][key]['title'] = 'Later changed title'
    runner.call = Mock(return_value=json.dumps({'ok': True, 'data': {'items': [], 'has_more': False}}))
    pub.publish(runner, revision='paper-format-v2')
    assert edition['parts']['brief']['content'] == original
    assert all('+messages-send' not in call.args[0] for call in runner.call.call_args_list)
    with pytest.raises(ValueError, match='finish publication revision'):
        pub.publish(runner, revision='different-name')
    assert 'different-name' not in runner.state['publication_revisions']
    assert runner.state['notification_status'] == 'sent'


def test_revision_reconciles_post_without_sending_attachment(runner):
    sent_report(runner)
    def fail_post(argv, label):
        if label.startswith('upload-'):
            return json.dumps({'ok': True, 'data': {'file_key': 'file_revision'}})
        raise d.CallError('Ambiguous send result')
    runner.call = Mock(side_effect=fail_post)
    pub.publish(runner, revision='paper-format-v2')
    edition = runner.state['publication_revisions']['paper-format-v2']
    frozen = deepcopy(edition['parts']['brief']['content'])
    def resume(argv, label):
        if '+chat-messages-list' in argv:
            return json.dumps({'ok': True, 'data': {'items': [{'message_id': 'om_readback', 'body': {'content_v2': json.dumps(frozen['zh_cn'])}}], 'has_more': False}})
        raise AssertionError('No file or reconciled post may be sent')
    runner.call = Mock(side_effect=resume)
    pub.publish(runner, revision='paper-format-v2')
    assert edition['status'] == 'sent'
    assert edition['parts']['brief']['message_id'] == 'om_readback'
    assert len([call for call in runner.call.call_args_list if '+messages-send' in call.args[0]]) == 0
    assert 'attachment' not in edition['parts']


def test_revision_requires_original_receipt_and_cannot_skip_pending_parts(runner):
    sent_report(runner)
    runner.state['notification_status'] = 'unknown'
    with pytest.raises(ValueError, match='original notification'):
        pub.publish(runner, revision='correction')
    runner.state['notification_status'] = 'sent'
    runner.state['publication']['partial']['brief']['status'] = 'pending'
    with pytest.raises(ValueError, match='original publication'):
        pub.publish(runner, revision='correction')
    assert not runner.state.get('publication_revisions')


def test_article_pool_retains_late_scopes_and_source_metadata(runner, monkeypatch):
    import time
    key = add(runner)
    actions = [{'candidate_id': key, 'url': 'https://arxiv.org/pdf/2610.10001v1', 'pages': [page], 'image_urls': [], 'reason': 'Scope'} for page in [1, 2]]
    def reading(worker, action):
        time.sleep(0.15)
        candidate = worker.state['candidates'][key]
        candidate['pending_reads'] = [a for a in candidate.get('pending_reads', []) if a != action]
        token = d.read_token(key, action['url'], action['pages'], [])
        worker.state['actions'][token] = {'status': 'success', 'candidate_id': key}
        worker.save()
    monkeypatch.setattr(v2.V2Runner, 'read', reading)
    pool = v2.ArticlePool(runner)
    try:
        runner.queue_read(key, pool, actions[0])
        runner.state['candidates'][key]['channels'].append('late-source')
        runner.state['candidates'][key]['topic_judgments'] = {'ocean': {'profile_revision': 'late-profile'}}
        runner.queue_read(key, pool, actions[1])
        assert len(pool.active) == 1 and len(pool.waiting) == 1
        pool.drain()
    finally:
        pool.stop()
    assert len(runner.state['article_jobs']) == 2
    assert all(runner.state['actions'][d.read_token(key, action['url'], action['pages'], [])]['status'] == 'success' for action in actions)
    assert runner.state['candidates'][key]['pending_reads'] == []
    assert 'late-source' in runner.state['candidates'][key]['channels']
    assert runner.state['candidates'][key]['topic_judgments']['ocean']['profile_revision'] == 'late-profile'



def test_weekly_finishes_finite_plan_without_source_pages(runner, monkeypatch):
    queries = [{'id': f'q{n}', 'query': f'coral mechanism {n}', 'topics': ['ocean']} for n in range(3)]
    runner.config['weekly_queries'] = queries
    runner.ledger['weeks'][runner.state['weekly_due']]['plan'] = queries
    runner.call = Mock(return_value=json.dumps({'results': []}))
    monkeypatch.setattr(v2, 'Ranking', Mock(return_value=Mock()))
    runner.research()
    assert runner.call.call_count == 3
    assert runner.ledger['weeks'][runner.state['weekly_due']]['completed']


def test_weekly_same_query_id_keeps_each_cycle_evidence(runner):
    query = {'id': 'same', 'query': 'current coral question', 'topics': ['ocean']}
    runner.ledger['weeks']['2026-09-27'] = {'plan': [{**query, 'query': 'older coral question'}], 'queries': {}}
    runner.ledger['weeks'][runner.state['weekly_due']]['plan'] = [query]
    runner.call = Mock(return_value=json.dumps({'results': []}))
    runner.explore(Mock(), None, [])
    older = runner.ledger['weeks']['2026-09-27']['queries']['same']['saved_page']
    original = Path(older).read_bytes()
    runner.explore(Mock(), None, [])
    newer = runner.ledger['weeks'][runner.state['weekly_due']]['queries']['same']['saved_page']
    assert older != newer
    assert Path(older).read_bytes() == original


def test_blog_reference_cannot_merge_paper_candidate(runner):
    paper = row(1, doi='10.123/example')
    blog = {'url': 'https://blog.example/review', 'source_type': 'blog', 'title': 'Commentary', 'doi': '10.123/example', 'arxiv_id': '2610.10001'}
    page = runner.evidence / 'page.json'
    runner.add_candidates([paper, blog], 'weekly', page)
    assert len(runner.state['candidates']) == 2
    assert {d.identity(c)[0] for c in runner.state['candidates'].values()} == {'arxiv:2610.10001', 'url:https://blog.example/review'}


def prior_report(runner, key, day='2026-10-09'):
    old = {'date': day, 'run_id': day + '-old', 'candidates': {key: runner.state['candidates'][key]}, 'analysis': {'items': [runner.state['candidates'][key]['assessment']]}, 'actions': runner.state['actions'], 'report_status': 'written'}
    path = Path(runner.config['report_dir']) / '.runs' / day / 'state.json'
    d.write_json(path, old)
    if hasattr(runner, '_history'):
        del runner._history
    return path


def test_new_topic_rejudges_reported_body_without_reading_or_daily_repeat(runner):
    key = add(runner)
    item = assessed(runner, key)
    body = item['evidence'][0]['path']
    prior_report(runner, key)
    candidate = runner.state['candidates'][key]
    candidate.pop('assessment')
    candidate['reads'] = []
    runner.config['topics'].append({'id': 'robotics', 'name': 'Robotics', 'description': 'Transfer temporal methods', 'seed_ids': []})
    runner.apply_history(candidate)
    assert candidate['history_status'] == 'already_reported'
    pool = Mock()
    ranker = Mock()
    ranker.rank.side_effect = lambda keys, profiles: keys
    runner.model = Mock(return_value={'items': [{'candidate_id': key, 'topics': ['robotics'], 'decision': 'read', 'reason': 'Transfer temporal observation'}]})
    runner.judge_pending(pool, ranker, runner.profiles())
    payload = runner.model.call_args.args[1]
    assert [p['id'] for p in payload['profiles']] == ['robotics']
    assert candidate['history_status'] == 'topic_update'
    assert candidate['assessment']['evidence'][0]['path'] == body
    assert {r['topic'] for r in candidate['assessment']['card']['relations']} == {'ocean', 'robotics'}
    pool.add.assert_not_called()
    runner.collect_analysis()
    assert len(runner.state['analysis']['items']) == 1
    runner.state['report_status'] = 'written'
    runner.checkpoint()
    next_state = d.initial_state(runner.config, '2026-10-11')
    resumed = v2.V2Runner(runner.config, next_state)
    saved = resumed.ledger['candidates'][key]
    resumed.state['candidates'][key] = saved
    resumed.apply_history(saved)
    assert saved['history_status'] == 'already_reported'
    resumed.model = Mock(side_effect=AssertionError('Unchanged topic must not be rejudged'))
    resumed.judge_pending(Mock(), ranker, resumed.profiles())
    resumed.collect_analysis()
    assert resumed.state['analysis']['items'] == []


def test_changed_same_topic_updates_relation_without_republishing(runner):
    key = add(runner)
    assessed(runner, key)
    profile = runner.profiles()[0]
    candidate = runner.state['candidates'][key]
    candidate['topic_judgments'] = {'ocean': {'profile_revision': profile['revision']}}
    prior_report(runner, key)
    runner.config['topics'][0]['description'] += '; prioritize controlled temporal studies'
    runner.apply_history(candidate)
    ranker = Mock()
    ranker.rank.side_effect = lambda keys, profiles: keys
    runner.model = Mock(return_value={'items': [{'candidate_id': key, 'topics': ['ocean'], 'decision': 'read', 'reason': 'New controlled-study relation'}]})
    runner.judge_pending(Mock(), ranker, runner.profiles())
    assert candidate['history_status'] == 'already_reported'
    assert 'New controlled-study relation' in candidate['assessment']['card']['relations'][0]['reason']
    runner.collect_analysis()
    assert runner.state['analysis']['items'] == []


def test_legacy_actual_read_version_dedups_only_with_successful_evidence(runner):
    key = add(runner)
    item = assessed(runner, key)
    candidate = runner.state['candidates'][key]
    actual = candidate['version']
    candidate['version'] = '2610.10001'
    read = candidate['reads'][0]
    read['pages'] = []
    token = d.read_token(key, read['url'], [])
    runner.state['actions'][token] = {'candidate_id': key, 'status': 'success'}
    prior_report(runner, key)
    explicit = {**row(), 'identity': 'arxiv:2610.10001', 'version': actual}
    runner.apply_history(explicit)
    assert explicit['history_status'] == 'already_reported'
    assert item['read_level'] == 'key_body'
    runner.state['actions'][token]['status'] = 'failed'
    prior_report(runner, key)
    unproved = {**row(), 'identity': 'arxiv:2610.10001', 'version': actual}
    runner.apply_history(unproved)
    assert unproved['history_status'] == 'new_version'


def test_weekly_search_text_stays_raw_not_abstract(runner):
    runner.ledger['weeks'][runner.state['weekly_due']]['plan'] = [{'id': 'q', 'query': 'coral question'}]
    raw = {'results': [{**row(), 'text': '# Full page\n' + 'Methods and reference list. ' * 1000, 'snippet': 'Discovery snippet only'}]}
    raw['results'][0].pop('summary')
    runner.call = Mock(return_value=json.dumps(raw))
    runner.explore(Mock(), None, [])
    candidate = next(iter(runner.state['candidates'].values()))
    assert candidate['summary'] == 'Discovery snippet only'
    page = Path(runner.ledger['weeks'][runner.state['weekly_due']]['queries']['q']['saved_page'])
    assert d.read_json(page)['response'] == raw


def test_model_format_repair_keeps_both_attempts_usage_and_prompts(runner):
    def transport(argv, label, **kwargs):
        runner.state['calls'] += 1
        attempt = runner.state['calls']
        output = Path(argv[argv.index('--output-last-message') + 1])
        d.write_json(output, {'wrong': []} if attempt == 1 else {'items': []})
        return json.dumps({'type': 'thread.started', 'thread_id': f'thread-{attempt}'}) + '\n' + json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': attempt * 10, 'output_tokens': 2}})
    runner.call = Mock(side_effect=transport)
    assert runner.model('abstract', {'candidates': []}) == {'items': []}
    events = runner.state['model_calls']
    assert [event['status'] for event in events] == ['invalid_output', 'success']
    assert [event['usage']['input_tokens'] for event in events] == [10, 20]
    assert all(event['elapsed_seconds'] >= 0 for event in events)
    assert events[0]['prompt_path'] != events[1]['prompt_path']
    assert 'FORMAT REPAIR:' in Path(events[1]['prompt_path']).read_text()


def test_weekly_text_only_result_extracts_explicit_abstract(runner):
    runner.ledger['weeks'][runner.state['weekly_due']]['plan'] = [{'id': 'q', 'query': 'coral question'}]
    raw = {'results': [{'url': 'https://arxiv.org/abs/2610.10001v1', 'title': 'Temporal Coral Study', 'text': '[Skip to content]\n\n# Temporal Coral Study\n\n## Abstract\nWe test temporal representations on controlled coral data.\nThe method uses local comparisons.\n\n## Methods\n' + 'Actual source body. ' * 1000}]}
    runner.call = Mock(return_value=json.dumps(raw))
    runner.explore(Mock(), None, [])
    candidate = next(iter(runner.state['candidates'].values()))
    assert candidate['summary'] == 'We test temporal representations on controlled coral data.\nThe method uses local comparisons.'
    assert 'Methods' not in candidate['summary']


@pytest.mark.parametrize(('url', 'text', 'scope'), [
    ('https://exa.ai/library/publication/example', '# Abstract\nStudy.\nShowing the abstract — retrieve the full paper via the Exa API.', 'abstract'),
    ('https://www.semanticscholar.org/paper/study/123', '# Study\n## Figures and Tables from this paper\nSample figure', 'abstract'),
    ('https://dl.acm.org/doi/10.1/example', '## Abstract\nStudy\n## References\nCitations', 'abstract'),
    ('https://dl.acm.org/doi/epdf/10.1/example', 'Reader environment loaded\nLoading publication (1.7 MB)', 'unavailable'),
    ('https://blog.example.org/study', '## Abstract\nStudy\n## Method\nActual study body', 'body'),
])
def test_acquisition_scope_from_actual_wrapper_shapes(url, text, scope):
    from devtools.daily_research_sources import acquisition_scope
    assert acquisition_scope(url, text) == scope


def test_wrapper_does_not_call_card_model_and_remains_body_blocked(runner):
    key = add(runner)
    candidate = runner.state['candidates'][key]
    url = 'https://www.semanticscholar.org/paper/study/123'
    body = runner.evidence / 's2.md'
    body.write_text('## Abstract\nStudy summary.\n## Figures and Tables from this paper')
    candidate['reads'] = [{'path': str(body), 'url': url, 'version': candidate['version'], 'images': []}]
    candidate['abstract_judgment'] = {'topics': ['ocean'], 'decision': 'read', 'reason': 'Relevant abstract'}
    runner.model = Mock(side_effect=AssertionError('Abstract page must not get a body card'))
    candidate['assessment'] = runner.body_assessment(key, body, url, 'Read', {}, '', [])['items'][0]
    runner.record_read_outcome(key)
    assert candidate['assessment']['read_level'] == 'search_summary'
    assert runner.ledger['backlog'][key]['status'] == 'blocked'
    assert not runner.ledger['backlog'][key].get('retry_after')


def test_saved_wrapper_recovery_preserves_ingest_receipt_and_original_card(runner):
    key = add(runner)
    item = assessed(runner, key)
    candidate = runner.state['candidates'][key]
    candidate['reads'][0]['url'] = 'https://www.semanticscholar.org/paper/study/123'
    candidate['history_status'] = 'already_reported'
    runner.state['ingest'][key] = {'status': 'added', 'paper_id': 'keep-original-uuid'}
    runner.state['analysis'] = {'items': [item]}
    runner.ledger['backlog'][key] = {'status': 'done'}
    runner.correct_saved_scopes()
    corrected = candidate['assessment']
    assert corrected['read_level'] == 'search_summary'
    assert corrected['scope_correction']['original_card']['tldr'] == item['card']['tldr']
    assert candidate['history_status'] == 'continuation'
    assert runner.state['analysis']['items'][0]['read_level'] == 'search_summary'
    assert runner.state['ingest'][key]['paper_id'] == 'keep-original-uuid'
    assert runner.ledger['backlog'][key]['status'] == 'blocked'


def test_historical_wrapper_is_not_already_read_body(runner):
    from copy import deepcopy
    key = add(runner)
    item = assessed(runner, key)
    candidate = runner.state['candidates'][key]
    url = 'https://www.semanticscholar.org/paper/study/123'
    candidate.update(url=url, identity='url:' + url, version='', doi='10.123/example')
    candidate['reads'][0].update(url=url, version='')
    prior = deepcopy(runner.state)
    prior.update(date='2026-10-09', report_status='written', analysis={'items': [item]})
    d.write_json(Path(runner.config['report_dir']) / '.runs/2026-10-09/state.json', prior)
    runner.__dict__.pop('_history', None)
    fresh = {'url': url, 'identity': 'doi:10.123/example', 'version': '', 'doi': '10.123/example', 'reads': [], 'published_at': candidate['published_at']}
    runner.apply_history(fresh)
    assert fresh.get('history_status') != 'already_reported'
    assert fresh['previous_assessment']['read_level'] == 'search_summary'


def test_revision_allows_cancelled_old_attachment_without_mutating_it(runner):
    sent_report(runner)
    runner.state['publication']['partial']['attachment']['status'] = 'pending'
    prior = deepcopy(runner.state['publication'])
    receipt = deepcopy(runner.state['notification_receipt'])
    runner.call = Mock(return_value=json.dumps({'ok': True, 'data': {'message_id': 'om_revision', 'chat_id': 'oc_test'}}))
    pub.publish(runner, revision='no-attachments')
    assert runner.state['publication_revisions']['no-attachments']['status'] == 'sent'
    assert runner.state['publication'] == prior and runner.state['notification_receipt'] == receipt
    assert all(call.args[0][call.args[0].index('--msg-type') + 1] == 'post' for call in runner.call.call_args_list)


def test_ranking_config_file_fallback(runner, tmp_path):
    reference = tmp_path / 'smart-search.json'
    d.write_json(reference, {'INTENT_EMBEDDING_API_KEY': 'secret', 'INTENT_EMBEDDING_API_URL': 'https://vector.test/v1/embeddings', 'INTENT_EMBEDDING_MODEL': 'model-a'})
    runner.config['ranking'] = {'embedding_model': 'model-a', 'dimensions': 2, 'reranking_model': 'rank'}
    runner.call = Mock(return_value=json.dumps({'config_file': str(reference)}))
    ranking = Ranking(runner)
    assert ranking.url == 'https://vector.test/v1/embeddings'


def _write_npy_f32(path: Path, rows: list[list[float]]) -> None:
    import struct
    cols = len(rows[0]) if rows else 0
    hdr = f"{{'descr': '<f4', 'fortran_order': False, 'shape': ({len(rows)}, {cols}), }}".encode('latin1')
    pad = (16 - ((10 + len(hdr) + 1) % 16)) % 16
    header_bytes = hdr + b' ' * pad + b'\n'
    payload = b''.join(struct.pack(f'<{cols}f', *row) for row in rows)
    path.write_bytes(b'\x93NUMPY\x01\x00' + struct.pack('<H', len(header_bytes)) + header_bytes + payload)


def test_local_gpu_ranking_reads_npy_and_scores(runner, tmp_path):
    import hashlib
    key = add(runner)
    vec_dir = tmp_path / 'vec'
    rr_dir = tmp_path / 'rerank'
    vec_dir.mkdir()
    rr_dir.mkdir()
    profile = runner.profiles()[0]
    doc = runner.state['candidates'][key]['title'] + '\n' + runner.state['candidates'][key]['summary']
    p_sha = hashlib.sha256(profile['text'].encode()).hexdigest()
    d_sha = hashlib.sha256(doc.encode()).hexdigest()
    d.write_json(vec_dir / 'index.json', {'shas': [p_sha, d_sha]})
    _write_npy_f32(vec_dir / 'vectors.npy', [[1.0, 0.0], [0.8, 0.6]])
    from devtools.daily_research_ranking import DEFAULT_RERANK_INSTRUCT
    r_sha = hashlib.sha256((DEFAULT_RERANK_INSTRUCT + '\0' + profile['text'] + '\0' + doc).encode()).hexdigest()
    d.write_json(rr_dir / 'scores.json', {r_sha: 0.91})
    runner.config['ranking'] = {'backend': 'local_gpu', 'dimensions': 2, 'embedding_store': str(vec_dir), 'rerank_store': str(rr_dir)}
    ranking = Ranking(runner)
    runner.call = Mock(side_effect=AssertionError('All cached items should skip GPU ssh'))
    ordered = ranking.rank([key], [profile])
    assert ordered == [key]
    assert runner.state['candidates'][key]['ranking'][profile['id']]['rerank'] == pytest.approx(0.91)
    assert runner.state['candidates'][key]['ranking'][profile['id']]['similarity'] == pytest.approx(0.8)


def test_s2_citations_and_sciverse_sources():
    s2_payload = json.dumps({'data': [
        {'citingPaper': {'paperId': 'p1', 'title': 'Recent Citer', 'abstract': 'abs', 'authors': [{'name': 'Alice'}], 'externalIds': {'ArXiv': '2611.00001'}, 'publicationDate': '2026-11-26'}},
        {'citingPaper': {'paperId': 'p2', 'title': 'Old Citer', 'abstract': 'abs', 'authors': [], 'externalIds': {'ArXiv': '2401.00001'}, 'publicationDate': '2024-01-01'}},
    ]})
    page = source_page({'kind': 's2_citations', 'positive_ids': ['ARXIV:2501.11561', 'ARXIV:2409.01212'], 'max_seeds_per_run': 1, 'page_size': 10}, {'window_start': '2026-11-01', 'seed_index': 0}, '2026-11-27', lambda url: s2_payload)
    assert len(page['rows']) == 1 and page['rows'][0]['arxiv_id'] == '2611.00001'
    assert page['next']['seed_index'] == 1 and page['snapshot']

    sv_payload = json.dumps({'ok': True, 'raw': {'results': [{'title': 'Sciverse Study', 'abstract': 'S abs', 'doi': '10.1000/test', 'access_oa_url': ['https://example.org/oa.pdf'], 'locations': [{'url': 'https://doi.org/10.1000/test'}], 'publication_published_year': 2026, 'author': [{'name': 'Bob'}]}]}})
    sv = source_page({'kind': 'sciverse_search', 'query': 'image quality', 'year_from': 2026}, {}, '2026-11-27', lambda url: sv_payload)
    assert sv['rows'][0]['doi'] == '10.1000/test' and sv['rows'][0]['url'] == 'https://example.org/oa.pdf' and sv['rows'][0]['authors'] == ['Bob']

    def fake_sem_get(url: str) -> str:
        if url.startswith('smart-search://sciverse-semantic'):
            return json.dumps({'ok': True, 'raw': {'hits': [
                {'doc_id': 'doc1', 'title': 'Semantic Hit', 'abstract': 'abs', 'url': 'https://example.org/p1', 'year': 2026, 'authors': ['Carol']},
                {'doc_id': 'doc2', 'title': 'Doc Only Hit', 'abstract': 'abs2', 'publication_published_year': 2026, 'author': ['Eve']},
            ]}})
        return json.dumps({'ok': True, 'raw': {'results': [{'title': 'Doc Only Hit', 'doi': '10.48550/arXiv.2601.12345', 'locations': [{'url': 'https://arxiv.org/abs/2601.12345'}]}]}})

    sem = source_page({'kind': 'sciverse_semantic', 'queries': ['q1', 'q2'], 'max_queries_per_run': 1}, {'query_index': 1}, '2026-11-27', fake_sem_get)
    assert len(sem['rows']) == 2 and sem['rows'][1]['arxiv_id'] == '2601.12345' and sem['next']['query_index'] == 0

    feed_xml = '<rss><channel><item><title>Post</title><link>https://hf.co/blog/1</link><description>d</description></item></channel></rss>'
    rss_multi = source_page({'kind': 'rss', 'feeds': [{'name': 'HF', 'url': 'https://hf.co/feed.xml'}, {'name': 'Disabled', 'url': 'https://no.test', 'enabled': False}]}, {}, '2026-11-27', lambda url: feed_xml)
    assert len(rss_multi['rows']) == 1 and rss_multi['rows'][0]['feed_name'] == 'HF'

    hf_escaped = json.dumps({'ok': True, 'content': r'\[{"paper":{"id":"2611.99999","title":"Escaped HF","summary":"ok","authors":\[{"\_id":"1","name":"Dan"}]}}]'})
    hf = source_page({'kind': 'hf_daily', 'transport': 'smart_search'}, {}, '2026-11-27', lambda url: hf_escaped)
    assert hf['rows'][0]['arxiv_id'] == '2611.99999'

    with pytest.raises(ValueError, match='HF daily endpoint error'):
        source_page({'kind': 'hf_daily'}, {}, '2026-11-27', lambda url: json.dumps({'error': 'bad date'}))


@pytest.mark.skipif(not Path('configs/materials/daily_research_digest.json').is_file(), reason='Requires private local config')
def test_load_config_loads_live_topics_yaml():
    cfg = d.load_config(d.ROOT / 'configs/materials/daily_research_digest.json')
    ids = [t['id'] for t in cfg['topics']]
    assert ids == ['R1', 'R1.a', 'R1.b', 'R2', 'R2.a', 'R3', 'R3.a', 'R3.b', 'M.opd']
    assert cfg['daily_strict_recency'] is True
    assert cfg['daily_recency_days'] == 1
    assert cfg['load_historical_backlog'] is False
    assert cfg['weekly_exploration_enabled'] is False
    assert cfg['persistent_seen_dedup'] is True
    s2 = next(s for s in cfg['source_adapters'] if s['id'] == 'semantic-scholar-citations')
    assert len(s2['positive_ids']) >= 40
    by_id = {s['id']: s for s in cfg['source_adapters']}
    assert by_id['hugging-face']['base_url'] == 'https://hf-mirror.com/api/daily_papers'
    assert by_id['hugging-face']['use_latest'] is True
    assert by_id['blog-huggingface']['enabled'] is True
    assert by_id['openalex-daily']['kind'] == 'openalex' and by_id['openalex-daily']['enabled'] is True
    assert by_id['journals-ieee-tip']['date_field'] == 'pub'
    assert by_id['sciverse-semantic']['backfill_only'] is True
    assert by_id['sciverse-search']['backfill_only'] is True
    assert by_id['semantic-scholar']['backfill_only'] is True
    assert cfg['ranking']['backend'] == 'local_gpu'
    assert cfg['model_backend'] == 'qoder'
    assert cfg['model'] == 'DeepSeek-Flash'


def test_qoder_backend_strips_trellis_passes_attachment_and_guards_fallback(runner, tmp_path, monkeypatch):
    monkeypatch.setenv('TRELLIS_CONTEXT_ID', 'caller-task-id')
    runner.env = d.child_environment(runner.config)
    assert 'TRELLIS_CONTEXT_ID' not in runner.env
    runner.config.update(model_backend='qoder', qoder='qodercli', qoder_config_dir=str(tmp_path / '.qoder-international'), qoder_context_window=1000000, article_model='Efficient', article_reasoning_effort='max')
    img = tmp_path / 'fig.png'
    img.write_bytes(b'png')
    valid_json = {'items': [{'candidate_id': 'c1', 'topics': ['ocean'], 'decision': 'read', 'reason': 'ok'}]}
    envelope = {'type': 'result', 'subtype': 'success', 'is_error': False, 'total_credits': 0, 'session_id': 'sid-1', 'permission_denials': [], 'result': f'```json\n{json.dumps(valid_json)}\n```'}
    seen_argvs = []
    def fake_call(argv, label, *, stdin=None, timeout=None):
        seen_argvs.append((argv, stdin))
        assert 'TRELLIS_CONTEXT_ID' not in runner.env
        return json.dumps(envelope)
    runner.call = fake_call
    payload = {'profiles': [{'id': 'ocean'}], 'candidates': [{'candidate_id': 'c1', 'topics_to_assess': ['ocean']}]}
    out = runner.model('abstract', payload, images=[str(img)])
    assert out == valid_json
    argv, stdin_text = seen_argvs[0]
    assert '--attachment' in argv and str(img) in argv and '--model' in argv and 'Efficient' in argv
    assert 'OUTPUT CONTRACT' in stdin_text

    # Simulate model fallback warning on stderr -> must fail instead of silently accepting auto
    def fallback_call(argv, label, *, stdin=None, timeout=None):
        stderr_file = runner.logs / f"{runner.state['calls']:04d}-{label}.stderr"
        runner.state['calls'] += 1
        stderr_file = runner.logs / f"{runner.state['calls']:04d}-{label}.stderr"
        stderr_file.write_text('Model "DeepSeek-Flash" is not available right now; using "auto" instead.\n')
        return json.dumps(envelope)
    runner.call = fallback_call
    with pytest.raises(d.CallError, match='fell back to auto'):
        runner.model('abstract', payload)


def test_daily_strict_recency_and_persistent_seen_dedup(runner):
    runner.config.update(
        daily_strict_recency=True,
        daily_recency_days=1,
        load_historical_backlog=False,
        weekly_exploration_enabled=False,
        persistent_seen_dedup=True,
        source_adapters=[
            {'id': 'arxiv-submissions', 'kind': 'arxiv_submissions', 'categories': ['cs.CV']},
            {'id': 'hugging-face', 'kind': 'hf_daily', 'use_latest': True},
            {'id': 'old-s2', 'kind': 's2_recommendations', 'backfill_only': True},
        ],
    )
    runner.state['date'] = '2026-11-30'
    page_path = runner.evidence / 'fresh.json'
    d.write_json(page_path, {})
    rows = [
        {'url': 'https://arxiv.org/abs/2611.30001v1', 'arxiv_id': '2611.30001v1', 'version': '2611.30001v1', 'title': 'Fresh Paper', 'summary': 'ok', 'published_at': '2026-11-29T12:00:00Z', 'source_type': 'paper'},
        {'url': 'https://arxiv.org/abs/2512.00001v1', 'arxiv_id': '2512.00001v1', 'version': '2512.00001v1', 'title': 'Old Paper', 'summary': 'stale', 'published_at': '2025-12-01T00:00:00Z', 'source_type': 'paper'},
        {'url': 'https://doi.org/10.1109/tip.2025.1', 'doi': '10.1109/tip.2025.1', 'title': 'Year Only Paper', 'summary': 'stale', 'published_at': '2025.0', 'source_type': 'paper'},
    ]
    added = runner.add_candidates(rows, 'arxiv-submissions', page_path)
    assert added == ['arxiv:2611.30001@2611.30001v1']
    assert runner.state['filtering_stats']['skipped_stale'] == 2
    # arXiv RSS replace announcements (often 2024/2025 papers) are excluded in strict daily mode; new/cross are admitted.
    from devtools.daily_research_sources import is_fresh_for_daily
    assert is_fresh_for_daily({'announcement_at': 'Mon, 30 Nov 2026 00:00:00 -0500', 'announcement_type': 'new'}, '2026-11-30', 1, source_kind='arxiv_rss') is True
    assert is_fresh_for_daily({'announcement_at': 'Mon, 30 Nov 2026 00:00:00 -0500', 'announcement_type': 'cross'}, '2026-11-30', 1, source_kind='arxiv_rss') is True
    assert is_fresh_for_daily({'announcement_at': 'Mon, 30 Nov 2026 00:00:00 -0500', 'announcement_type': 'replace'}, '2026-11-30', 1, source_kind='arxiv_rss') is False
    assert is_fresh_for_daily({'announcement_at': 'Mon, 30 Nov 2026 00:00:00 -0500', 'announcement_type': 'replace-cross'}, '2026-11-30', 1, source_kind='arxiv_rss') is False
    runner.checkpoint()
    assert runner.seen_path.is_file()

    # Next day: same v1 paper must be passed/skipped immediately; a true v2 upgrade is admitted.
    next_state = d.initial_state(runner.config, '2026-12-01')
    assert next_state['weekly'] is False
    day2 = v2.V2Runner(runner.config, next_state)
    day2.context()
    added_day2 = day2.add_candidates([
        {'url': 'https://arxiv.org/abs/2611.30001v1', 'arxiv_id': '2611.30001v1', 'version': '2611.30001v1', 'title': 'Fresh Paper', 'summary': 'ok', 'published_at': '2026-11-30T12:00:00Z', 'source_type': 'paper'},
        {'url': 'https://arxiv.org/abs/2611.30001', 'arxiv_id': '2611.30001', 'title': 'Fresh Paper Unversioned', 'summary': 'ok', 'published_at': '2026-11-30T12:00:00Z', 'source_type': 'paper'},
        {'url': 'https://arxiv.org/abs/2611.30001v2', 'arxiv_id': '2611.30001v2', 'version': '2611.30001v2', 'title': 'Fresh Paper v2', 'summary': 'ok', 'published_at': '2026-12-01T08:00:00Z', 'source_type': 'paper'},
    ], 'arxiv-submissions', page_path)
    # Strict default policy skips v2 re-entry; allow_version_reentry=True opts in.
    assert added_day2 == []
    day2.config['allow_version_reentry'] = True
    added_day2_opt = day2.add_candidates([
        {'url': 'https://arxiv.org/abs/2611.30001v2', 'arxiv_id': '2611.30001v2', 'version': '2611.30001v2', 'title': 'Fresh Paper v2', 'summary': 'ok', 'published_at': '2026-12-01T08:00:00Z', 'source_type': 'paper'},
    ], 'arxiv-submissions', page_path)
    assert added_day2_opt == ['arxiv:2611.30001@2611.30001v2']
    assert day2.state['filtering_stats']['skipped_seen'] == 3


def test_daily_mode_skips_historical_backlog_and_backfill_only_until_opt_in(runner, monkeypatch):
    runner.config.update(
        daily_strict_recency=True,
        daily_recency_days=1,
        load_historical_backlog=False,
        weekly_exploration_enabled=False,
        source_adapters=[
            {'id': 'daily-src', 'kind': 'arxiv_submissions', 'categories': ['cs.CV']},
            {'id': 'backfill-src', 'kind': 's2_recommendations', 'backfill_only': True, 'positive_ids': ['ARXIV:1']},
        ],
    )
    runner.ledger['sources']['daily-src'] = {'window_start': '2026-10-03', 'window_end': '2026-10-10', 'offset': 48, 'total': 999}
    runner.ledger['backlog']['arxiv:2512.99999@2512.99999v1'] = {
        'status': 'pending',
        'candidate': {'url': 'https://arxiv.org/abs/2512.99999v1', 'arxiv_id': '2512.99999v1', 'version': '2512.99999v1', 'title': 'Old Backlog', 'summary': '', 'sources': [], 'channels': [], 'topics': ['ocean'], 'read_level': 'search_summary', 'reads': []},
    }
    runner.checkpoint()

    seen_calls = []
    def fake_source_page(source, progress, end, get):
        seen_calls.append((source['id'], progress.get('window_start'), progress.get('window_end'), progress.get('offset')))
        return {'rows': [], 'raw': '', 'url': 'https://example.test', 'done': True, 'next': {}, 'semantics': 'ok', 'snapshot': False, 'fetched_at': d.now()}

    monkeypatch.setattr(v2, 'source_page', fake_source_page)
    day_state = d.initial_state(runner.config, '2026-11-30')
    daily_runner = v2.V2Runner(runner.config, day_state)
    daily_runner.discover()
    # Stale Oct 3-10 window was reset to 1-day window [2026-11-29, 2026-11-30]; backfill_only source and old backlog were skipped.
    assert seen_calls == [('daily-src', '2026-11-26', '2026-11-30', None)]
    assert 'arxiv:2512.99999@2512.99999v1' not in daily_runner.state['candidates']
    assert daily_runner.ledger['sources']['backfill-src']['status'] == 'backfill_only'

    # With explicit --backfill, backfill-only source and backlog ARE enabled.
    bf_state = d.initial_state(runner.config, '2026-11-30', backfill=True)
    bf_runner = v2.V2Runner(runner.config, bf_state)
    bf_runner.queue_read = Mock()
    bf_runner.discover()
    assert 'arxiv:2512.99999@2512.99999v1' in bf_runner.state['candidates']
    assert any(call[0] == 'backfill-src' for call in seen_calls)


def test_openalex_adapter_and_hf_weekend_fallback():
    oa_payload = {
        'results': [{
            'id': 'https://openalex.org/W1',
            'title': 'Fresh Multimodal IQA',
            'doi': 'https://doi.org/10.48550/arXiv.2611.33001',
            'publication_date': '2026-11-30',
            'cited_by_count': 0,
            'open_access': {'oa_url': 'https://arxiv.org/abs/2611.33001'},
            'authorships': [{'author': {'display_name': 'Alice'}}],
            'abstract_inverted_index': {'Fine-grained': [0], 'IQA': [1], 'study.': [2]},
        }]
    }
    urls = []
    def fake_oa(url):
        urls.append(url)
        return json.dumps(oa_payload)
    page = source_page(
        {'kind': 'openalex', 'queries': ['multimodal IQA'], 'issns': ['1057-7149'], 'page_size': 10},
        {'window_start': '2026-11-29', 'window_end': '2026-11-30'},
        '2026-11-30',
        fake_oa,
    )
    assert len(page['rows']) == 1
    assert page['rows'][0]['arxiv_id'] == '2611.33001'
    assert page['rows'][0]['summary'] == 'Fine-grained IQA study.'
    assert any('from_publication_date%3A2026-11-29' in u for u in urls)

    # Crossref default date_field uses from-pub-date, not from-index-date
    cr_urls = []
    source_page(
        {'kind': 'crossref', 'issn': '1057-7149', 'page_size': 5},
        {'window_start': '2026-11-29', 'window_end': '2026-11-30'},
        '2026-11-30',
        lambda u: (cr_urls.append(u) or json.dumps({'status': 'ok', 'message': {'items': []}})),
    )
    assert 'from-pub-date%3A2026-11-29' in cr_urls[0] and 'from-index-date' not in cr_urls[0]

    # HF daily timezone/weekend date error falls back to latest endpoint automatically
    hf_calls = []
    def fake_hf(u):
        hf_calls.append(u)
        if 'date=' in u:
            return json.dumps({'error': '"date" must be less than or equal to "2026-11-29T00:00:00.000Z"'})
        return json.dumps([{'paper': {'id': '2611.33885', 'title': 'HF Paper', 'summary': 's', 'upvotes': 42, 'authors': [{'name': 'Bob'}], 'publishedAt': '2026-11-27T00:00:00Z', 'submittedOnDailyAt': '2026-11-27T12:00:00Z'}}])
    hf_page = source_page({'kind': 'hf_daily', 'base_url': 'https://hf-mirror.com/api/daily_papers'}, {}, '2026-11-30', fake_hf)
    assert len(hf_calls) == 2 and hf_page['rows'][0]['arxiv_id'] == '2611.33885' and hf_page['rows'][0]['upvotes'] == 42


def test_community_research_runs_before_paper_pipeline_and_survives_paper_failure(runner, monkeypatch):
    order = []
    def fake_community():
        order.append('community')
        runner.state['community_results'] = [{'title': 'News 1', 'date': '2026-11-30', 'url': 'https://example.org', 'summary': 's', 'topics': ['ocean'], 'verified_details': '', 'community_discussion': '', 'research_action': 'read'}]
    def fail_papers(self):
        order.append('papers')
        raise RuntimeError('Simulated paper pipeline crash')
    runner.run_community_research = fake_community
    monkeypatch.setattr(d.Runner, 'research', fail_papers)
    with pytest.raises(RuntimeError, match='Simulated paper pipeline crash'):
        runner.research()
    assert order == ['community', 'papers']
    assert len(runner.state['community_results']) == 1


def test_arxiv_new_listing_and_deep_read_revision_alerts(runner):
    from devtools.daily_research_sources import arxiv_new_listing, arxiv_submission_window_days, is_fresh_for_daily
    from devtools.daily_research_report import delivery_sections, render_markdown

    sample_html = """
    <h3>Showing new listings for Monday, 30 November 2026</h3>
    <dl id='articles'>
    <h3>New submissions (showing 1 of 1 entries)</h3>
    <dt><a href="/abs/2611.35068">arXiv:2611.35068</a></dt>
    <dd><div class='meta'>
      <div class='list-title mathjax'><span class='descriptor'>Title:</span> Fresh Vision Model</div>
      <div class='list-authors'><a href="#">Alice</a>, <a href="#">Bob</a></div>
      <div class='list-comments'><span class='descriptor'>Comments:</span> 12 pages</div>
      <p class='mathjax'>Abstract for fresh paper.</p>
    </div></dd>
    <h3>Cross submissions (showing 1 of 1 entries)</h3>
    <dt><a href="/abs/2501.00001">arXiv:2501.00001</a></dt>
    <dd><div class='meta'><div class='list-title mathjax'><span class='descriptor'>Title:</span> Cross Old Paper</div></div></dd>
    <h3>Replacement submissions (showing 2 of 2 entries)</h3>
    <dt><a href="/abs/2610.11111">arXiv:2610.11111</a></dt>
    <dd><div class='meta'>
      <div class='list-title mathjax'><span class='descriptor'>Title:</span> Deep Read Paper Revised</div>
      <div class='list-comments'><span class='descriptor'>Comments:</span> Accepted to CVPR 2027 camera-ready</div>
    </div></dd>
    <dt><a href="/abs/2610.22222">arXiv:2610.22222</a></dt>
    <dd><div class='meta'>
      <div class='list-title mathjax'><span class='descriptor'>Title:</span> Skipped Paper Revised</div>
      <div class='list-comments'><span class='descriptor'>Comments:</span> Minor typo fix</div>
    </div></dd>
    </dl>
    """
    new_rows, repls, batch_date = arxiv_new_listing(sample_html, category='cs.CV')
    assert batch_date == '2026-11-30'
    assert len(new_rows) == 1
    assert new_rows[0]['arxiv_id'] == '2611.35068v1'
    assert new_rows[0]['version'] == '2611.35068v1'
    assert new_rows[0]['title'] == 'Fresh Vision Model'
    assert len(repls) == 2
    assert is_fresh_for_daily(new_rows[0], '2026-11-30', 1, source_kind='arxiv_new') is True
    assert arxiv_submission_window_days('2026-11-30', 1) == 4
    assert arxiv_submission_window_days('2026-12-01', 1) == 4
    assert arxiv_submission_window_days('2026-12-02', 1) == 2

    runner.config.update(daily_strict_recency=True, persistent_seen_dedup=True, pipeline_mode='papers')
    runner._merge_seen_record(
        runner.seen,
        {'url': 'https://arxiv.org/abs/2610.11111v1', 'arxiv_id': '2610.11111v1', 'title': 'Deep Read Paper'},
        seen_date='2026-10-15', status='reported', reported_date='2026-10-15',
    )
    runner._merge_seen_record(
        runner.seen,
        {'url': 'https://arxiv.org/abs/2610.22222v1', 'arxiv_id': '2610.22222v1', 'title': 'Skipped Paper'},
        seen_date='2026-10-15', status='skipped_abstract',
    )
    alerts = runner.check_deep_read_revisions(repls, 'arxiv-new-listings')
    assert len(alerts) == 1
    assert alerts[0]['arxiv_id'] == '2610.11111'
    assert alerts[0]['deep_read_version'] == '2610.11111v1'
    assert 'CVPR 2027' in alerts[0]['comment']
    assert runner.check_deep_read_revisions(repls, 'arxiv-new-listings') == []
    md = render_markdown(runner.config, runner.state)
    assert '已深读论文版本更新提醒' in md
    assert 'CVPR 2027' in md
    secs = delivery_sections(runner.config, runner.state)
    assert any('已深读论文版本更新提醒' in str(s) for s in secs)


def test_community_lane_waiting_partial_and_supplement_flow(runner, tmp_path, monkeypatch):
    from devtools.daily_research_publication import post_contents
    from devtools import daily_research_community as comm_mod
    from devtools import daily_research_publication as pub_mod

    cfg = json.loads(json.dumps(runner.config))
    cfg.pop('ranking', None)
    cfg.update(
        pipeline_mode='community',
        instance_id='demo-community',
        project_name='Daily Research 群聊与 AI 资讯',
        report_dir=str(tmp_path / 'community-reports'),
        v2_state_dir=str(tmp_path / 'community-reports/.v2'),
        drive_inputs_dir=str(tmp_path / 'shared-drive-inputs'),
        source_adapters=[
            {'id': 'dive-into-genai', 'kind': 'personal_digest', 'mode': 'wechat', 'enabled': True},
            {'id': 'personal-ai-daily', 'kind': 'personal_digest', 'mode': 'aihot', 'enabled': True},
        ],
    )
    v2.validate_config(cfg)

    # Case 1: Neither source arrived -> waiting_inputs, 0 Feishu sends
    state = d.initial_state(cfg, '2026-11-30')
    comm_runner = v2.V2Runner(cfg, state)
    sent_calls = []
    monkeypatch.setattr(pub_mod, 'publish', lambda *a, **kw: sent_calls.append((a, kw)))
    comm_runner.research()
    comm_runner.notify()
    assert comm_runner.state['community_input_status'] == 'waiting_inputs'
    assert comm_runner.state['notification_status'] == 'waiting_inputs'
    assert sent_calls == []

    # Case 2: Only wechat arrives -> partial_inputs + paper leads + clean community title
    drive_dir = Path(cfg['drive_inputs_dir'])
    (drive_dir / 'wechat').mkdir(parents=True)
    wechat_body = json.dumps({
        'report': {'date': '2026-11-30', 'generated_at': '2026-11-30T09:10:00+08:00'},
        'extraction': {'window': {'since': '2026-11-29T09:00:00+08:00', 'until': '2026-11-30T09:00:00+08:00'}},
        'resources': [{'url': 'https://arxiv.org/abs/2611.35068'}],
        'messages': [{'source_ref': 'msg-1', 'original': {'content': '大家讨论了一个新的多模态图像质量评估框架，效果很强。'}}],
    }, ensure_ascii=False)
    (drive_dir / 'wechat/2026-11-30.json').write_text(json.dumps({
        'source': {'mode': 'wechat', 'date': '2026-11-30', 'file_id': 'f-wc', 'size': len(wechat_body), 'sha256': 'abc'},
        'body': wechat_body,
    }), encoding='utf-8')
    fake_items = [{'title': '群聊热议多模态评估', 'summary': '新框架上线', 'topics': [cfg['topics'][0]['id']], 'verified_details': '', 'community_discussion': '群友认可', 'research_action': '关注代码', 'sources': [], 'url': '', 'date': '2026-11-30'}]
    monkeypatch.setattr(comm_mod, 'analyze', lambda *a, **kw: fake_items)
    comm_runner.research()
    assert comm_runner.state['community_input_status'] == 'partial_inputs'
    assert comm_runner.state['research_status'] == 'partial'
    assert len(comm_runner.state['community_paper_leads']) == 1
    assert comm_runner.state['community_paper_leads'][0]['arxiv_id'] == '2611.35068'
    posts = post_contents(cfg, comm_runner.state)
    assert posts[0]['zh_cn']['title'] == 'Daily Research 群聊与 AI 资讯 2026-11-30'
    assert '今日资讯提及的论文线索' in str(posts[0])
    comm_runner.state['notification_status'] = 'sent'
    comm_runner.save()

    # Case 3: Late aihot arrives -> complete_inputs + pending_supplement -> ONE （补充版） without repeating wechat
    (drive_dir / 'aihot').mkdir(parents=True)
    aihot_body = "---\ndate: 2026-11-30\ncaptured_at: 2026-11-30T11:12:00+08:00\n---\n- 新开源多模态模型发布 https://github.com/example/model\n"
    (drive_dir / 'aihot/2026-11-30.json').write_text(json.dumps({
        'source': {'mode': 'aihot', 'date': '2026-11-30', 'file_id': 'f-ai', 'size': len(aihot_body), 'sha256': 'def'},
        'body': aihot_body,
    }), encoding='utf-8')
    sup_items = [{'title': 'AI 日报补充：开源多模态模型', 'summary': '新模型发布', 'topics': [cfg['topics'][0]['id']], 'verified_details': '', 'community_discussion': '', 'research_action': '跟踪评测', 'sources': [], 'url': '', 'date': '2026-11-30'}]
    monkeypatch.setattr(comm_mod, 'analyze', lambda *a, **kw: sup_items)
    comm_runner.research()
    assert comm_runner.state['community_input_status'] == 'complete_inputs'
    assert comm_runner.state['research_status'] == 'completed'
    assert 'pending_supplement' in comm_runner.state
    sup_posts = post_contents(cfg, comm_runner.state, corrected=True, edition_label='（补充版）', supplement_only=True)
    assert sup_posts[0]['zh_cn']['title'] == 'Daily Research 群聊与 AI 资讯 2026-11-30（补充版）'
    assert 'AI 日报补充：开源多模态模型' in str(sup_posts[0])
    assert '群聊热议多模态评估' not in str(sup_posts[0])


@pytest.mark.skipif(not Path('configs/materials/daily_research_digest.json').is_file(), reason='Requires private local config')
def test_live_dual_lane_configs_load_cleanly():
    paper = d.load_config(Path('configs/materials/daily_research_digest.json'))
    comm = d.load_config(Path('configs/materials/daily_research_community.json'))
    assert paper['pipeline_mode'] == 'papers'
    assert paper['instance_id'] == 'demo-research'
    assert 'arxiv-new-listings' in paper['sources']
    assert 'dive-into-genai' not in paper['sources']
    assert comm['pipeline_mode'] == 'community'
    assert comm['instance_id'] == 'demo-community'
    assert set(comm['sources']) == {'dive-into-genai', 'personal-ai-daily'}
    assert paper['report_dir'] != comm['report_dir']
    assert paper['lock_dir'] != comm['lock_dir']


def test_community_structured_format_grouping_and_schema(runner):
    import jsonschema
    from devtools.daily_research_publication import post_contents
    from devtools.daily_research_report import render_markdown

    schema = json.loads(Path('configs/prompts/daily_research_digest/community.schema.json').read_text(encoding='utf-8'))
    sample = {
        'daily_tldr': '今日两点信号：小米开源 4B 定位分割模型，群聊热议 Agentic RL 异步 rollout 的 staleness 问题。',
        'general_flashes': [{'tag': '行业动态', 'headline': '某大厂发布新一代推理芯片集群，单位 token 成本下降 40%。', 'evidence_ids': ['index-1']}],
        'items': [
            {
                'category': 'ai_news',
                'tag': '开源模型',
                'title': '小米开源 Xiaomi-Lens-0：4B 目标定位与分割模型',
                'summary': '基于 Qwen3.5-4B，支持目标定位、像素级分割与视觉推理，已开放权重与评测工具。',
                'topics': ['ocean'],
                'verified_details': '',
                'community_discussion': '',
                'research_action': '可作为 IQA Agent 的局部定位工具试用。',
                'evidence_ids': ['index-1'],
            },
            {
                'category': 'group_insight',
                'tag': '训练机制',
                'title': 'Agentic RL 异步 rollout 的 staleness 误差边界',
                'summary': '完全异步能减少 GPU 空泡，但长时程任务后段易出现策略陈旧导致的状态漂移。',
                'topics': ['ocean'],
                'verified_details': '',
                'community_discussion': '有观点认为按 staleness 分层加权优于统一丢弃阈值（未验证）。',
                'research_action': '实验记录 policy lag 与 horizon，避免只看吞吐。',
                'evidence_ids': ['group-1'],
            },
        ],
    }
    jsonschema.validate(sample, schema)

    cfg = json.loads(json.dumps(runner.config))
    cfg.update(
        pipeline_mode='community',
        instance_id='demo-community',
        project_name='Daily Research 群聊与 AI 资讯',
        topics=[{'id': 'ocean', 'name': 'IQA 与 Agentic', 'description': 'd'}],
    )
    state = d.initial_state(cfg, '2026-12-01')
    state.update(
        research_status='completed',
        community_tldr=sample['daily_tldr'],
        community_flashes=[{'tag': '行业动态', 'headline': '某大厂发布新一代推理芯片集群，单位 token 成本下降 40%。', 'url': 'https://example.org/chip', 'date': '2026-12-01'}],
        personal_digests={
            'dive-into-genai': {'mode': 'wechat', 'status': 'available', 'latest': {'date': '2026-12-01', 'generated_at': '2026-12-01T09:05:00+08:00'}, 'reports': []},
            'personal-ai-daily': {'mode': 'aihot', 'status': 'available', 'latest': {'date': '2026-12-01', 'generated_at': '2026-12-01T11:10:00+08:00'}, 'reports': []},
        },
        community_results=[
            {**sample['items'][0], 'date': '2026-12-01', 'url': 'https://example.org/lens', 'sources': [{'kind': 'fetched_page', 'date': '2026-12-01', 'url': 'https://example.org/lens'}]},
            {**sample['items'][1], 'date': '2026-12-01', 'url': '', 'sources': [{'kind': 'group_discussion', 'date': '2026-12-01'}]},
        ],
    )
    posts = post_contents(cfg, state)
    assert len(posts) == 1
    rows = posts[0]['zh_cn']['content']
    flat_texts = [''.join(el.get('text', '') for el in row) for row in rows]
    # Header + TL;DR + both grouped section banners present
    assert any('📌 今日速览' in t for t in flat_texts)
    assert any('一、AI 行业与开源热点' in t for t in flat_texts)
    assert any('二、Dive into GenAI 群聊精选' in t for t in flat_texts)
    assert any('三、泛 AI 大事件快讯' in t for t in flat_texts)
    assert any('【行业动态】某大厂发布新一代推理芯片集群' in t for t in flat_texts)
    # Title appears BEFORE its summary bullets and carries bold + [原文] link
    title_idx = next(i for i, t in enumerate(flat_texts) if '1. 【开源模型】小米开源 Xiaomi-Lens-0' in t)
    summary_idx = next(i for i, t in enumerate(flat_texts) if '• 核心进展：' in t)
    assert title_idx < summary_idx
    assert rows[title_idx][0].get('style') == ['bold']
    assert any(el.get('tag') == 'a' and el.get('href') == 'https://example.org/lens' for el in rows[title_idx])
    # Markdown community document omits paper-only boilerplate tables
    md = render_markdown(cfg, state)
    assert '一、AI 行业与开源热点' in md
    assert '二、Dive into GenAI 群聊精选' in md
    assert '仅摘要候选与待核验材料' not in md
    assert '进入原论文筛选' not in md


def test_papers_cool_venue_adapter_incremental_and_pdf_resolution():
    from devtools.daily_research_sources import (
        is_fresh_for_daily,
        papers_cool_venue_links,
        source_page,
    )

    assert papers_cool_venue_links('https://papers.cool/venue/abc123@OpenReview') == (
        'https://openreview.net/forum?id=abc123',
        'https://openreview.net/pdf?id=abc123',
    )
    assert papers_cool_venue_links('https://papers.cool/venue/2026.emnlp-main.1@ACL') == (
        'https://aclanthology.org/2026.emnlp-main.1/',
        'https://aclanthology.org/2026.emnlp-main.1.pdf',
    )
    assert papers_cool_venue_links('https://papers.cool/venue/Foo_Bar@CVPR2026@CVF') == (
        'https://openaccess.thecvf.com/content/CVPR2026/html/Foo_Bar_CVPR_2026_paper.html',
        'https://openaccess.thecvf.com/content/CVPR2026/papers/Foo_Bar_CVPR_2026_paper.pdf',
    )

    cvpr_atom = """<?xml version='1.0' encoding='UTF-8'?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <id>https://papers.cool/venue/CVPR</id>
  <title>CVPR.2026</title>
  <updated>2026-12-03T00:00:00+00:00</updated>
  <entry>
    <id>https://papers.cool/venue/Alpha_IQA@CVPR2026@CVF</id>
    <title>Fine-Grained Image Quality Assessment with Multimodal Distribution Ranking</title>
    <updated>2026-12-03T00:00:00+00:00</updated>
    <author><name>Alice Smith</name></author>
    <link href="https://papers.cool/venue/Alpha_IQA@CVPR2026@CVF"/>
    <summary>We propose pairwise ranking and fine-grained image quality assessment for MLLMs.</summary>
  </entry>
  <entry>
    <id>https://papers.cool/venue/Beta_Unrelated@CVPR2026@CVF</id>
    <title>3D Fluid Simulation for Underwater Acoustics</title>
    <updated>2026-12-03T00:00:00+00:00</updated>
    <author><name>Bob Lee</name></author>
    <link href="https://papers.cool/venue/Beta_Unrelated@CVPR2026@CVF"/>
    <summary>Acoustic propagation in ocean channels.</summary>
  </entry>
</feed>"""
    old_eccv_atom = """<?xml version='1.0' encoding='UTF-8'?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <id>https://papers.cool/venue/ECCV</id>
  <title>ECCV.2024</title>
  <entry>
    <id>https://papers.cool/venue/193@2024@ECCV</id>
    <title>Old Image Quality Paper</title>
    <updated>2026-12-03T00:00:00+00:00</updated>
    <link href="https://papers.cool/venue/193@2024@ECCV"/>
    <summary>Image quality assessment.</summary>
  </entry>
</feed>"""

    def fake_get(url):
        if '/CVPR/feed' in url:
            return cvpr_atom
        if '/ECCV/feed' in url:
            return old_eccv_atom
        raise AssertionError(f'Unexpected URL: {url}')

    source = {
        'id': 'papers-cool-venues',
        'kind': 'papers_cool_venue',
        'venues': ['ECCV', 'CVPR'],
        'max_candidates_per_venue': 10,
        'max_new_venues_per_run': 2,
        'min_year': 2026,
        'topic_terms': ['image quality assessment', 'multimodal', 'ranking'],
    }
    page1 = source_page(source, {}, '2026-12-03', fake_get)
    assert page1['done'] is True and page1['snapshot'] is True
    assert len(page1['rows']) == 1
    row0 = page1['rows'][0]
    assert row0['venue_edition'] == 'CVPR.2026'
    assert row0['pdf_url'].endswith('/Alpha_IQA_CVPR_2026_paper.pdf')
    assert is_fresh_for_daily(row0, '2026-12-03', 1, source_kind='papers_cool_venue') is True
    assert page1['next']['seen_editions'] == {'ECCV': 'ECCV.2024', 'CVPR': 'CVPR.2026'}

    # Second run with same editions emits 0 duplicate rows
    page2 = source_page(source, page1['next'], '2026-12-04', fake_get)
    assert page2['rows'] == []


def test_citation_extractor_and_bare_citation_resolver():
    from devtools.daily_research_citations import (
        extract_reference_index,
        prepare_deep_read_body,
        resolve_bare_citations,
    )

    body = (
        "## Page 1\nIntroduction text.\n\n"
        "References\n"
        "1. Wu, P., Xie, S.: V★: Guided visual search as a core mechanism in multimodal LLMs. In: CVPR (2024).\n"
        "13. Zheng, Z., et al.: DeepEyes: Incentivizing Thinking with Images via RL. In: ICLR (2026).\n"
        "22. Li, Z., et al.: Monkey: Image resolution and text label are important things for large multi-modal models. In: CVPR (2024).\n"
        "23. Xu, R., et al.: LLaVA-UHD: An LMM perceiving any aspect ratio and high-resolution images. In: ECCV (2024).\n"
        "24. Chen, L., et al.: FastV: An image is worth 1/2 tokens after layer 2. In: ECCV (2024).\n"
        "\nAppendix\n" + ("appendix noise " * 2000)
    )
    refs = extract_reference_index(body)
    assert len(refs) == 5
    assert 'Monkey' in refs[22] and '2024' in refs[22]
    assert 'LLaVA-UHD' in refs[23]

    raw_q2 = "高分辨率 MLLM 先分块编码 [22,23]，token 剪枝 [24]，以及 DeepEyes [13] 和 V* [1]。"
    cleaned = resolve_bare_citations(raw_q2, refs)
    assert "[22,23]" not in cleaned
    assert "[24]" not in cleaned
    assert "[13]" not in cleaned
    assert "[1]" not in cleaned
    assert "Monkey (2024)" in cleaned
    assert "LLaVA-UHD (2024)" in cleaned
    assert "FastV (2024)" in cleaned
    assert "DeepEyes" in cleaned and "V*" in cleaned

    trimmed = prepare_deep_read_body(body, 2000)
    assert "References" in trimmed and "LLaVA-UHD" in trimmed
