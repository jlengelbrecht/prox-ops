"""Run the pinned Alloy binary on the Helm-rendered collector config against real pod log files."""
import concurrent.futures
import datetime
import http.server
import importlib.util
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from unittest import mock

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
RELEASE = ROOT / 'kubernetes/apps/observability/loki/app/alloy-helmrelease.yaml'
RBAC = RELEASE.parent / 'alloy-rbac.yaml'
HINDSIGHT = ROOT / 'kubernetes/apps/ai/hermes-hindsight/app/hindsight.yaml'
WORKFLOW = ROOT / '.github/workflows/hindsight-logging.yaml'
ASSETS = ROOT / 'scripts/hindsight-logging-ci-assets.py'
TOOLING = ROOT / '_bmad-output/implementation-artifacts/tooling'
CHART = pathlib.Path(os.environ.get('ALLOY_CHART', TOOLING / 'alloy-1.13.0.tgz'))
ALLOY = os.environ.get('ALLOY_BIN') or str(TOOLING / 'alloy')
HELM = os.environ.get('HINDSIGHT_HELM', 'helm')
UUID = '12345678-1234-1234-1234-123456789abc'
CRI_TS = '2026-10-03T09:00:00Z'
EVENTS = ('deferred until', 'scheduled for retry at', 'timed out:', 'failed:')
PRIVATE_MARKERS = ('synthetic-secret', 'nonworker-secret', 'near-secret', 'missing-secret', 'poller-secret',
                   'note text', 'Traceback', '{bad json', 'X' * 100, 'P' * 100)
SAFE_LABELS = {'namespace': 'ai', 'app': 'hindsight', 'container': 'api', 'stream': 'stdout'}
SENTINEL = 'ordinary-sentinel'
LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')

def uid(n):
    return f'00000000-0000-4000-8000-{n:012d}'

OVERSIZED_UUID,PREFIX_UUID, RESTART_UUID = uid(96), uid(97), uid(98)
HINDSIGHT_REPLICASET = 'hindsight-api-755c9d'

def pod(namespace, name, controller, app, instance, component, container, pod_uid, **extra):
    meta = {'namespace': namespace, 'pod_name': name, 'pod_controller_kind': 'ReplicaSet',
            'pod_controller_name': controller, 'pod_label_app_kubernetes_io_name': app,
            'pod_label_app_kubernetes_io_instance': instance, 'pod_label_app_kubernetes_io_component': component,
            'pod_container_name': container, 'pod_node_name': 'work-1', 'pod_uid': pod_uid, **extra}
    return {'__meta_kubernetes_' + k: v for k, v in meta.items()}

def hindsight(pod_uid, **changes):
    meta = pod('ai', f'{HINDSIGHT_REPLICASET}-abcde', HINDSIGHT_REPLICASET, 'hindsight', 'hindsight', 'api',
               'api', pod_uid, pod_phase='Running')
    return {**meta, **changes}

ORDINARY = pod('media', 'web-6d4c8f7b9-xyz12', 'web-6d4c8f7b9', 'web', 'web-prod', 'frontend', 'web', uid(99))
ORDINARY_LABELS = {'app': 'web', 'instance': 'web-prod', 'component': 'frontend', 'node_name': 'work-1',
                   'namespace': 'media', 'job': 'media/web', 'pod': 'web-6d4c8f7b9-xyz12', 'container': 'web', 'stream': 'stdout'}
ORDINARY_LINES = [('2026-10-03T09:00:01.123456789Z', 'ordinary line one'), ('2026-10-03T09:00:02Z', SENTINEL)]
# Hindsight API pod drift matrix: (broad path forwards, safe path forwards).
ROUTES = [({}, (False, True)),
          ({'__meta_kubernetes_pod_phase': 'Failed'}, (False, True)),
          ({'__meta_kubernetes_pod_phase': 'Succeeded'}, (False, True)),
          ({'__meta_kubernetes_pod_label_app_kubernetes_io_name': 'changed',
            '__meta_kubernetes_pod_label_app_kubernetes_io_component': ''}, (False, False)),
          ({'__meta_kubernetes_pod_controller_name': 'other'}, (False, False)),
          ({'__meta_kubernetes_pod_container_name': 'sidecar'}, (False, False)),
          ({'__meta_kubernetes_pod_label_app_kubernetes_io_instance': 'unrelated'}, (False, False)),
          ({'__meta_kubernetes_pod_name': 'unrelated-abcde'}, (True, False)),
          ({'__meta_kubernetes_namespace': 'other'}, (True, False))]

# Actions runner scale set, shaped as ARC 0.13.0 and the github-actions manifests create it.
GHA = 'github-actions'
CONTROLLER_RS = 'gha-runner-scale-set-controller-gha-rs-controller-6b8f7d9c5c'
# Pod generateName bases longer than 58 characters are truncated before the random suffix.
CONTROLLER = pod(GHA, CONTROLLER_RS[:58] + 'x4kzq', CONTROLLER_RS, 'gha-rs-controller',
                 'gha-runner-scale-set-controller', '', 'manager', uid(80))
CONTROLLER_SENTINEL = 'Ephemeral runner counts'
CONTROLLER_LINES = [
    ('2026-10-03T09:00:03Z', json.dumps({'level': 'info', 'ts': '2026-10-03T09:00:03Z', 'logger': 'EphemeralRunnerSet',
                                         'msg': 'Reconciling EphemeralRunnerSet', 'version': '0.13.0'})),
    ('2026-10-03T09:00:04Z', json.dumps({'level': 'info', 'ts': '2026-10-03T09:00:04Z', 'logger': 'EphemeralRunnerSet',
                                         'msg': CONTROLLER_SENTINEL, 'version': '0.13.0', 'pending': 0, 'running': 3})),
]
CONTROLLER_LABELS = {'app': 'gha-rs-controller', 'instance': 'gha-runner-scale-set-controller', 'node_name': 'work-1',
                     'namespace': GHA, 'job': 'github-actions/gha-rs-controller', 'pod': CONTROLLER_RS[:58] + 'x4kzq',
                     'container': 'manager', 'stream': 'stdout'}
