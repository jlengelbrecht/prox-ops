"""Time the same searches on one Hindsight version. Runs once per version on the same restored copy.

Prints bank sizes, result counts and times. Never a query result, a bank name or a server message.
"""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

import asyncpg

QUERIES = ('what changed most recently, and why?', 'why did the backup fail?',
           'how is the network set up?', 'which decisions were made about storage?')
KEY = 'rehearsal'
stage = 'connect'


async def largest_banks():
    db = await asyncpg.connect(host='127.0.0.1', port=5432, user='postgres', database='hindsight', timeout=10, command_timeout=300)
    try:
        return await db.fetch('SELECT bank_id, count(*) AS n FROM public.memory_units GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 2')
    finally:
        await db.close()


def call(method, path, body=None, timeout=180):
    request = urllib.request.Request('http://127.0.0.1:8888' + path, method=method, data=json.dumps(body).encode() if body else None,
                                     headers={'Authorization': 'Bearer ' + KEY, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read() or b'null')


def start(name):
    """The API as production starts it. Its log can hold data, so it goes to the private volume."""
    log = open(f'/work/api-{name}.log', 'wb')
    process = subprocess.Popen(['/app/start-all.sh'], stdout=log, stderr=log, start_new_session=True)
    begin = time.monotonic()
    while time.monotonic() - begin < 600:
        if process.poll() is not None:
            raise RuntimeError('exited')
        try:
            call('GET', '/health', timeout=10)
            return process
        except OSError:
            time.sleep(0.5)
    raise TimeoutError


def main(name):
    global stage
    banks = asyncio.run(largest_banks())
    stage = 'start'
    process = start(name)
    stage = 'search'
    print(f'{name}: seconds for the first and second run of each search (results)', flush=True)
    for bank in banks:
        for number, query in enumerate(QUERIES, 1):
            times = []
            for _ in range(2):
                begin = time.monotonic()
                found = call('POST', f'/v1/default/banks/{urllib.request.quote(bank["bank_id"], safe="")}/memories/recall', {'query': query})
                times.append(f'{time.monotonic() - begin:.1f}')
            print(f'{name}: {bank["n"]} memories, search {number}: {" ".join(times)} ({len(found["results"])})', flush=True)
    stage = 'stop'
    process.send_signal(signal.SIGTERM)
    process.wait(75)


try:
    main(sys.argv[1])
    code = 0
except BaseException as error:  # the message can hold data, so only its class is shown
    print(f'FAIL during {stage}: {type(error).__name__}')
    code = 1
sys.stdout.flush()
os._exit(code)
