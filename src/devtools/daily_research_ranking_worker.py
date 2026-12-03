"""Run ranking subprocesses sequentially under one GPU controller allocation."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path


def main() -> None:
    directory = Path(sys.argv[1])
    stop = directory / 'stop'
    number = 1
    while not stop.exists():
        prefix = directory / f'{number:04d}'
        try:
            request = json.loads(prefix.with_suffix('.request.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            time.sleep(1)
            continue
        returncode = 124
        if time.time() < request['deadline']:
            with prefix.with_suffix('.log').open('w', encoding='utf-8') as log:
                process = subprocess.Popen([sys.executable, *request['args']], cwd=request['cwd'], stdout=log, stderr=subprocess.STDOUT)
                while (returncode := process.poll()) is None:
                    stopping = stop.exists()
                    if stopping or time.time() >= request['deadline']:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                        if stopping:
                            return
                        returncode = 124
                        break
                    time.sleep(1)
        temporary = prefix.with_suffix('.tmp')
        temporary.write_text(json.dumps({'returncode': returncode}), encoding='utf-8')
        temporary.replace(prefix.with_suffix('.result.json'))
        number += 1


if __name__ == '__main__':
    main()