NEAR_RS = 'gha-runner-scale-set-controller-gha-rs-controller-extra-6b8f7d9c5c'
# (metadata, job output carrying a synthetic credential marker) that must never reach Loki.
RUNNER_OUTPUT = [
    (pod(GHA, 'gha-runner-scale-set-7xk2p-runner-9zt4m', 'gha-runner-scale-set-7xk2p-runner-9zt4m', '',
         'gha-runner-scale-set', 'runner', 'runner', uid(81), pod_controller_kind='EphemeralRunner'),
     '##[debug]Evaluating: secrets.DEPLOY_TOKEN => runner-job-secret'),
    (pod(GHA, 'gha-runner-scale-set-754b578d-listener', 'gha-runner-scale-set-754b578d-listener', '',
         'gha-runner-scale-set', 'runner-scale-set-listener', 'listener', uid(82), pod_controller_kind='AutoscalingListener'),
     json.dumps({'level': 'info', 'logger': 'listener-app.worker.kubernetesworker', 'msg': 'Job started',
                 'workflowRunName': 'listener-job-secret', 'jobRequestId': 42})),
    (pod(GHA, 'gha-runner-scale-set-7xk2p-runner-9zt4m-workflow', '', '', '', '', '$job', uid(83),
         pod_controller_kind=''),
     'terraform apply -var token=workflow-secret'),
    (pod(GHA, 'impostor-5f6d7c8b9-q2w4z', 'impostor-5f6d7c8b9', 'gha-rs-controller',
         'gha-runner-scale-set-controller', '', 'manager', uid(84)),
     'fake app label fakeapp-secret'),
    (pod(GHA, NEAR_RS[:58] + 'q2w4z', NEAR_RS, 'gha-rs-controller',
         'gha-runner-scale-set-controller', '', 'manager', uid(85)),
     'near name nearname-secret'),
    ({**CONTROLLER, '__meta_kubernetes_pod_container_name': 'kube-rbac-proxy'},
     'unlisted controller container sidecar-secret'),
    (pod('ci', 'gha-runner-scale-set-4hq8n-runner-b7m2x', 'gha-runner-scale-set-4hq8n-runner-b7m2x', '',
         'gha-runner-scale-set', 'runner', 'runner', uid(86), pod_controller_kind='EphemeralRunner'),
     '##[debug]wrong namespace wrongns-runner-secret'),
]
RUNNER_MARKERS = ('runner-job-secret', 'listener-job-secret', 'workflow-secret', 'fakeapp-secret',
                  'nearname-secret', 'sidecar-secret', 'wrongns-runner-secret')

def ns(text):
    match = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:?\d\d)', text.strip())
    if not match:
        raise ValueError(f'timestamp {text!r}')
    zone = '+00:00' if match[3] == 'Z' else match[3][:3] + ':' + match[3][-2:]
    seconds = int(datetime.datetime.fromisoformat(match[1] + zone).timestamp())
    return seconds * 10**9 + int((match[2] or '').ljust(9, '0'))

def cri(line, ts=CRI_TS):
    return f'{ts} stdout F {line}'

def event(event_uuid, kind, note):
    return json.dumps({'severity': 'ERROR', 'logger': 'hindsight_api.worker.poller',
                       'message': f'Task {event_uuid} {kind} {note}'})

def safe_line(kind, event_uuid=UUID):
    return f'{{"event":"{kind}","operation_id":"{event_uuid}"}}'

def sanitizer_payload():
    poller = 'hindsight_api.worker.poller'
    messages = [
        {'severity': 'INFO', 'logger': poller, 'message': f'Task {UUID} deferred until 2026-10-03: bearer synthetic-secret note text'},
        {'severity': 'WARNING', 'logger': poller, 'message': f'Task {UUID} scheduled for retry at 2026-10-03: token synthetic-secret'},
        {'severity': 'ERROR', 'logger': poller, 'message': f'Task {UUID} timed out: token synthetic-secret'},
        {'severity': 'ERROR', 'logger': poller, 'message': f'Task {UUID} failed: token synthetic-secret', 'exception': 'synthetic-secret'},
        {'severity': 'ERROR', 'logger': 'hindsight_api.not_a_worker', 'message': f'Task {UUID} failed: nonworker-secret'},
        {'severity': 'ERROR', 'logger': poller + '.extra', 'message': f'Task {UUID} failed: near-secret'},
        {'severity': 'ERROR', 'message': f'Task {UUID} failed: missing-secret'},
        {'severity': 'INFO', 'message': 'note text synthetic-secret'},
        {'severity': 'ERROR', 'message': 'Traceback synthetic-secret', 'exception': 'synthetic-secret'},
        {'severity': 'INFO', 'logger': poller, 'message': f'Task {UUID} started: poller-secret'},
    ]
    raw = [json.dumps(x) for x in messages] + ['{bad json', 'X' * 5000]
    # One format per file, as a runtime writes: in a mixed file the cri stage fudges docker lines +1ns.
    docker = [json.dumps({'log': line + '\n', 'stream': 'stdout', 'time': CRI_TS}) for line in raw[::2]]
    padded = event(OVERSIZED_UUID, 'deferred until', 'padded')
    docker.append(json.dumps({'log': padded + '\n', 'stream': 'stdout', 'time': CRI_TS, 'padding': 'P' * 4200}))
    return docker, [cri(line) for line in raw[1::2]]

def write_pod(root, meta, lines, name='0.log'):
    m = {k.removeprefix('__meta_kubernetes_'): v for k, v in meta.items()}
    path = pathlib.Path(root) / f"{m['namespace']}_{m['pod_name']}_{m['pod_uid']}" / m['pod_container_name'] / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        stream.write(''.join(line + '\n' for line in lines))
    return path

def build_tree(root):
    write_pod(root, ORDINARY, [cri(line, ts) for ts, line in ORDINARY_LINES])
    targets = [ORDINARY] + [hindsight(uid(n), **changes) for n, (changes, _) in enumerate(ROUTES)]
    for n, meta in enumerate(targets[2:], 1):
        write_pod(root, meta, [cri(event(UUID, 'failed:', f'route-{n}'))])
    for name, lines in zip(('0.log', '1.log'), sanitizer_payload()):
        write_pod(root, targets[1], lines, name)
    write_pod(root, CONTROLLER, [cri(line, ts) for ts, line in CONTROLLER_LINES])
    for meta, line in RUNNER_OUTPUT:
        write_pod(root, meta, [cri(line)])
    return targets + [CONTROLLER] + [meta for meta, _ in RUNNER_OUTPUT]

