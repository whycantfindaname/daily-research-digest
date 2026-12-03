"""Receipt-first multipart Feishu publication; no blind resend of unknown writes."""
from __future__ import annotations

import json
import re
import shutil
import uuid
from pathlib import Path

from .daily_research_digest import CallError, lark_command, now, read_json

# Official im/v1/message/create: rich-text request bodies are limited to 30 KB.
# Count UTF-8 and the outer JSON string escaping, not just displayed characters.
LARK_POST_REQUEST_BYTES = 30_000


def request_bytes(content: dict, receive_id: str) -> int:
    return len(json.dumps({'receive_id': receive_id, 'msg_type': 'post', 'content': json.dumps(content, ensure_ascii=False), 'uuid': '0' * 36}, ensure_ascii=False).encode('utf-8'))


def post_contents(config: dict, state: dict, image_keys: dict | None = None, *, corrected: bool = False, edition_label: str | None = None, supplement_only: bool = False) -> list[dict]:
    """Offline native payload preview; pack full papers before using continuations."""
    from .daily_research_report import delivery_sections
    base_name = config.get('project_name') or config.get('instance_id') or '每日研究'
    mode = config.get('pipeline_mode')
    if mode == 'community':
        title = base_name + ' ' + state['date']
    elif mode == 'papers':
        title = base_name + ' ' + state['date'] + ' 论文深读日报'
    else:
        title = base_name + ' ' + state['date'] + ' 研究日报'
    if edition_label:
        title += edition_label
    elif corrected:
        title += '（格式修订版）'
    receive_id = config['notification']['receive_id']
    sections = delivery_sections(config, state, image_keys, supplement_only=supplement_only)

    def _make_payload(msg_title: str, msg_rows: list) -> dict:
        return {'zh_cn': {'title': msg_title, 'content': msg_rows}}

    if any(section.get('standalone') for section in sections):
        messages: list[dict] = []
        pending_rows: list = []

        def flush_pending() -> None:
            nonlocal pending_rows
            if pending_rows:
                messages.append(_make_payload(title, pending_rows))
                pending_rows = []

        def pack_standalone(sec: dict) -> list[dict]:
            sec_title = title + (sec.get('message_suffix') or '')
            if request_bytes(_make_payload(sec_title, sec['rows']), receive_id) <= LARK_POST_REQUEST_BYTES:
                return [_make_payload(sec_title, sec['rows'])]
            header = sec.get('title_row')
            # Split cleanly across semantic groups (and by individual rows only if a single group still exceeds 30 KB).
            max_sub = max(len(sec['groups']), len(sec['rows']), 2)
            pack_title = sec_title + f'（续 {max_sub}/{max_sub}）'
            raw_units: list[list] = []
            for group in sec['groups']:
                unit = ([header] if header and group and group[0] != header else []) + group
                if request_bytes(_make_payload(pack_title, unit), receive_id) <= LARK_POST_REQUEST_BYTES:
                    raw_units.append(unit)
                else:
                    # Sub-split oversized single Q-section along row boundaries without breaking other papers.
                    chunk: list = [header] if header else []
                    for row in group:
                        if header and row == header and chunk == [header]:
                            continue
                        if len(chunk) > (1 if header else 0) and request_bytes(_make_payload(pack_title, chunk + [row]), receive_id) > LARK_POST_REQUEST_BYTES:
                            raw_units.append(chunk)
                            chunk = ([header] if header else []) + [row]
                        else:
                            chunk.append(row)
                    if chunk:
                        if request_bytes(_make_payload(pack_title, chunk), receive_id) > LARK_POST_REQUEST_BYTES:
                            raise ValueError('One paper section exceeds the Lark 30 KB request limit; saved report remains complete')
                        raw_units.append(chunk)
            sub_batches: list[list] = []
            cur: list = []
            for unit in raw_units:
                # Strip duplicate leading header when appending into an already-started batch of the same paper
                add_rows = unit[1:] if (cur and header and unit and unit[0] == header) else unit
                if cur and request_bytes(_make_payload(pack_title, cur + add_rows), receive_id) > LARK_POST_REQUEST_BYTES:
                    sub_batches.append(cur)
                    cur = list(unit)
                else:
                    cur.extend(add_rows)
            if cur:
                sub_batches.append(cur)
            if len(sub_batches) == 1:
                return [_make_payload(sec_title, sub_batches[0])]
            return [
                _make_payload(f'{sec_title}（续 {idx}/{len(sub_batches)}）', batch)
                for idx, batch in enumerate(sub_batches, 1)
            ]

        for section in sections:
            if section.get('standalone'):
                flush_pending()
                messages.extend(pack_standalone(section))
            else:
                unit = section['rows']
                if pending_rows and request_bytes(_make_payload(title, pending_rows + unit), receive_id) > LARK_POST_REQUEST_BYTES:
                    flush_pending()
                pending_rows.extend(unit)
        flush_pending()
        return messages

    # Each semantic group can become a message, including continued papers.
    # Reserve both indices at that upper bound before checking provider bytes.
    max_parts = sum(len(section['groups']) for section in sections)
    packing_title = title + f'（{max_parts}/{max_parts}）'

    def content(rows):
        return _make_payload(packing_title, rows)

    batches: list[list] = []
    rows: list = []
    for section in sections:
        units = [section['rows']]
        if request_bytes(content(section['rows']), receive_id) > LARK_POST_REQUEST_BYTES:
            # A long paper may continue at a semantic boundary. Method and figure
            # share one group, and each continuation identifies the same paper.
            header = section.get('title_row')
            units = [([header] if header and group[0] != header else []) + group for group in section['groups']]
        for unit in units:
            if request_bytes(content(unit), receive_id) > LARK_POST_REQUEST_BYTES:
                raise ValueError('One paper section exceeds the Lark 30 KB request limit; saved report remains complete')
            if rows and request_bytes(content(rows + unit), receive_id) > LARK_POST_REQUEST_BYTES:
                batches.append(rows)
                rows = []
            rows.extend(unit)
    if rows:
        batches.append(rows)
    return [{'zh_cn': {'title': title + (f'（{index}/{len(batches)}）' if len(batches) > 1 else ''), 'content': batch}} for index, batch in enumerate(batches, 1)]


