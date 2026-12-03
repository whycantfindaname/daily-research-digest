"""Local GPU ranking and remote embeddings with isolated vector spaces."""
from __future__ import annotations

import ast
import hashlib
import json
import math
import shlex
import struct
import time
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection, HTTPException
from math import ceil
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from .daily_research_digest import CallError, ResearchDeadline, now, read_json, write_json

DEFAULT_RERANK_INSTRUCT = (
    "Judge whether the paper's main research contribution or dataset falls under the Topic Scope below. "
    "Follow the Exclusions strictly: merely sharing the broad field or mentioning a term in passing does not count."
)


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        raise ValueError('Cannot compare vectors from different dimensions')
    denominator = math.sqrt(sum(x * x for x in a) * sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / denominator if denominator else 0.0


def load_npy_float32(path: Path) -> list[list[float]]:
    """Read a 2D C-contiguous little-endian float32 .npy array without requiring NumPy."""
    with path.open('rb') as handle:
        if handle.read(6) != b'\x93NUMPY':
            raise ValueError(f'Not a NumPy .npy file: {path}')
        major, _minor = struct.unpack('BB', handle.read(2))
        if major not in (1, 2):
            raise ValueError(f'Unsupported .npy version {major}: {path}')
        hlen = struct.unpack('<H' if major == 1 else '<I', handle.read(2 if major == 1 else 4))[0]
        header = ast.literal_eval(handle.read(hlen).decode('latin1').strip())
        if header.get('descr') != '<f4' or header.get('fortran_order'):
            raise ValueError(f'Unsupported .npy dtype/order {header}: {path}')
        shape = header.get('shape')
        if not isinstance(shape, tuple) or len(shape) != 2:
            raise ValueError(f'Expected 2D .npy vector table, got {shape}: {path}')
        rows, cols = shape
        raw = handle.read()
    expected = rows * cols * 4
    if len(raw) != expected:
        raise ValueError(f'Truncated .npy data in {path}: got {len(raw)} bytes, expected {expected}')
    fmt = f'<{cols}f'
    stride = cols * 4
    return [list(struct.unpack_from(fmt, raw, idx * stride)) for idx in range(rows)]


class GpuWorkerCommandFailed(CallError):
    """An accepted GPU worker command returned a nonzero exit status."""


class Ranking:
    def __init__(self, runner, *, keep_gpu_for_run: bool = False, config: dict | None = None):
        self.runner = runner
        self.config = runner.config['ranking'] if config is None else config
        self.backend = self.config.get('backend', 'siliconflow')
        self.model = self.config.get('embedding_model', 'Qwen/Qwen3-Embedding-8B')
        self.dimensions = int(self.config.get('dimensions', 4096))
        self.events = runner.state.setdefault('service_calls', [])
        self.keep_gpu_for_run = keep_gpu_for_run
        self.gpu_worker: dict | None = None
        self.gpu_worker_prepared = False
        self.gpu_request_number = 0
        self.embedding_fallback: Ranking | None = None
        if self.backend == 'local_gpu':
            default_vec = Path(runner.config['v2_state_dir']) / 'vectors' / self.model.replace('/', '_') / str(self.dimensions) / self.config.get('revision', 'local-current')
            default_rerank = Path(runner.config['v2_state_dir']) / 'rerank' / self.config.get('reranking_model', 'Qwen/Qwen3-Reranker-8B').replace('/', '_')
            self.cache = Path(self.config.get('embedding_store') or default_vec).expanduser()
            self.rerank_store = Path(self.config.get('rerank_store') or default_rerank).expanduser()
            self.gpu_worker_receipt = self.cache / 'gpu-worker.json'
            self.key = ''
            self.url = ''
            return
        if self.backend == 'openai_compatible':
            self.key = self._marketplace_key()
            self.url = self.config['embedding_url']
            self.cache = Path(runner.config['v2_state_dir']) / 'vectors' / self.model / str(self.dimensions) / self.config['revision']
            return
        reference = self.config.get('credential_config')
        if not reference:
            payload = json.loads(runner.call([runner.config['smart_search'], 'config', 'path', '--format', 'json'], 'ranking-config-path'))
            reference = payload.get('config_file') or payload.get('config_path') or payload.get('path') or payload.get('data', {}).get('path')
        if not reference:
            raise CallError('Smart Search did not return a credential config path')
        credentials = read_json(Path(reference))
        self.key = credentials[self.config.get('key_field', 'INTENT_EMBEDDING_API_KEY')]
        self.url = credentials[self.config.get('url_field', 'INTENT_EMBEDDING_API_URL')]
        self.model = self.config.get('embedding_model') or credentials['INTENT_EMBEDDING_MODEL']
        self.cache = Path(runner.config['v2_state_dir']) / 'vectors' / self.model.replace('/', '_') / str(self.dimensions) / self.config.get('revision', 'provider-current')

    def _marketplace_key(self) -> str:
        reference = Path(self.config['credential_env_file']).expanduser()
        for line in reference.read_text(encoding='utf-8').splitlines():
            field, separator, value = line.strip().removeprefix('export ').partition('=')
            if separator and field.strip() == self.config.get('api_key_env', 'EMBEDDING_API_KEY'):
                values = shlex.split(value, comments=True)
                if len(values) == 1 and values[0]:
                    return values[0]
                break
        raise CallError('Model Square credential variable is missing or empty')

    def _marketplace_post(self, request: Request, timeout: float) -> dict:
        proxy = urlsplit(self.config['http_proxy'])
        target = urlsplit(request.full_url)
        if target.scheme != 'https':
            raise CallError('Model Square requires HTTPS')
        connection = HTTPSConnection(proxy.hostname, proxy.port, timeout=timeout)
        connection.set_tunnel(target.hostname, target.port or 443)
        try:
            connection.request('POST', target.path, request.data, dict(request.header_items()))
            response = connection.getresponse()
            if response.status != 200:
                raise HTTPError(request.full_url, response.status, response.reason, response.headers, None)
            return json.load(response)
        finally:
            connection.close()

    def post(self, url: str, payload: dict, stage: str) -> dict:
        began = time.monotonic()
        event = {'stage': stage, 'model': payload['model'], 'started_at': now(), 'input_count': len(payload.get('input', payload.get('documents', []))), 'status': 'running'}
        self.events.append(event)
        self.runner.save()
        request = Request(url, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.key})
        try:
            timeout = self.runner.research_timeout()
            if self.backend == 'openai_compatible':
                result = self._marketplace_post(request, timeout)
            else:
                with urlopen(request, timeout=timeout) as response:
                    result = json.load(response)
            event.update(status='success', usage=result.get('usage') or result.get('tokens') or result.get('meta', {}).get('tokens'), elapsed_seconds=time.monotonic() - began)
            return result
        except (OSError, HTTPException, ValueError, CallError) as exc:
            detail = f'HTTP {exc.code}' if isinstance(exc, HTTPError) else type(exc).__name__
            event.update(status='failed', error=detail, elapsed_seconds=time.monotonic() - began)
            raise CallError(stage + ': vector service failed (' + detail + ')') from exc
        finally:
            self.runner.save()

    def gpu_call(self, stage: str, operation: str, *, timeout: float | None = None, **fields) -> dict:
        request = {'operation': operation, **fields}
        result = self.runner.call(
            [self.config['gpu_control']], f'{stage}-gpu-{operation}',
            stdin=json.dumps(request, ensure_ascii=False), timeout=timeout,
        )
        return json.loads(result)

    def wait_local_job(self, stage: str, allocation: dict) -> dict:
        while allocation['state'] != 'released':
            time.sleep(self.runner.research_timeout(5))
            allocation = self.gpu_call(stage, 'reconcile', allocation_id=allocation['id'])
        return allocation

    def recover_local_job(self, stage: str, store: Path) -> None:
        receipt_path = store / 'gpu-allocation.json'
        receipt = read_json(receipt_path)
        if receipt is None:
            return
        allocation = self.gpu_call(stage, 'reconcile', allocation_id=receipt['allocation_id'])
        if allocation['state'] == 'reserved':
            # A process interrupted before start has left an unused reservation.
            response = self.gpu_call(
                stage, 'cancel_reservation',
                request_id=receipt['allocation_id'] + '-cancel',
                allocation_id=receipt['allocation_id'],
            )
            allocation = response['allocation']
        allocation = self.wait_local_job(stage, allocation)
        runtime = allocation.get('runtime') or {}
        self.events.append({
            'stage': stage, 'status': 'recovered', 'at': now(),
            'gpu_allocation_id': allocation['id'], 'gpu_state': allocation['state'],
            'returncode': runtime.get('returncode'), 'runtime_log': runtime.get('log'),
        })
        self.runner.save()
        receipt_path.unlink()

    def reserve_local_gpu(self, stage: str) -> tuple[dict, str, str, str]:
        rejected = []
        for target in [self.config, *self.config.get('gpu_fallbacks', [])]:
            node = target['gpu_node_id']
            gpu_id = int(target['gpu_id'])
            gpu_python = target['gpu_python']
            try:
                observed = self.gpu_call(stage, 'probe', node_id=node)
            except CallError as exc:
                rejected.append(str(exc))
                continue
            gpu_uuid = next(
                (key for key, device in observed['devices'].items() if device['index'] == gpu_id and not device['busy']),
                None,
            )
            if gpu_uuid is None:
                rejected.append(f'GPU {gpu_id} on {node} is unavailable')
                continue
            allocation_id = 'daily-ranking-' + uuid4().hex
            try:
                response = self.gpu_call(
                    stage, 'reserve', request_id=allocation_id, node_id=node,
                    incarnation=observed['incarnation'], gpus=[gpu_uuid],
                    owner={
                        'agent': 'daily-research', 'meta': 'cpu', 'project': 'daily-research-digest',
                        'session': self.runner.state['run_id'], 'task': stage,
                    },
                    expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                )
            except CallError as exc:
                # Only an explicit rejection proves the controller made no reservation.
                try:
                    receipt = read_json(exc.stdout_path) if exc.stdout_path else None
                except (OSError, ValueError):
                    receipt = None
                error = receipt.get('error') if isinstance(receipt, dict) else None
                if not isinstance(error, str) or not error.startswith('GPU allocation conflict with '):
                    raise
                rejected.append(f'GPU {gpu_id} on {node}: {error}; {exc}')
                continue
            return response['allocation'], node, gpu_uuid, gpu_python
        raise CallError(f'{stage}: no configured GPU could be reserved: ' + '; '.join(rejected))

    def close_gpu_worker(self) -> None:
        if self.backend != 'local_gpu' or not self.keep_gpu_for_run:
            return
        receipt = read_json(self.gpu_worker_receipt)
        if receipt is None:
            return
        (Path(receipt['work']) / 'stop').touch()
        allocation_id = receipt['allocation_id']
        until = time.monotonic() + 35
        allocation = self.gpu_call('ranking_worker', 'reconcile', allocation_id=allocation_id, timeout=10)
        if allocation['state'] == 'reserved':
            allocation = self.gpu_call('ranking_worker', 'cancel_reservation', allocation_id=allocation_id,
                                       request_id=allocation_id + '-cancel', timeout=10)['allocation']
        while allocation['state'] != 'released':
            if time.monotonic() >= until:
                raise CallError(f'GPU worker {allocation_id} is still {allocation["state"]}; release has not been confirmed')
            time.sleep(2)
            allocation = self.gpu_call('ranking_worker', 'reconcile', allocation_id=allocation_id, timeout=10)
        self.events.append({'stage': 'ranking_worker', 'status': 'released', 'at': now(),
                            'gpu_allocation_id': allocation_id, 'gpu_state': allocation['state']})
        self.gpu_worker_receipt.unlink()
        self.gpu_worker = None
        self.runner.save()

    def start_gpu_worker(self, stage: str) -> dict:
        self.runner.ensure_research_deadline()
        deadline = datetime.fromisoformat(self.runner.state['research_deadline'])
        script = self.runner.prompt_directory.parent / 'code' / 'daily_research_ranking_worker.py'
        allocation, node, gpu_uuid, gpu_python = self.reserve_local_gpu(stage)
        work = self.runner.work / 'ranking-gpu' / allocation['id']
        work.mkdir(parents=True)
        receipt = {'allocation_id': allocation['id'], 'work': str(work), 'gpu_node_id': node, 'gpu_uuid': gpu_uuid}
        # The worker may survive a disconnected coordinator; save the stop path before start.
        write_json(self.gpu_worker_receipt, receipt)
        seconds = ceil((deadline - datetime.now(timezone.utc)).total_seconds())
        if seconds <= 0:
            raise ResearchDeadline('No research time remains for the ranking worker')
        self.gpu_call(
            'ranking_worker', 'start', request_id=allocation['id'] + '-start',
            allocation_id=allocation['id'], cwd=str(work),
            argv=['/usr/bin/env', 'HF_HUB_OFFLINE=1', 'TRANSFORMERS_OFFLINE=1',
                  '/usr/bin/timeout', '--kill-after=10s', f'{seconds}s', gpu_python, str(script), str(work)],
        )
        return receipt

    def run_gpu_worker_job(self, stage: str, store: Path, args: list[str], event: dict) -> None:
        if self.gpu_worker is None:
            self.gpu_worker = self.start_gpu_worker(stage)
        receipt = self.gpu_worker
        self.gpu_request_number += 1
        prefix = Path(receipt['work']) / f'{self.gpu_request_number:04d}'
        event.update(gpu_allocation_id=receipt['allocation_id'], gpu_node_id=receipt['gpu_node_id'],
                     gpu_uuid=receipt['gpu_uuid'], runtime_log=str(prefix.with_suffix('.log')))
        self.runner.save()
        remaining = self.runner.remaining_research_seconds()
        if remaining <= 0:
            raise ResearchDeadline('No discovery time remains for GPU ranking')
        write_json(prefix.with_suffix('.request.json'), {'cwd': str(store.absolute()), 'args': args,
                                                        'deadline': time.time() + remaining})
        next_check = time.monotonic() + 10
        while (result := read_json(prefix.with_suffix('.result.json'))) is None:
            if time.monotonic() >= next_check:
                allocation = self.gpu_call('ranking_worker', 'reconcile', allocation_id=receipt['allocation_id'])
                if allocation['state'] == 'released' and not prefix.with_suffix('.result.json').exists():
                    raise CallError(f'{stage}: GPU worker {allocation["id"]} exited before delivering a result; evidence {prefix}')
                next_check = time.monotonic() + 10
            time.sleep(self.runner.research_timeout(1))
        event['returncode'] = result['returncode']
        if result['returncode'] != 0:
            raise GpuWorkerCommandFailed(f'{stage}: worker command exit {result["returncode"]}; evidence {prefix}')

    def run_local_job(self, stage: str, model_name: str, count: int, store: Path, args: list[str]) -> None:
        began = time.monotonic()
        event = {'stage': stage, 'model': model_name, 'started_at': now(), 'input_count': count, 'status': 'running'}
        self.events.append(event)
        self.runner.save()
        receipt_path = store / 'gpu-allocation.json'
        try:
            if self.keep_gpu_for_run:
                self.run_gpu_worker_job(stage, store, args, event)
                event.update(status='success', elapsed_seconds=time.monotonic() - began)
                return
            allocation, node, gpu_uuid, gpu_python = self.reserve_local_gpu(stage)
            # Persist before start: the worker can outlive this runner or its SSH call.
            write_json(receipt_path, {'allocation_id': allocation['id']})
            event.update(gpu_allocation_id=allocation['id'], gpu_node_id=node, gpu_uuid=gpu_uuid)
            self.runner.save()
            budget = self.runner.config['research_budget_minutes']['weekly' if self.runner.state['weekly'] else 'daily']
            worker_seconds = max(1, int(self.runner.research_timeout(budget * 60)))
            response = self.gpu_call(
                stage, 'start', request_id=allocation['id'] + '-start',
                allocation_id=allocation['id'], cwd=str(store.absolute()),
                argv=[
                    '/usr/bin/env', 'HF_HUB_OFFLINE=1', 'TRANSFORMERS_OFFLINE=1',
                    '/usr/bin/timeout', '--kill-after=10s', f'{worker_seconds}s',
                    gpu_python, *args,
                ],
            )
            allocation = self.wait_local_job(stage, response.get('allocation', response))
            runtime = allocation.get('runtime') or {}
            event.update(gpu_state=allocation['state'], returncode=runtime.get('returncode'), runtime_log=runtime.get('log'))
            receipt_path.unlink()
            if runtime.get('returncode') != 0:
                raise CallError(f'{stage}: allocation {allocation["id"]} ended without successful execution')
            event.update(status='success', elapsed_seconds=time.monotonic() - began)
        except (CallError, ResearchDeadline, OSError, ValueError, KeyError) as exc:
            event.update(status='failed', error=str(exc), elapsed_seconds=time.monotonic() - began)
            raise
        finally:
            self.runner.save()

    def _vectors_local_gpu(self, texts: list[str]) -> list[list[float]]:
        self.cache.mkdir(parents=True, exist_ok=True)
        if not self.keep_gpu_for_run:
            self.recover_local_job('local_embed', self.cache)
        elif not self.gpu_worker_prepared:
            self.close_gpu_worker()
            self.recover_local_job('local_embed', self.cache)
            self.recover_local_job('local_rerank', self.rerank_store)
            self.gpu_worker_prepared = True
        index_path = self.cache / 'index.json'
        vec_path = self.cache / 'vectors.npy'
        index = read_json(index_path, {'shas': []})
        shas = index.get('shas', [])
        vecs = load_npy_float32(vec_path) if vec_path.exists() else []
        if len(vecs) != len(shas):
            raise CallError('Local GPU embedding cache index and vector rows differ')
        pos = {sha: i for i, sha in enumerate(shas)}
        keys = [hashlib.sha256(text.encode('utf-8')).hexdigest() for text in texts]
        seen_missing: set[str] = set()
        todo: list[dict[str, str]] = []
        for sha, text in zip(keys, texts):
            if sha not in pos and sha not in seen_missing:
                seen_missing.add(sha)
                todo.append({'sha': sha, 'text': text})
        if todo:
            pending_path = self.cache / 'pending.jsonl'
            pending_path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in todo) + '\n', encoding='utf-8')
            embed_script = self.config.get('embed_script', 'scripts/embed_local.py')
            model_path = self.config.get('embedding_model_path', 'Qwen/Qwen3-Embedding-8B')
            self.run_local_job('local_embed', self.model, len(todo), self.cache, [embed_script, '--store', str(self.cache), '--model', model_path, '--pooling', self.config.get('pooling', 'last')])
            index = read_json(index_path, {'shas': []})
            shas = index.get('shas', [])
            vecs = load_npy_float32(vec_path)
            if len(vecs) != len(shas):
                raise CallError('Local GPU embedding cache index and vector rows differ')
            pos = {sha: i for i, sha in enumerate(shas)}
        self.events.append({'stage': 'vector_cache', 'model': self.model, 'dimension': self.dimensions, 'hits': len(texts) - len(todo), 'misses': len(todo), 'at': now()})
        self.runner.save()
        out = []
        for sha in keys:
            if sha not in pos:
                raise CallError('Local GPU embedding failed to populate vector for key ' + sha[:12])
            vector = vecs[pos[sha]]
            if len(vector) != self.dimensions or any(not math.isfinite(x) for x in vector):
                raise CallError('Embedding dimension/value differs from configured vector space')
            out.append(vector)
        return out

    def vectors(self, texts: list[str]) -> list[list[float]]:
        if self.backend == 'local_gpu':
            return self._vectors_local_gpu(texts)
        paths = [self.cache / (hashlib.sha256(text.encode()).hexdigest() + '.json') for text in texts]
        values = [read_json(path) for path in paths]
        missing = [i for i, value in enumerate(values) if value is None]
        batch = int(self.config.get('embedding_batch_size', 32))
        for offset in range(0, len(missing), batch):
            indices = missing[offset:offset + batch]
            result = self.post(self.url, {'model': self.model, 'input': [texts[i] for i in indices], 'dimensions': self.dimensions, 'encoding_format': 'float'}, 'embedding')
            rows = result['data']
            if sorted(row['index'] for row in rows) != list(range(len(indices))):
                raise CallError('Embedding response indices incomplete')
            for row in rows:
                vector = row['embedding']
                if len(vector) != self.dimensions or any(not isinstance(x, (int, float)) or not math.isfinite(x) for x in vector):
                    raise CallError('Embedding dimension/value differs from configured vector space')
                i = indices[row['index']]
                values[i] = {'model': self.model, 'dimension': self.dimensions, 'input': texts[i], 'vector': vector}
                write_json(paths[i], values[i])
        self.events.append({'stage': 'vector_cache', 'model': self.model, 'dimension': self.dimensions, 'hits': len(texts) - len(missing), 'misses': len(missing), 'at': now()})
        self.runner.save()
        if any(value['model'] != self.model or value['dimension'] != self.dimensions or value['input'] != text for value, text in zip(values, texts)):
            raise CallError('Cached vector does not match its space/input')
        return [value['vector'] for value in values]

    def _rerank_local_gpu(self, keys: list[str], documents: list[str], profiles: list[dict], vectors: list[list[float]], *, embedding: Ranking) -> list[str]:
        candidates = self.runner.state['candidates']
        instruct = self.config.get('rerank_instruct', DEFAULT_RERANK_INSTRUCT)
        rerank_model = self.config.get('reranking_model', 'Qwen/Qwen3-Reranker-8B')
        self.rerank_store.mkdir(parents=True, exist_ok=True)
        if not self.keep_gpu_for_run:
            self.recover_local_job('local_rerank', self.rerank_store)
        scores_path = self.rerank_store / 'scores.json'
        scores = read_json(scores_path, {})
        pair_keys: dict[tuple[int, int], str] = {}
        todo: list[dict[str, str]] = []
        seen: set[str] = set()
        for p_idx, profile in enumerate(profiles):
            query = profile.get('rerank_query') or profile['text']
            for d_idx, doc in enumerate(documents):
                sha = hashlib.sha256((instruct + '\0' + query + '\0' + doc).encode('utf-8')).hexdigest()
                pair_keys[(p_idx, d_idx)] = sha
                if sha not in scores and sha not in seen:
                    seen.add(sha)
                    todo.append({'key': sha, 'instruct': instruct, 'query': query, 'doc': doc})
        if todo:
            pending_path = self.rerank_store / 'pending.jsonl'
            pending_path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in todo) + '\n', encoding='utf-8')
            rerank_script = self.config.get('rerank_script', 'scripts/rerank_local.py')
            model_path = self.config.get('reranking_model_path', 'Qwen/Qwen3-Reranker-8B')
            self.run_local_job('local_rerank', rerank_model, len(todo), self.rerank_store, [rerank_script, '--store', str(self.rerank_store), '--model', model_path])
            scores = read_json(scores_path, {})
        for p_idx, profile in enumerate(profiles):
            for d_idx, key in enumerate(keys):
                sha = pair_keys[(p_idx, d_idx)]
                if sha not in scores:
                    raise CallError('Local GPU reranker did not score pair ' + sha[:12])
                score = float(scores[sha])
                if not math.isfinite(score):
                    raise CallError('Reranker returned nonfinite score')
                candidates[key].setdefault('ranking', {})[profile['id']] = {
                    'similarity': cosine(vectors[p_idx], vectors[len(profiles) + d_idx]),
                    'rerank': score,
                    'profile_revision': profile['revision'],
                    'model': embedding.model,
                    'dimensions': embedding.dimensions,
                    'reranking_model': rerank_model,
                }
        return sorted(keys, key=lambda key: max(value['rerank'] for value in candidates[key]['ranking'].values()), reverse=True)

    def rank(self, keys: list[str], profiles: list[dict]) -> list[str]:
        candidates = self.runner.state['candidates']
        documents = [candidates[key]['title'] + '\n' + candidates[key].get('summary', '') for key in keys]
        texts = [p['text'] for p in profiles] + documents
        embedding = self.embedding_fallback or self
        try:
            vectors = embedding.vectors(texts)
        except GpuWorkerCommandFailed as exc:
            fallback = self.config.get('embedding_fallback')
            if fallback is None:
                raise
            self.embedding_fallback = embedding = Ranking(self.runner, config=fallback)
            self.events.append({'stage': 'embedding_fallback', 'model': embedding.model, 'reason': str(exc), 'at': now()})
            vectors = embedding.vectors(texts)
        if self.backend == 'local_gpu':
            return self._rerank_local_gpu(keys, documents, profiles, vectors, embedding=embedding)
        for number, profile in enumerate(profiles):
            result = self.post(self.url.rsplit('/', 1)[0] + '/rerank', {'model': self.config['reranking_model'], 'query': profile['text'], 'documents': documents, 'return_documents': False, 'top_n': len(documents)}, 'rerank')
            rows = result['results']
            if sorted(row['index'] for row in rows) != list(range(len(keys))):
                raise CallError('Reranker did not score every candidate in this batch')
            for row in rows:
                i = row['index']
                score = float(row['relevance_score'])
                if not math.isfinite(score):
                    raise CallError('Reranker returned nonfinite score')
                candidates[keys[i]].setdefault('ranking', {})[profile['id']] = {'similarity': cosine(vectors[number], vectors[len(profiles) + i]), 'rerank': score, 'profile_revision': profile['revision'], 'model': self.model, 'dimensions': self.dimensions, 'reranking_model': self.config['reranking_model']}
        return sorted(keys, key=lambda key: max(value['rerank'] for value in candidates[key]['ranking'].values()), reverse=True)

    def rank_pool(self, keys: list[str], profiles: list[dict], *, rerank_top_k: int = 120) -> list[str]:
        """Global single-pass embedding across all keys, then local GPU reranking on top-K by cosine similarity."""
        if not keys:
            return []
        if self.backend != 'local_gpu' or len(keys) <= rerank_top_k:
            return self.rank(keys, profiles)
        candidates = self.runner.state['candidates']
        documents = [candidates[key]['title'] + '\n' + candidates[key].get('summary', '') for key in keys]
        texts = [p['text'] for p in profiles] + documents
        embedding = self.embedding_fallback or self
        try:
            vectors = embedding.vectors(texts)
        except GpuWorkerCommandFailed as exc:
            fallback = self.config.get('embedding_fallback')
            if fallback is None:
                raise
            self.embedding_fallback = embedding = Ranking(self.runner, config=fallback)
            self.events.append({'stage': 'embedding_fallback', 'model': embedding.model, 'reason': str(exc), 'at': now()})
            vectors = embedding.vectors(texts)

        # Score cosine similarity for all candidates in one pass (pure CPU math on cached vectors)
        rerank_model = self.config.get('reranking_model', 'Qwen/Qwen3-Reranker-8B')
        sim_by_key: dict[str, float] = {}
        for d_idx, key in enumerate(keys):
            best_sim = -1.0
            for p_idx, profile in enumerate(profiles):
                sim = cosine(vectors[p_idx], vectors[len(profiles) + d_idx])
                best_sim = max(best_sim, sim)
                candidates[key].setdefault('ranking', {})[profile['id']] = {
                    'similarity': sim,
                    'rerank': 0.0,
                    'profile_revision': profile['revision'],
                    'model': embedding.model,
                    'dimensions': embedding.dimensions,
                    'reranking_model': rerank_model,
                }
            sim_by_key[key] = best_sim

        ordered_by_sim = sorted(keys, key=lambda k: sim_by_key[k], reverse=True)
        top_keys = ordered_by_sim[:rerank_top_k]
        tail_keys = ordered_by_sim[rerank_top_k:]

        # Build aligned vectors subset [profiles..., top_docs...] for single reranker pass
        idx_map = {k: i for i, k in enumerate(keys)}
        top_docs = [documents[idx_map[k]] for k in top_keys]
        top_vecs = list(vectors[:len(profiles)]) + [vectors[len(profiles) + idx_map[k]] for k in top_keys]
        reranked_top = self._rerank_local_gpu(top_keys, top_docs, profiles, top_vecs, embedding=embedding)
        return reranked_top + tail_keys