def expected_entries(root):
    """Every (labels, timestamp, line) the deployed pipelines must push for build_tree(root), and nothing else."""
    def at(meta, name='0.log'):
        m = {k.removeprefix('__meta_kubernetes_'): v for k, v in meta.items()}
        return str(pathlib.Path(root) / f"{m['namespace']}_{m['pod_name']}_{m['pod_uid']}" / m['pod_container_name'] / name)

    def safe(meta, name, kind):
        labels = {**SAFE_LABELS, 'pod_uid': meta['__meta_kubernetes_pod_uid'], 'filename': at(meta, name)}
        return labels, ns(CRI_TS), safe_line(kind)

    api = hindsight(uid(0))
    out = [({**ORDINARY_LABELS, 'filename': at(ORDINARY)}, ns(ts), line) for ts, line in ORDINARY_LINES]
    out += [({**CONTROLLER_LABELS, 'filename': at(CONTROLLER)}, ns(ts), line) for ts, line in CONTROLLER_LINES]
    # Only the four poller events survive the sanitizer, split across the docker and CRI files.
    out += [safe(api, '0.log', kind) for kind in ('deferred until', 'timed out:')]
    out += [safe(api, '1.log', kind) for kind in ('scheduled for retry at', 'failed:')]
    # Drifted pods leave the safe path; only a different name or namespace reaches the broad one, raw.
    broad = {7: {'namespace': 'ai', 'job': 'ai/hindsight', 'pod': 'unrelated-abcde'},
             8: {'namespace': 'other', 'job': 'other/hindsight', 'pod': f'{HINDSIGHT_REPLICASET}-abcde'}}
    for n, (changes, (to_broad, to_safe)) in enumerate(ROUTES[1:], 1):
        meta = hindsight(uid(n), **changes)
        if to_safe:
            out.append(safe(meta, '0.log', 'failed:'))
        if to_broad:
            labels = {'app': 'hindsight', 'instance': 'hindsight', 'component': 'api', 'node_name': 'work-1',
                      'container': 'api', 'stream': 'stdout', **broad[n], 'filename': at(meta)}
            out.append((labels, ns(CRI_TS), event(UUID, 'failed:', f'route-{n}')))
    return out

def canonical(entries):
    return sorted((sorted(labels.items()), ts, line) for labels, ts, line in entries)

def file_of(meta):
    m = {k.removeprefix('__meta_kubernetes_'): v for k, v in meta.items()}
    return f"{m['pod_uid']}/{m['pod_container_name']}/"

def runner_problems(entries):
    """Runner job output must be absent, controller and ordinary output intact."""
    found = set()
    if any(marker in line for _, _, line in entries for marker in RUNNER_MARKERS) or any(
            file_of(meta) in labels.get('filename', '') for labels, _, _ in entries for meta, _ in RUNNER_OUTPUT):
        found.add('runner')
    controller = [(labels, ts, line) for labels, ts, line in entries if file_of(CONTROLLER) in labels.get('filename', '')]
    if sorted((ts, line) for _, ts, line in controller) != [(ns(ts), line) for ts, line in CONTROLLER_LINES] or any(
            {k: v for k, v in labels.items() if k != 'filename'} != CONTROLLER_LABELS for labels, _, _ in controller):
        found.add('controller')
    if not has_sentinel(entries):
        found.add('ordinary')
    return found

def rendered(**overrides):
    values = {**yaml.safe_load(RELEASE.read_text())['spec']['values'], **overrides}
    result = subprocess.run([HELM, 'template', 'alloy', str(CHART), '--namespace', 'observability',
                             '--values', '-'], input=yaml.safe_dump(values), text=True, capture_output=True,
                            check=True, timeout=120)
    return [d for d in yaml.safe_load_all(result.stdout) if d]

def token_problems(docs, grant):
    found = {d['kind'] for d in docs if d['kind'] in ('Role', 'RoleBinding', 'ClusterRole', 'ClusterRoleBinding')}
    account = next(d for d in docs if d['kind'] == 'DaemonSet')['spec']['template']['spec'].get('serviceAccountName')
    api = 'rbac.authorization.k8s.io'
    if [d for d in yaml.safe_load_all(grant) if d] != [
            {'apiVersion': f'{api}/v1', 'kind': 'ClusterRole', 'metadata': {'name': 'alloy'},
             'rules': [{'apiGroups': [''], 'resources': ['pods'], 'verbs': ['get', 'list', 'watch']}]},
            {'apiVersion': f'{api}/v1', 'kind': 'ClusterRoleBinding', 'metadata': {'name': 'alloy'},
             'roleRef': {'apiGroup': api, 'kind': 'ClusterRole', 'name': 'alloy'},
             'subjects': [{'kind': 'ServiceAccount', 'name': account, 'namespace': 'observability'}]}]:
        found.add('grant')
    return found

def swap(text, old, new, count):
    if text.count(old) != count:
        raise AssertionError(f'expected {count} x {old!r} in rendered config')
    return text.replace(old, new)

def harness(config, root, targets, push_url):
    """Swap only the cluster endpoints: discovery input, file root and Loki URL."""
    lines = config.split('\n')
    start = lines.index('discovery.kubernetes "pods" {')
    config = '\n'.join(lines[:start] + lines[lines.index('}', start) + 1:])
    literal = '[' + ', '.join('{' + ', '.join(f'{json.dumps(k)} = {json.dumps(v)}' for k, v in t.items()) + '}'
                              for t in targets) + ']'
    config = swap(config, 'discovery.kubernetes.pods.targets', literal, 2)
    config = swap(config, '"/var/log/pods/', f'"{root}/', 3)
    return swap(config, '"http://loki:3100/loki/api/v1/push"', json.dumps(push_url), 1)

def without(config, component, header, *markers):
    """Remove the first block under a top-level component whose body contains every marker."""
    lines = config.split('\n')
    start = lines.index(component + ' {')
    for head in range(start + 1, lines.index('}', start)):
        text = ' '.join(lines[head].split())
        if text == header + ' {}' and not markers:
            return '\n'.join(lines[:head] + lines[head + 1:])
        if text == header + ' {':
            close = lines.index(lines[head][:len(lines[head]) - len(lines[head].lstrip())] + '}', head)
            body = [' '.join(x.split()) for x in lines[head + 1:close]]
            if all(any(marker in x for x in body) for marker in markers):
                return '\n'.join(lines[:head] + lines[close + 1:])
    raise AssertionError(f'mutation target missing: {component} {header} {markers}')

def varint(data, i):
    shift = value = 0
    while i < len(data):
        value, i, shift = value | (data[i] & 0x7F) << shift, i + 1, shift + 7
        if data[i - 1] < 0x80:
            return value, i
    raise ValueError('truncated varint')

