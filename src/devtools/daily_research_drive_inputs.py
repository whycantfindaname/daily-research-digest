"""Resolve the two personal research inputs from the private Google Drive index.

The T3 launcher supplies current Drive connector download references on stdin.
Only the verified input and its source metadata persist on the CPU.
"""
from __future__ import annotations

import argparse
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from urllib.request import urlopen

from .daily_research_digest import load_config, read_json, write_json


INPUT_PATHS = {
    'wechat': re.compile(
        r'raw/local/wechat/drive-redacted/\d{4}-\d{2}-\d{2}/raw/local/wechat/'
        r'dive-into-genai-agent/(\d{4}-\d{2}-\d{2})\.json'
    ),
    'aihot': re.compile(r'raw/sources/个人记录/日报/(\d{4}-\d{2}-\d{2})-aihot\.md'),
}


def download(reference: str, limit: int) -> bytes:
    parsed = urlsplit(reference)
    if parsed.scheme != 'https' or not (parsed.hostname or '').endswith('.oaiusercontent.com'):
        raise ValueError('Expected a Google Drive connector download reference')
    with urlopen(reference, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Drive input exceeds the expected size')
    return data


def resolve_entry(path: str, metadata: dict) -> dict | None:
    for source, pattern in INPUT_PATHS.items():
        match = pattern.fullmatch(path)
        if match and metadata.get('drive_id'):
            return {
                'mode': source, 'date': date.fromisoformat(match[1]).isoformat(),
                'path': path, 'file_id': metadata['drive_id'],
                'size': metadata['size'], 'sha256': metadata['sha256'],
            }
    return None


def plan(index: dict, folder: Path, day: str) -> dict:
    entries = {}
    for path, metadata in sorted(index['files'].items()):
        record = resolve_entry(path, metadata)
        if record and record['date'] <= day:
            entries[record['mode'], record['date']] = record
    downloads = []
    coverage = {}
    for source in INPUT_PATHS:
        dates = sorted(report_day for mode, report_day in entries if mode == source)
        coverage[source] = dates[-1] if dates else None
        if not dates:
            continue
        staged = sorted((folder / source).glob('????-??-??.json'))
        earliest = staged[0].stem if staged else dates[-1]
        for report_day in dates:
            if report_day < earliest:
                continue
            existing = read_json(folder / source / f'{report_day}.json', {})
            record = entries[source, report_day]
            if existing.get('source') != record:
                downloads.append(record)
    return {'coverage': coverage, 'captured_at': index['captured_at'],
            'index_status': index['status'], 'downloads': downloads}


def stage(folder: Path, entry: dict, reference: str) -> dict:
    record = resolve_entry(entry['path'], {**entry, 'drive_id': entry['file_id']})
    if record != entry:
        raise ValueError('Drive entry does not match a personal research input')
    data = download(reference, entry['size'])
    if len(data) != entry['size'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
        raise ValueError('Drive input does not match the published index')
    body = data.decode('utf-8')
    if entry['mode'] == 'wechat':
        group = json.loads(body)
        if group['report']['date'] != entry['date'] or not isinstance(group['messages'], list):
            raise ValueError('Group export has a mismatched date or missing messages')
    else:
        frontmatter = body.split('---', 2)
        expected_date = r'(?m)^date:\s*["\']?' + re.escape(entry['date']) + r'["\']?\s*$'
        if len(frontmatter) != 3 or not re.search(expected_date, frontmatter[1]):
            raise ValueError('AI digest date does not match the index')
    write_json(folder / entry['mode'] / f"{entry['date']}.json", {'source': entry, 'body': body})
    return {'mode': entry['mode'], 'date': entry['date'], 'bytes': entry['size']}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('plan', 'stage'))
    parser.add_argument('--date', required=True)
    parser.add_argument('--config', type=Path, default=Path('configs/materials/daily_research_digest.json'))
    parser.add_argument('--staging', type=Path)
    args = parser.parse_args()
    day = date.fromisoformat(args.date).isoformat()
    cfg = load_config(args.config)
    folder = args.staging or Path(cfg.get('drive_inputs_dir') or (Path(cfg['v2_state_dir']) / 'drive-inputs'))
    os.umask(0o077)
    if args.command == 'plan':
        index = json.loads(download(sys.stdin.readline().strip(), 16 * 1024 * 1024))
        result = plan(index, folder, day)
    else:
        request = json.load(sys.stdin)
        if request['source']['date'] > day:
            raise ValueError('Drive input is newer than the research date')
        result = stage(folder, request['source'], request['reference'])
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
