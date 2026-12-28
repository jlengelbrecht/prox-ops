"""Start Hindsight 1.4.1 on the restored copy and check the result. Prints names, counts and times only."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

import asyncpg

HEAD_BEFORE, HEAD_AFTER = '05867433a58c', '987888d4c7fa'
# Production kills a start that takes longer than 140 s (livenessProbe in hindsight.yaml).
LIVENESS_BUDGET = 140
# Hindsight writes to these while it starts, or its migrations do. They are reported, not compared.
MOVING = {'alembic_version', 'async_operations', 'llm_requests', 'audit_log'}
KEY = 'rehearsal'
stage = 'connect'


def connect(user='postgres'):
    return asyncpg.connect(host='127.0.0.1', port=5432, user=user, database='hindsight', timeout=10, command_timeout=900)


async def tables(db):
    rows = await db.fetch("""SELECT c.relname, array_agg(a.attname::text ORDER BY a.attnum) AS columns FROM pg_class c
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' GROUP BY 1 ORDER BY 1""")
    return {row['relname']: row['columns'] for row in rows}


def quote(name):
    return '"' + name.replace('"', '""') + '"'


async def fingerprint(db, layout):
    """{table: (rows, order-free hash)} over the given columns."""
    found = {}
    for table, columns in layout.items():
        row = await db.fetchrow(f"""SELECT count(*) AS n, coalesce(sum(hashtextextended(t::text, 0)::numeric), 0)::text AS h
            FROM (SELECT {', '.join(map(quote, columns))} FROM public.{quote(table)}) t""")
        found[table] = (row['n'], row['h'])
    return found


def call(method, path, body=None):
    request = urllib.request.Request('http://127.0.0.1:8888' + path, method=method, data=json.dumps(body).encode() if body else None,
                                     headers={'Authorization': 'Bearer ' + KEY, 'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read() or b'null')


def start(name):
    """The API as production starts it. Its log can hold data, so it goes to the private volume."""
    log = open(f'/work/api-{name}.log', 'wb')
    process = subprocess.Popen(['/app/start-all.sh'], stdout=log, stderr=log, start_new_session=True)
    begin = time.monotonic()
    while time.monotonic() - begin < 900:
        if process.poll() is not None:
            raise RuntimeError('exited')
        try:
            call('GET', '/health')
            return process, time.monotonic() - begin
        except OSError:
            time.sleep(0.5)
    raise TimeoutError


def stop(process):
    process.send_signal(signal.SIGTERM)
    process.wait(75)


async def main():
    global stage
    failures = []
    db = await connect()
    stage = 'baseline'
    assert await db.fetchval('SELECT version_num FROM public.alembic_version') == HEAD_BEFORE
    layout = await tables(db)
    before = await fingerprint(db, layout)
    print(f'baseline: {len(before)} tables, {sum(n for n, _ in before.values())} rows', flush=True)

    stage = 'first start'
    process, seconds = start('first')
    print(f'first start with migrations: healthy after {seconds:.0f} s of {LIVENESS_BUDGET}', flush=True)
    if seconds > LIVENESS_BUDGET * 0.7:
        failures.append('the first start uses more than 70% of the liveness budget')

    stage = 'schema'
    assert await db.fetchval('SELECT version_num FROM public.alembic_version') == HEAD_AFTER
    now = await tables(db)
    print('new tables:', ', '.join(sorted(now.keys() - layout.keys())))
    broken = await db.fetchval("""SELECT (SELECT count(*) FROM pg_constraint WHERE connamespace = 'public'::regnamespace AND NOT convalidated)
        + (SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
           WHERE c.relnamespace = 'public'::regnamespace AND NOT i.indisvalid)""")
    if broken:
        failures.append(f'{broken} invalid indexes or constraints')

    stage = 'compare'
    kept = {t: [c for c in columns if c in now.get(t, ())] for t, columns in layout.items()}
    for table, columns in layout.items():
        if missing := set(columns) - set(now.get(table, ())):
            failures.append(f'{table} lost {"the table" if table not in now else ", ".join(sorted(missing))}')
    after = await fingerprint(db, {t: c for t, c in kept.items() if c == layout[t]})
    for table, (rows, digest) in after.items():
        if (rows, digest) == before[table]:
            continue
        what = f'{table}: {before[table][0]} rows before, {rows} after, content changed'
        print('changed', what)
        if table not in MOVING:
            failures.append(what)
    print(f'compared: {sum(after[t] == before[t] for t in after)} of {len(before)} tables identical', flush=True)

    stage = 'search'
    banks = await db.fetch('SELECT bank_id, count(*) AS n FROM public.memory_units GROUP BY 1 ORDER BY 2 DESC LIMIT 3')
    for number, bank in enumerate(banks, 1):
        begin = time.monotonic()
        found = call('POST', f'/v1/default/banks/{urllib.request.quote(bank["bank_id"], safe="")}/memories/recall',
                     {'query': 'what changed most recently, and why?'})
        print(f'bank {number}: {bank["n"]} memories, search returned {len(found["results"])} in {time.monotonic() - begin:.1f} s', flush=True)
        if not found['results']:
            failures.append(f'bank {number} returned nothing')

    stage = 'old backlog function'
    reader = await connect('hindsight_backlog_metrics')
    try:
        await reader.fetchval('SELECT hindsight_metrics.runnable_backlog()')
        failures.append('the old backlog function still answers, so its version check does not work')
    except asyncpg.PostgresError as error:
        print('old backlog function: refuses the new schema', error.sqlstate)
    stage = 'new backlog function'
    owner = await connect('hindsight')
    await owner.execute(open('/checks/runnable-backlog.sql').read())
    begin = time.monotonic()
    backlog = json.loads(await reader.fetchval('SELECT hindsight_metrics.runnable_backlog()'))
    print(f'new backlog function: {len(backlog["banks"])} banks, {len(backlog["groups"])} groups in {time.monotonic() - begin:.2f} s', flush=True)

    stage = 'second start'
    stop(process)
    process, seconds = start('second')
    print(f'second start: healthy after {seconds:.0f} s', flush=True)
    stop(process)
    for failure in failures:
        print('FAIL', failure)
    if failures:
        return 1
    print('PASS')
    return 0


try:
    code = asyncio.run(main())
except BaseException as error:  # the message can hold data, so only its class is shown
    print(f'FAIL during {stage}: {type(error).__name__} {getattr(error, "sqlstate", "") or ""}')
    code = 1
sys.stdout.flush()
os._exit(code)