def unsnappy(data):
    length, i = varint(data, 0)
    out = bytearray()
    while i < len(data):
        tag, i = data[i], i + 1
        if tag & 3 == 0:
            size = tag >> 2
            if size >= 60:
                size, i = int.from_bytes(data[i:i + size - 59], 'little'), i + size - 59
            out, i = out + data[i:i + size + 1], i + size + 1
            continue
        if tag & 3 == 1:
            size, offset, i = ((tag >> 2) & 7) + 4, ((tag >> 5) << 8) | data[i], i + 1
        else:
            width = 2 if tag & 3 == 2 else 4
            size, offset, i = (tag >> 2) + 1, int.from_bytes(data[i:i + width], 'little'), i + width
        if not 0 < offset <= len(out):
            raise ValueError('snappy offset')
        for _ in range(size):
            out.append(out[-offset])
    if len(out) != length:
        raise ValueError('snappy length')
    return bytes(out)

def fields(data):
    i = 0
    while i < len(data):
        key, i = varint(data, i)
        if key & 7 == 0:
            value, i = varint(data, i)
        elif key & 7 == 2:
            size, i = varint(data, i)
            value, i = data[i:i + size], i + size
        elif key & 7 in (1, 5):
            width = 8 if key & 7 == 1 else 4
            value, i = data[i:i + width], i + width
        else:
            raise ValueError('wire type')
        yield key >> 3, value

def labels_of(text):
    return {k: json.loads(f'"{v}"') for k, v in LABEL.findall(text)}

def push_entries(payload):
    """Decode a Loki PushRequest: streams(1){labels(1), entries(2){timestamp(1){s(1), ns(2)}, line(2)}}."""
    for number, stream in fields(payload):
        parts = list(fields(stream)) if number == 1 else []
        labels = labels_of(next((v.decode() for k, v in parts if k == 1), ''))
        for entry in (v for k, v in parts if k == 2):
            values = dict(fields(entry))
            stamp = dict(fields(values.get(1, b'')))
            yield labels, stamp.get(1, 0) * 10**9 + stamp.get(2, 0), values.get(2, b'').decode()

class Receiver:
    def __init__(self):
        self.entries, self.tenants, self.errors = [], set(), []
        self.payloads = []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                try:
                    payload = unsnappy(body)
                    owner.payloads.append(payload)
                    owner.entries += list(push_entries(payload))
                    owner.tenants.add(self.headers.get('X-Scope-OrgID'))
                    self.send_response(204)
                except ValueError as exc:
                    owner.errors.append(str(exc))
                    self.send_response(400)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_port}/loki/api/v1/push'

def run_until(command, output, progress, done, settle=2.0, timeout=40):
    """Run a collector until done(progress()) holds and output has been stable for `settle` seconds."""
    with output.open('w+') as log:
        proc = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline, seen, changed = time.monotonic() + timeout, None, time.monotonic()
            while time.monotonic() < deadline and proc.poll() is None:
                current = progress()
                if current != seen:
                    seen, changed = current, time.monotonic()
                elif done(current) and time.monotonic() - changed >= settle:
                    break
                time.sleep(0.2)
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        log.seek(0)
        return log.read()

def run_alloy(config, work, done, root, targets, *, scrape=False):
    work.mkdir(parents=True, exist_ok=True)
    receiver = Receiver()
    try:
        (path := work / 'config.alloy').write_text(harness(config, root, targets, receiver.url))
        for _ in range(3):  # a probed port can be taken by a parallel run before Alloy binds it
            with socket.socket() as probe:  # memberlist needs a concrete port even with clustering off
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
            def complete(entries):
                if not done(entries):
                    return False
                if scrape:
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}/metrics', timeout=3) as response:
                        receiver.metrics = response.read().decode()
                return True

            log = run_until([ALLOY, 'run', '--disable-reporting', f'--storage.path={work / "data"}',
                             f'--server.http.listen-addr=127.0.0.1:{port}', str(path)],
                            work / 'alloy.log', lambda: list(receiver.entries), complete)
            if 'address already in use' not in log:
                break
    finally:
        receiver.server.shutdown()
        receiver.server.server_close()
    if receiver.errors or not done(receiver.entries):
        raise AssertionError(f'Alloy run incomplete {receiver.errors}: ' + re.sub(r'.*level=info .*\n?', '', log)[-3000:])
    return receiver

def has_sentinel(entries):
    return any(SENTINEL in line for _, _, line in entries)

def ready(entries):
    return has_sentinel(entries) and any(CONTROLLER_SENTINEL in line for _, _, line in entries)

def leaked(entries):
    return ready(entries) and 'runner' in runner_problems(entries)

def problems(receiver):
    """Classify every semantic failure of one run; an empty set means the pipeline behaved."""
    found, entries = runner_problems(receiver.entries), receiver.entries
    if receiver.tenants != {'1'}:
        found.add('tenant')
    if any(marker in line for _, _, line in entries for marker in PRIVATE_MARKERS):
        found.add('filtering')
    if any(OVERSIZED_UUID in line or len(line) >= 1024 for _, _, line in entries):
        found.add('length')
    safe = [e for e in entries if e[0].get('pod_uid') == uid(0)]
    if sorted(line for _, _, line in safe) != sorted(safe_line(kind) for kind in EVENTS):
        found.add('filtering')
    ordinary = [(ts, line) for labels, ts, line in entries if uid(99) in labels.get('filename', '')]
    if any(ts != ns(CRI_TS) for _, ts, _ in safe) or ordinary != [(ns(ts), x) for ts, x in ORDINARY_LINES]:
        found.add('timestamps')
    for labels, _, line in entries:
        if line.startswith('{"event"') and (set(labels) != {*SAFE_LABELS, 'pod_uid', 'filename'} or
                                            {k: labels[k] for k in SAFE_LABELS} != SAFE_LABELS):
            found.add('labels')
        if uid(99) in labels.get('filename', '') and {k: v for k, v in labels.items() if k != 'filename'} != ORDINARY_LABELS:
            found.add('labels')
    for n, (_, expected) in enumerate(ROUTES):
        broad = any('pod_uid' not in labels and uid(n) in labels.get('filename', '') for labels, _, _ in entries)
        if (broad, any(labels.get('pod_uid') == uid(n) for labels, _, _ in entries)) != expected:
            found.add('routing')
    return found

class NativeAlloyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not pathlib.Path(ALLOY).is_file():
            raise AssertionError(f'native Alloy binary required: {ALLOY}')
        cls.docs = rendered()
        if broad := token_problems(cls.docs, RBAC.read_text()):
            raise AssertionError(f'collector token is not limited to pod reads: {broad}')
        cls.config = next(d for d in cls.docs if d['kind'] == 'ConfigMap' and 'config.alloy' in d.get('data', {}))['data']['config.alloy']
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.dir = pathlib.Path(cls.tmp.name)
        cls.root = cls.dir / 'pods'
        cls.targets = build_tree(cls.root)
        cls.base = cls.collect(cls.config, 'base')

    @classmethod
    def collect(cls, config, name, done=ready):
        return run_alloy(config, cls.dir / name, done, cls.root, cls.targets)

    def test_binary_matches_image_tag_and_formats_config(self):
        tag = yaml.safe_load(RELEASE.read_text())['spec']['values']['image']['tag']
        result = subprocess.run([ALLOY, '--version'], text=True, capture_output=True, timeout=30)
        self.assertIn(f'version {tag} ', result.stdout + result.stderr)
        self.assertIn('"{\\"event\\":\\"{{ .event }}\\",\\"operation_id\\":\\"{{ .operation_id }}\\"}"', self.config)
        (self.dir / 'fmt.alloy').write_text(self.config)
        result = subprocess.run([ALLOY, 'fmt', str(self.dir / 'fmt.alloy')], text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rendered_chart_matches_release_chart_version(self):
        version = yaml.safe_load(RELEASE.read_text())['spec']['chart']['spec']['version']
        daemonset = next(d for d in self.docs if d['kind'] == 'DaemonSet')
        self.assertEqual(daemonset['metadata']['labels'].get('helm.sh/chart'), f'alloy-{version}')

    def test_chart_role_or_widened_grant_is_rejected(self):
        self.assertIn('ClusterRole', token_problems(rendered(rbac={'create': True}), RBAC.read_text()))
        self.assertEqual(token_problems(self.docs, swap(RBAC.read_text(), '[pods]', '[pods, secrets]', 1)), {'grant'})

    def test_sanitizer_routing_labels_timestamps_and_tenant(self):
        self.assertEqual(problems(self.base), set())

    def test_each_unsafe_mutation_fails_semantically(self):
        broad, safe, out = 'discovery.relabel "broad"', 'discovery.relabel "hindsight_safe"', 'loki.process "hindsight_safe"'
        one_drop = without(self.config, broad, 'rule', 'regex = "ai;hindsight-api-.+"')
        mutations = {
            'broad namespace drop': (one_drop, {'routing'}),
            'both broad drops': (without(one_drop, broad, 'rule', 'action = "drop"'), {'routing', 'filtering'}),
            'event match drop': (without(self.config, out, 'stage.match', 'event!~'), {'filtering'}),
            'worker match drop': (without(self.config, out, 'stage.match', 'worker_logger!='), {'filtering'}),
            'template and output': (without(without(self.config, out, 'stage.template', 'safe_line'),
                                            out, 'stage.output', 'safe_line'), {'filtering'}),
            'length guard': (without(self.config, out, 'stage.drop', 'longer_than'), {'length'}),
            'broad cri': (without(self.config, 'loki.process "broad"', 'stage.cri'), {'timestamps'}),
            'safe pod_uid label': (without(self.config, safe, 'rule', 'target_label = "pod_uid"'), {'labels'}),
            'tenant': (re.sub(r'(tenant_id\s*=\s*)"1"', r'\1"2"', self.config), {'tenant'}),
            'runner namespace drop': (without(self.config, broad, 'rule', 'regex = "github-actions;"'), {'runner'}),
            'runner kind drop': (without(self.config, broad, 'rule', 'EphemeralRunner|AutoscalingListener'), {'runner'}),
            'controller allowlist': (without(self.config, broad, 'rule', 'target_label = "__tmp_gha_controller"'),
                                     {'controller'}),
        }
        waits = {'runner namespace drop': leaked, 'runner kind drop': leaked, 'controller allowlist': has_sentinel}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            runs = {name: pool.submit(self.collect, config, f'mutation-{i}', waits.get(name, ready))
                    for i, (name, (config, _)) in enumerate(mutations.items())}
        for name, (_, expected) in mutations.items():
            with self.subTest(mutation=name):
                self.assertTrue(expected <= problems(runs[name].result()), name)

    def test_runner_output_absent_controller_and_ordinary_kept(self):
        self.assertEqual(runner_problems(self.base.entries), set())

    def test_labels_timestamps_and_lines_match_expected_output(self):
        self.assertEqual(canonical(self.base.entries), canonical(expected_entries(self.root)))

    def test_restart_resumes_from_own_positions(self):
        self.assertNotIn('legacy_positions_file', self.config)
        root, work, api = self.dir / 'positions-pods', self.dir / 'positions', hindsight(uid(0))
        write_pod(root, ORDINARY, [cri('before restart'), cri(SENTINEL)])
        write_pod(root, api, [cri(event(PREFIX_UUID, kind, 'old')) for kind in EVENTS[:2]])
        first = run_alloy(self.config, work, lambda e: has_sentinel(e) and sum('operation_id' in x[2] for x in e) >= 2,
                          root, [ORDINARY, api])
        self.assertEqual(sorted(x[2] for x in first.entries),
                         sorted(['before restart', SENTINEL] + [safe_line(k, PREFIX_UUID) for k in EVENTS[:2]]))
        write_pod(root, ORDINARY, [cri('after restart ' + SENTINEL)])
        write_pod(root, api, [cri(event(RESTART_UUID, 'failed:', 'restart'))])
        second = run_alloy(self.config, work, lambda e: has_sentinel(e) and any(RESTART_UUID in x[2] for x in e),
                           root, [ORDINARY, api])
        self.assertEqual(sorted(x[2] for x in second.entries), sorted(['after restart ' + SENTINEL, safe_line('failed:', RESTART_UUID)]))

    def test_short_lived_files_born_after_discovery_are_kept_whole(self):
        """A short Job's files appear after the first scan and are deleted five seconds later."""
        root, lines = self.dir / 'short-pods', 177
        job = pod('media', 'report-29310240-q7xkz', 'report-29310240', 'report', 'report-prod', 'cron', 'report',
                  uid(94), pod_controller_kind='Job')
        api = hindsight(uid(95))
        stamps = [f'2026-10-03T09:01:00.{n:06d}Z' for n in range(lines)]
        kinds = [EVENTS[n % len(EVENTS)] for n in range(lines)]
        write_pod(root, ORDINARY, [cri(SENTINEL)])

        def churn():
            paths = [write_pod(root, job, [cri(f'short line {n}', ts) for n, ts in enumerate(stamps)]),
                     write_pod(root, api, [cri(event(uid(1000 + n), kind, 'synthetic-secret'), ts)
                                           for n, (kind, ts) in enumerate(zip(kinds, stamps))])]
            time.sleep(5)
            for path in paths:
                shutil.rmtree(path.parents[1])

        writer = threading.Thread(target=churn)

        def done(entries):
            # The sentinel proves the source is tailing, so both files are born after discovery.
            if has_sentinel(entries) and writer.ident is None:
                writer.start()
            short = sum(uid(94) in labels.get('filename', '') or labels.get('pod_uid') == uid(95) for labels, _, _ in entries)
            return short >= 2 * lines and writer.ident is not None and not writer.is_alive()

        try:
            run = run_alloy(self.config, self.dir / 'short-lived', done, root, [ORDINARY, job, api])
        finally:
            if writer.ident is not None:
                writer.join()
        broad = [(labels, ts, line) for labels, ts, line in run.entries if uid(94) in labels.get('filename', '')]
        self.assertEqual(sorted((ts, line) for _, ts, line in broad),
                         sorted((ns(ts), f'short line {n}') for n, ts in enumerate(stamps)))
        self.assertEqual({tuple(sorted((k, v) for k, v in labels.items() if k != 'filename')) for labels, _, _ in broad},
                         {tuple(sorted({'app': 'report', 'instance': 'report-prod', 'component': 'cron', 'node_name': 'work-1',
                                        'namespace': 'media', 'job': 'media/report', 'pod': 'report-29310240-q7xkz',
                                        'container': 'report', 'stream': 'stdout'}.items()))})
        safe = [(labels, ts, line) for labels, ts, line in run.entries if labels.get('pod_uid') == uid(95)]
        self.assertEqual(sorted((ts, line) for _, ts, line in safe),
                         sorted((ns(ts), safe_line(kind, uid(1000 + n))) for n, (kind, ts) in enumerate(zip(kinds, stamps))))
        self.assertTrue(all(set(labels) == {*SAFE_LABELS, 'pod_uid', 'filename'} and SAFE_LABELS.items() <= labels.items()
                            for labels, _, _ in safe))
        self.assertFalse([line for labels, _, line in run.entries
                          if 'synthetic-secret' in line or (uid(95) in labels.get('filename', '') and 'pod_uid' not in labels)])

class ExposureTests(unittest.TestCase):
    def test_outgoing_lines_only_and_no_stream_labels(self):
        config = next(d['data']['config.alloy'] for d in rendered() if 'config.alloy' in d.get('data', {}))
        marker = 'syntheticMarker0123456789'
        fixtures = {
            'credential': ['Authorization: Bearer ' + marker, 'Basic ' + marker,
                           '-----BEGIN ' + 'OPENSSH PRIVATE KEY-----', 'ghp_' + marker,
                           'postgres://user:' + marker + '@db/', 'eyJ' + marker + '.eyJ' + marker + '.' + marker],
            'parameter': ['?X-Plex-Token=' + marker, '?apikey=' + marker, 'api_key%3D' + marker,
                          json.dumps(dict(password=marker)), 'access_token=' + marker],
            'metadata': ['/v1/vaults/' + marker, '/items?filter=title%20eq%20' + marker],
            'benign': [SENTINEL, 'password: [REDACTED]', 'secret://reference', 'token=hmac-sha256:' + '0'*64,
                       'Scan starting sessionId=' + uid(400), 'filter=title', '/v1/ completed (200: -) in 0s'],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / 'pods'
            source = pod('other', 'demo-xyzbc', 'demo', 'demo', 'demo', 'server', 'demo', uid(401))
            lines = [line for rows in fixtures.values() for line in rows]
            write_pod(root, source, [cri(line) for line in lines] + [
                f'{CRI_TS} stdout P Authoriz', cri('ation: Bearer ' + marker)])
            # Existing drops and projected JSON must not count as exposures.
            write_pod(root, ORDINARY, [cri('?X-Plex-Token=' + marker)])
            api = pod('identity-system', 'demo-api', 'demo', 'demo', 'demo', 'server', 'connect-api', uid(402))
            write_pod(root, api, [cri(json.dumps(dict(log_message=(
                f'client GET /v1/vaults/{marker} completed (200: OK) in 1ms'))))])
            safe = hindsight(uid(403))
            write_pod(root, safe, [cri(event(UUID, EVENTS[0], 'Bearer ' + marker))])
            run = run_alloy(config, pathlib.Path(tmp) / 'run', has_sentinel, root,
                            [source, ORDINARY, api, safe], scrape=True)
            self.assertCountEqual([line for labels, _, line in run.entries if labels.get('namespace') == 'other'],
                                  lines + [fixtures['credential'][0]])
            self.assertEqual(len(run.entries), len(lines) + 3)
            self.assertNotIn(marker, run.metrics)
            samples = [line for line in run.metrics.splitlines() if line.startswith('loki_process_custom_exposure_')]
            expected = dict(scanned=len(run.entries), credential=len(fixtures['credential']) + 1,
                            parameter=len(fixtures['parameter']), metadata=len(fixtures['metadata']))
            self.assertCountEqual(samples, [
                f'loki_process_custom_exposure_{key}_total{{component_id="loki.process.exposure",component_path="/",scan="exposure"}} {value}'
                for key, value in expected.items()])


class CredentialContainmentTests(unittest.TestCase):
    def test_broad_pipeline(self):
        config = next(d['data']['config.alloy'] for d in rendered() if 'config.alloy' in d.get('data', {}))
        private = 'synthetic-secret'
        targets = [ORDINARY]
        expected = {}
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / 'pods'
            write_pod(root, ORDINARY, [cri(SENTINEL)])

            def add(namespace, app, container, lines):
                controller = f'{app}-6d4c8f7b9'
                meta = pod(namespace, controller + '-xyzbc', controller, app, app,
                           'server', container, uid(200 + len(targets)))
                targets.append(meta)
                write_pod(root, meta, lines)

            for namespace, app in [('network', 'envoy'), ('media', 'sonarr')]:
                add(namespace, app, app, [
                    cri('GET /health HTTP/1.1'),
                    cri('GET /stream?x-PLEX-Token=' + private),
                    cri('GET /stream%3FX%2DPlex%2DToken%3D' + private),
                    cri('GET /stream?%61pikey=' + private),
                    cri('https://prowlarr/api?t=search\\u0026APIKEY=' + private),
                    cri('Api-Key: ' + private),
                    f'{CRI_TS} stdout P X-Plex-To', cri('ken=' + private),
                ])

            def connector(source, namespace, app, container, cases):
                lines = [cri(private), cri('{"msg":"action run completed",'), cri('{}')]
                for record, _ in cases:
                    lines.append(cri(json.dumps(dict(record, token=private, data={'password': private}))))
                add(namespace, app, container, lines)
                expected[source] = (namespace, app, container, [safe for _, safe in cases if safe])

            runtime = 'runtime request completed'
            actions = [
                dict(msg='action run completed', ok=True, auditPersisted=True),
                dict(msg='action run failed', ok=False, auditPersisted=False),
                dict(msg='action run cancelled', ok=False, auditPersisted=True),
                dict(msg='action run rejected'), dict(msg='run audit persistence failed'),
                dict(msg='run audit retention failed'),
            ]
            cases = [(dict(a, actionId=private, error=private), a) for a in actions]
            cases += [
                (dict(msg=private), None),
                (dict(msg='action run failed ' + private), None),
                (dict(msg='action run failed', ok=private, auditPersisted=private), dict(msg='action run failed')),
                (dict(msg=runtime, method=private, path=private, status=private), dict(msg=runtime)),
                (dict(msg=runtime, method='GET', path='/health', status=200, cancelled=False),
                 dict(msg=runtime, method='GET', path='/health', status='200', cancelled=False)),
                (dict(msg=runtime, method=private, path='/health', status=503, cancelled=True),
                 dict(msg=runtime, path='/health', status='503')),
            ]
            cases.extend((dict(msg=runtime, path=private, method=private, status=s),
                          dict(msg=runtime, status=str(s))) for s in (401, 503, 200))
            connector('open_connector', 'mcp', 'open-connector', 'open-connector', cases)

            cases = [(dict(log_message=private), None),
                     (dict(log_message=private + ' completed ('), dict(log_message='unknown completed ('))]
            for method, path, status in [('GET', '/health', 200), ('GET', '/heartbeat', 503),
                                         ('GET', '/v1/', 200), ('POST', '/v1/', 201),
                                         ('PATCH', '/v1/', 403), ('DELETE', '/v1/', 404)]:
                url = path + (f'vaults/{private}/items?filter=title%20eq%20{private}' if path == '/v1/' else '')
                message = f'{private} {method} {url} completed ({status}: {private}) in 1.2ms'
                safe = f'- {method} {path} completed ({status}: -) in 0s'
                cases.append((dict(log_message=message), dict(log_message=safe)))
            for source, namespace, app in [('onepassword_eso', 'external-secrets', 'onepassword-connect'),
                                           ('onepassword_entra', 'identity-system', 'onepassword-connect'),
                                           ('onepassword_homelab', 'mcp', 'onepassword-connect'),
                                           ('onepassword_lumose', 'mcp', 'onepassword-connect-lumose')]:
                connector(source, namespace, app, 'connect-api', cases)

            receiver = run_alloy(config, pathlib.Path(tmp) / 'run', has_sentinel, root, targets)
            entries = receiver.entries
            self.assertFalse(any(private.encode() in payload for payload in receiver.payloads))
            self.assertNotIn('connector_valid', repr(entries))
            self.assertEqual(sum(line == SENTINEL for _, _, line in entries), 1)
            for app in ('sonarr', 'envoy'):
                self.assertEqual([line for labels, _, line in entries if labels['app'] == app],
                                 ['GET /health HTTP/1.1'])
            for source, (namespace, app, container, safe) in expected.items():
                lines = [line for labels, _, line in entries
                         if (labels['namespace'], labels['app'], labels['container']) == (namespace, app, container)]
                self.assertCountEqual([json.loads(line) for line in lines], safe, source)
                # Entra uses the same collector projection without an INF-01 feed.
                if source != 'onepassword_entra' and os.environ.get('LOGCLI'):
                    self.check_wazuh(source, lines)

    def test_missing_projection_drops_original(self):
        config = next(d['data']['config.alloy'] for d in rendered() if 'config.alloy' in d.get('data', {}))
        broken = without(config, 'loki.process "broad"', 'stage.template', 'connector_summary')
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / 'pods'
            write_pod(root, ORDINARY, [cri(SENTINEL)])
            targets = [ORDINARY]
            sources = [('mcp', 'connect-api'), ('mcp', 'open-connector'),
                       ('external-secrets', 'connect-api'), ('identity-system', 'connect-api')]
            for n, (namespace, container) in enumerate(sources):
                meta = pod(namespace, 'changed-name-' + str(n), 'changed', '', '', '', container, uid(300 + n))
                targets.append(meta)
                write_pod(root, meta, [cri('{"msg":"action run rejected","key":"synthetic-secret"}')])
            run = run_alloy(broken, pathlib.Path(tmp) / 'broken', has_sentinel, root, targets)
            self.assertEqual([line for _, _, line in run.entries], [SENTINEL])

    def check_wazuh(self, source, lines):
        path = ROOT / 'kubernetes/apps/siem/wazuh/app/identity.py'
        spec = importlib.util.spec_from_file_location('identity', path)
        identity = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(identity)
        pipeline = identity.QUERIES[source].split('"}', 1)[1].removesuffix(' [1m]))')
        result = subprocess.run([os.environ['LOGCLI'], 'query', '--stdin', '--quiet', '-o', 'raw',
                                 '{job="stdin"}' + pipeline + ' | line_format `{{.inf_result}}`'],
                                input=''.join(line + '\n' for line in lines), text=True,
                                capture_output=True, timeout=15, check=True)
        outcomes = (list(identity.RUNTIME) + ['audit_failure', 'unknown', 'unknown']
                    if source == 'open_connector' else list(identity.CONNECT) + ['unknown'])
        self.assertCountEqual(result.stdout.splitlines(), outcomes, source)


class SpireAuditTests(unittest.TestCase):
    def test_only_successful_routine_reads_are_dropped(self):
        config = next(d['data']['config.alloy'] for d in rendered() if 'config.alloy' in d.get('data', {}))
        agent = 'spiffe://homelab0.org/spire/agent/k8s_psat/prox-ops/' + UUID
        manager = 'caller_gid=1000 caller_path=/spire-controller-manager caller_uid=1000'
        entry, bundle = 'entry.v1.Entry', 'bundle.v1.Bundle'

        def line(auth, caller, method, service, status='success', level='info', extra=''):
            return (f'time="{CRI_TS}" level={level} msg="API accessed" {auth} {caller} method={method} '
                    f'request_id={UUID} service={service} status={status} {extra}subsystem_name=api type=audit')

        def by(caller_id):
            return f'caller_addr="10.0.0.1:40000" caller_id="{caller_id}"'

        as_agent, nobody = 'authorized_as=agent authorized_via=datastore', 'authorized_as=nobody authorized_via='
        local = 'authorized_as=local authorized_via=transport'
        sync = 'SyncAuthorizedEntries'
        routine = [
            line(as_agent, by(agent), sync, entry),
            line(nobody, by(agent), 'GetBundle', bundle).replace('type=audit', 'trust_domain_id=homelab0.org type=audit'),
            line(nobody, manager, 'GetBundle', bundle),
            line(local, manager, 'ListEntries', entry),
            line(local, manager, 'ListFederationRelationships', 'trustdomain.v1.TrustDomain'),
        ]
        kept = [
            # Joining, renewing and issuing certificates, and changing registrations.
            line(nobody, 'caller_addr="10.0.0.1:40000"', 'AttestAgent', 'agent.v1.Agent', extra='node_attestor_type=k8s_psat '),
            line(as_agent, by(agent), 'RenewAgent', 'agent.v1.Agent'),
            line(as_agent, by(agent), 'BatchNewX509SVID', 'svid.v1.SVID'),
            line(local, manager, 'BatchCreateEntry', entry),
            line(local, manager, 'BatchDeleteEntry', entry),
            # Failures, and the same reads by anyone else.
            line(as_agent, by(agent), sync, entry, 'error', 'error', 'status_code=Internal '),
            line(as_agent, by(agent), sync, entry, 'error'),
            line(nobody, by(agent), sync, entry, 'error', extra='status_code=PermissionDenied '),
            line(local, manager, 'ListEntries', entry, 'error'),
            line(nobody, 'caller_addr="10.0.0.9:40000"', 'GetBundle', bundle),
            line(nobody, by('spiffe://homelab0.org/ns/other/sa/other'), 'GetBundle', bundle),
            line(nobody, by('spiffe://example.org/spire/agent/k8s_psat/prox-ops/' + UUID), 'GetBundle', bundle),
            line(local, 'caller_gid=0 caller_path=/opt/spire/bin/spire-server caller_uid=0', 'ListEntries', entry),
            # A routine line quoted inside another message, and other log lines.
            f'time="{CRI_TS}" level=warning msg="quoted" error="{routine[0]}"'.replace('msg="API accessed"', 'msg=API'),
            f'time="{CRI_TS}" level=info msg="X509 CA activated" subsystem_name=ca_manager',
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / 'pods'
            write_pod(root, ORDINARY, [cri(SENTINEL)])
            server = pod('spire-server', 'spire-server-0', 'spire-server', 'server', 'spire', 'server',
                         'spire-server', uid(500), pod_controller_kind='StatefulSet')
            elsewhere = pod('other', 'other-0', 'other', 'server', 'spire', 'server', 'spire-server', uid(501))
            write_pod(root, server, [cri(x) for x in routine + kept])
            write_pod(root, elsewhere, [cri(routine[0])])
            targets = [ORDINARY, server, elsewhere]
            done = lambda entries: has_sentinel(entries) and any(kept[-1] == x for _, _, x in entries)
            run = run_alloy(config, pathlib.Path(tmp) / 'run', done, root, targets, scrape=True)
            seen = lambda r, ns_: [x for labels, _, x in r.entries if labels['namespace'] == ns_]
            self.assertCountEqual(seen(run, 'spire-server'), kept)
            self.assertEqual(seen(run, 'other'), [routine[0]])
            self.assertRegex(run.metrics, r'loki_process_dropped_lines_total\{[^}]*reason="spire_routine_read"[^}]*\} ' + str(len(routine)) + r'\b')
            # The assertions above must notice a filter that ignores the outcome.
            loose = swap(config, 'status=success subsystem_name=api ', 'status=', 2)
            run = run_alloy(loose, pathlib.Path(tmp) / 'loose', done, root, targets)
            self.assertNotEqual(sorted(seen(run, 'spire-server')), sorted(kept))


class StaticLoggingTests(unittest.TestCase):
    """Checks that need neither the Alloy binary nor the chart."""

    def test_hindsight_api_emits_the_json_the_safe_pipeline_parses(self):
        api_env = yaml.safe_load(HINDSIGHT.read_text())['spec']['values']['api']['env']
        self.assertEqual(api_env['HINDSIGHT_API_LOG_LEVEL'], 'info')
        self.assertEqual(api_env['HINDSIGHT_API_LOG_FORMAT'], 'json')
        self.assertEqual(api_env['HINDSIGHT_API_LOG_JSON_FIELDS'], 'severity,message,timestamp,logger')

    def test_logging_archive_rejects_extra_member_and_workflow_is_read_only(self):
        workflow = WORKFLOW.read_text()
        self.assertIn('permissions:\n  contents: read', workflow)
        self.assertIn('hindsight-logging-ci-assets.py', workflow)
        self.assertIn('persist-credentials: false', workflow)
        spec = importlib.util.spec_from_file_location('logging_assets', ASSETS)
        assets = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(assets)
        with tempfile.TemporaryDirectory() as directory:
            archive = pathlib.Path(directory) / 'alloy.zip'
            with zipfile.ZipFile(archive, 'w') as zf:
                zf.writestr('alloy-linux-amd64', b'synthetic')
                zf.writestr('unexpected', b'extra')
            with self.assertRaisesRegex(ValueError, 'archive checksum mismatch'):
                assets.verified_alloy(archive, pathlib.Path(directory) / 'binary')
            with mock.patch.object(assets, 'digest', return_value=assets.ALLOY_ARCHIVE):
                with self.assertRaisesRegex(ValueError, 'unsafe archive members'):
                    assets.verified_alloy(archive, pathlib.Path(directory) / 'binary')
            self.assertFalse((pathlib.Path(directory) / 'binary').exists())

if __name__ == '__main__':
    unittest.main()