def saved_receipt(runner, label: str) -> dict | None:
    for path in sorted(runner.logs.glob('*-' + label + '.stdout'), reverse=True):
        try:
            receipt = read_json(path)
            if receipt.get('ok') is True:
                return receipt
        except (ValueError, AttributeError):
            continue
    return None


def upload(runner, parts: dict, name: str, path: Path, image: bool) -> str:
    part = parts.setdefault(name, {'status': 'pending', 'path': str(path)})
    path = Path(part['path'])
    field = 'image_key' if image else 'file_key'
    if part.get(field):
        return part[field]
    label = 'upload-' + name
    receipt = saved_receipt(runner, label)
    if receipt is None:
        folder = runner.work / 'publication'
        folder.mkdir(exist_ok=True)
        destination = folder / (name + path.suffix)
        shutil.copy2(path, destination)
        relative = str(destination.relative_to(runner.work))
        if image:
            argv = [*lark_command(runner.config), 'im', 'images', 'create', '--as', 'bot', '--data', json.dumps({'image_type': 'message'}), '--file', 'image=' + relative, '--format', 'json']
        else:
            # 1.0.61 lacks typed im.files; api multipart shape was dry-run verified.
            argv = [*lark_command(runner.config), 'api', 'POST', '/open-apis/im/v1/files', '--as', 'bot', '--data', json.dumps({'file_type': 'stream', 'file_name': path.name}), '--file', 'file=' + relative, '--format', 'json']
        part.update(status='uploading', started_at=now())
        runner.save()
        receipt = json.loads(runner.call(argv, label))
    if receipt.get('ok') is not True or not receipt.get('data', {}).get(field):
        raise CallError('Upload returned no ' + field)
    part.update(status='uploaded', receipt=receipt, **{field: receipt['data'][field]})
    runner.save()
    return part[field]


def same_content(body: dict, part: dict) -> bool:
    expected = part['content']
    if body == expected:
        return True
    # Lark readback unwraps a single localized post; retain exact title/rows.
    return part.get('msg_type') == 'post' and set(expected) == {'zh_cn'} and body == expected['zh_cn']


def reconcile(runner, part: dict, label: str) -> bool:
    receipt = saved_receipt(runner, label)
    if receipt and receipt.get('data', {}).get('message_id'):
        part.update(status='sent', receipt=receipt, **receipt['data'])
        runner.save()
        return True
    target = read_json(Path(runner.config['report_dir']) / '.notification-target.json', {})
    chat = part.get('chat_id') or runner.state.get('chat_id') or (target.get('chat_id') if target.get('receive_id') == runner.config['notification']['receive_id'] else None)
    if not chat:
        return False
    token = ''
    while True:
        argv = [*lark_command(runner.config), 'im', '+chat-messages-list', '--as', 'bot', '--chat-id', chat, '--start', part['started_at'], '--order', 'asc', '--page-size', '50', '--no-reactions', '--format', 'json']
        if token:
            argv.extend(['--page-token', token])
        data = json.loads(runner.call(argv, 'reconcile-' + label))
        if data.get('ok') is not True:
            raise CallError('Publication reconciliation failed')
        for message in data['data'].get('items', data['data'].get('messages', [])):
            body = message.get('body', {}).get('content_v2') or message.get('content_v2') or message.get('body', {}).get('content', message.get('content'))
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except ValueError:
                    continue
            if same_content(body, part):
                part.update(status='sent', message_id=message['message_id'], chat_id=chat, receipt=message)
                runner.save()
                return True
        if not data['data'].get('has_more'):
            return False
        next_token = data['data'].get('page_token')
        if not next_token or next_token == token:
            raise CallError('Reconcile pagination stalled')
        token = next_token


def send(runner, parts: dict, name: str, kind: str, content: dict, msg_type: str) -> bool:
    part = parts.setdefault(name, {'status': 'pending', 'content': content, 'msg_type': msg_type})
    if part['status'] == 'sent':
        return True
    label = 'send-' + kind + '-' + name
    if part['status'] in {'sending', 'unknown'}:
        if reconcile(runner, part, label):
            return True
        part['status'] = 'unknown'
        runner.save()
        return False
    config = runner.config['notification']
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, runner.config['instance_id'] + ':' + runner.state['date'] + ':' + kind + ':' + name))
    part.update(status='sending', started_at=now(), idempotency_key=key)
    runner.save()
    try:
        receipt = json.loads(runner.call([*lark_command(runner.config), 'im', '+messages-send', '--as', config['identity'], '--user-id', config['receive_id'], '--msg-type', part['msg_type'], '--content', json.dumps(part['content'], ensure_ascii=False), '--idempotency-key', key, '--format', 'json'], label))
        if receipt.get('ok') is not True or not receipt.get('data', {}).get('message_id'):
            raise CallError('Publication returned no message_id')
        part.update(status='sent', receipt=receipt, **receipt['data'])
        runner.state['chat_id'] = receipt['data'].get('chat_id')
        runner.save()
        return True
    except (CallError, ValueError) as exc:
        part.update(status='unknown', error=str(exc))
        runner.save()
        return False


def publish(runner, *, revision: str | None = None, edition_label: str | None = None, supplement_only: bool = False) -> None:
    """Publish normally, or an explicitly requested edition of this saved run.

    The caller owns the existing runner lock. A revision never changes the base
    notification receipt/status; pending editions must finish before another one.
    """
    state = runner.state
    if revision is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', revision):
        raise ValueError('Publication revision must be a stable 1-64 character name')
    if not runner.config['notification']['enabled']:
        if revision is None:
            state['notification_status'] = 'disabled'
            runner.save()
        return
    # Successful historical delivery stays immutable even after a report rerender.
    if revision is None and state.get('notification_status') == 'sent':
        return
    if revision is None and state.get('notification_status') in {'sending', 'unknown'} and not state.get('publication'):
        state['notification_action_required'] = 'Reconcile pre-v2 notification receipt before publishing v2'
        runner.save()
        return
    kind = 'finalized' if state.get('research_finalized') else 'completed' if state['research_status'] == 'completed' else 'partial'
    edition = None
    if revision is not None:
        if state.get('notification_status') != 'sent':
            raise ValueError('Reconcile or finish the original notification before publishing a revision')
        for prior_kind, prior_parts in state.get('publication', {}).items():
            if any(part.get('msg_type') == 'post' and part.get('status') != 'sent' for part in prior_parts.values()):
                raise ValueError('Finish original publication ' + prior_kind + ' before publishing a revision')
        revisions = state.setdefault('publication_revisions', {})
        for prior_revision, prior in revisions.items():
            if prior_revision != revision and prior.get('status') != 'sent':
                raise ValueError('Reconcile or finish publication revision ' + prior_revision + ' before creating another edition')
        edition = revisions.setdefault(revision, {'status': 'pending', 'created_at': now(), 'parts': {}})
        if edition['status'] == 'sent':
            return
        kind = 'revision-' + revision
        parts = edition['parts']
    else:
        parts = state.setdefault('publication', {}).setdefault(kind, {})
    try:
        post_names = sorted((name for name in parts if name == 'brief' or name.startswith('brief-')), key=lambda name: 1 if name == 'brief' else int(name.split('-')[1]))
        if not post_names:
            from .daily_research_report import delivery_sections
            images = {}
            # Bundle assets already passed body/version/source-image/pixel validation.
            delivered = {section.get('candidate_id') for section in delivery_sections(runner.config, state)}
            for idx_a, asset in enumerate(state.get('report_bundle', {}).get('assets', [])):
                key = asset['candidate_id']
                if key not in delivered:
                    continue
                vid = str(asset.get('visual_id') or '')
                if key not in images:
                    name = kind + '-img-' + uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:12]
                    uploaded_key = upload(runner, parts, name, Path(asset['path']), True)
                    images[key] = uploaded_key
                    if vid:
                        images[f'{key}::{vid}'] = uploaded_key
                elif vid:
                    name = kind + '-vis-' + uuid.uuid5(uuid.NAMESPACE_URL, f'{key}::{vid}::{idx_a}').hex[:12]
                    images[f'{key}::{vid}'] = upload(runner, parts, name, Path(asset['path']), True)
            contents = post_contents(runner.config, state, images, corrected=revision is not None, edition_label=edition_label, supplement_only=supplement_only)
            for index, content in enumerate(contents, 1):
                name = 'brief' if index == 1 else f'brief-{index}'
                post_names.append(name)
                parts[name] = {'status': 'pending', 'content': content, 'msg_type': 'post'}
        # File delivery was cancelled. Keep historical attachment receipts
        # unchanged; only intended native posts determine notification completion.
        # Freeze posts before the first message write so retries reuse payloads.
        runner.save()
        for name in post_names:
            part = parts[name]
            if not send(runner, parts, name, kind, part['content'], part['msg_type']):
                if edition is not None:
                    edition.update(status='unknown', action_required='Reconcile ' + name + ' receipt before resending')
                else:
                    state.update(notification_status='unknown', notification_action_required='Reconcile ' + name + ' receipt before resending')
                runner.save()
                return
        brief = parts['brief']
        if edition is not None:
            edition.update(status='sent', sent_at=now())
            edition.pop('error', None)
            edition.pop('action_required', None)
            runner.save()
        else:
            runner.notification_sent({'message_id': brief['message_id'], 'chat_id': brief.get('chat_id')}, {'multipart': parts})
            state['notification_kind'] = kind
            state.pop('publication_error', None)
    except (CallError, OSError, ValueError, KeyError) as exc:
        status = 'unknown' if any(part.get('msg_type') == 'post' and part.get('status') in {'sending', 'unknown'} for part in parts.values()) else 'failed'
        if edition is not None:
            edition.update(status=status, error=str(exc))
        else:
            state.update(publication_error=str(exc), notification_status=status)
        runner.save()
