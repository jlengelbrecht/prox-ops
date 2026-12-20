"""Offline Tetragon projection, replay, mTLS and rendered isolation checks."""
import http.client
import importlib.util
import json
from pathlib import Path
import ssl
import subprocess
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import yaml

APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem/wazuh/app"
spec = importlib.util.spec_from_file_location("krt", APP / "krt.py")
krt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(krt)
MINER = "detect-cryptominers"
PRIV = "fileflows-privilege-monitor"
PROBE = "krt-sentinel"
LABELS = dict(krt.SOURCE, node_name="node-1", pod="tetragon-123ab")
NOW = krt.timestamp("2026-12-19T04:00:00.123Z")[1]


def source(policy=MINER, number=0):
    workload = "sonarr" if policy.startswith("sonarr-") else "worker"
    pod = dict(workload="sentinel-index" if policy == PROBE else workload,
               namespace="siem" if policy == PROBE else "media", name="private-marker")
    probe = dict(action="KPROBE_ACTION_POST", process=dict(pod=pod, binary="private-marker"),
                 policy_name=policy, args=["private-marker"])
    key = "process_kprobe"
    if policy.endswith("-xmrig"):
        key = "process_tracepoint"
        probe["action"] = "KPROBE_ACTION_NOTIFYENFORCER"
    elif policy.endswith("-runtime-socket"):
        probe["action"] = "KPROBE_ACTION_OVERRIDE"
    return {key: probe, "node_name": "node-1", "time": f"2026-12-19T04:00:00.{number:09d}Z"}


def fixed_clock(offset=0):
    return lambda: NOW + (offset + 5) * krt.SECOND


def row(policy=MINER, number=0):
    return json.loads(krt.project(LABELS, json.dumps(source(policy, number)), policy, NOW)[0])


def lab_identity(root):
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=root, check=True, capture_output=True)

    openssl("req", "-new", "-x509", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-keyout", "ca.key", "-out", "ca.crt", "-subj", "/CN=lab-ca", "-addext", "keyUsage=critical,keyCertSign,cRLSign")

    def identity(name, server=False):
        (root / "ext").write_text("authorityKeyIdentifier=keyid:always\nsubjectAltName=DNS:" + name + "\n")
        openssl("req", "-new", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-keyout", "tls.key", "-out", "csr", "-subj", "/CN=" + name)
        openssl("x509", "-req", "-in", "csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-CAcreateserial", "-extfile", "ext", "-out", "tls.crt")
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH,
                                         cafile=str(root / "ca.crt"))
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_cert_chain(root / "tls.crt", root / "tls.key")
        return ctx

    return identity


class Feed(unittest.TestCase):
    def test_boundary(self):
        for policy in krt.POLICIES:
            item = row(policy)
            self.assertEqual(set(item["krt"]), krt.FIELDS)
            self.assertNotIn("private-marker", json.dumps(item))
            self.assertEqual(item["krt"]["policy"], policy)
            for key in krt.FIELDS:
                with self.assertRaises(ValueError):
                    krt.canonical({"krt": {k: v for k, v in item["krt"].items() if k != key}}, NOW)
        for bad in (dict(policy="media-process-execution"), dict(action="override"), dict(namespace="siem"),
                    dict(binary="x"), dict(workload="bad/path"), dict(node=""), dict(event_time="2026-12-19T04:00:02Z")):
            with self.assertRaises(ValueError):
                krt.canonical({"krt": row()["krt"] | bad}, NOW)
        with self.assertRaises(ValueError):
            krt.canonical(row(), NOW + 361 * krt.SECOND)
        for bad in (dict(pod="tetragon-fake-agent"), dict(node_name="node-2"), dict(app="other"),
                    dict(namespace="media"), dict(container="tetragon")):
            with self.assertRaises(ValueError):
                krt.project(LABELS | bad, json.dumps(source()), MINER, NOW)
        with self.assertRaises(ValueError):
            krt.project(LABELS, json.dumps(source()).replace("POST", "OVERRIDE"), MINER, NOW)
        with self.assertRaises(ValueError):
            krt.project(LABELS, json.dumps(source()), PRIV, NOW)
        with self.assertRaises(ValueError):
            json.loads('{"krt":1,"krt":2}', object_pairs_hook=krt.unique)

    def test_guard_contracts(self):
        for prefix in ("sonarr", "media"):
            for suffix, action, key in (("xmrig", "notify_enforcer", "process_tracepoint"),
                                        ("runtime-socket", "override", "process_kprobe")):
                policy = f"{prefix}-{suffix}"
                event = source(policy)
                item = row(policy)["krt"]
                self.assertEqual(item["action"], action)
                other = "process_kprobe" if key == "process_tracepoint" else "process_tracepoint"
                wrong = "sonarr" if prefix == "media" else "other"
                for change in (dict(namespace="other"), dict(workload=wrong), dict(action="post"),
                               dict(action="override" if suffix == "xmrig" else "notify_enforcer")):
                    with self.assertRaises(ValueError):
                        krt.canonical({"krt": item | change}, NOW)
                for change in ({other: event[key]}, {key: event[key] | dict(action="KPROBE_ACTION_POST")},
                               {key: event[key] | dict(action="KPROBE_ACTION_CLEANUPENFORCERNOTIFICATION")}):
                    with self.assertRaises(ValueError):
                        krt.project(LABELS, json.dumps(event | change), policy, NOW)
                with patch.object(krt.http.client, "HTTPConnection") as conn:
                    reply = conn.return_value.getresponse.return_value
                    reply.status = 200
                    reply.read.return_value = b'{"status":"success","data":{"resultType":"streams","result":[]}}'
                    self.assertEqual(krt.query(policy, NOW), [])
                    params = parse_qs(urlparse(conn.return_value.request.call_args.args[1]).query)
                    self.assertIn(f'|= "{key}"', params["query"][0])
                    self.assertIn(f'"{policy}"', params["query"][0])
                    self.assertEqual(params["limit"], ["33"])

    def test_lost_ack_restart_partial_write_and_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.json"
            journal = krt.Journal(path)
            with self.assertRaises(ValueError):
                journal.commit([row(), row() | {"extra": 1}], NOW)
            self.assertFalse(path.exists())
            self.assertEqual(journal.commit([row(), row()], NOW), 1)
            with path.open("ab") as f:
                f.write(b'{"krt":')
            journal = krt.Journal(path)
            self.assertEqual(journal.commit([row()], NOW), 0)
            self.assertEqual(path.read_bytes().count(b"\n"), 1)
            before = path.read_bytes()
            inode = path.stat().st_ino
            with patch.object(krt, "JOURNAL_LIMIT", len(before)), self.assertRaises(krt.Busy):
                journal.commit([row(PRIV)], NOW)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(journal.commit([row(PRIV)], NOW), 1)
            self.assertEqual(inode, path.stat().st_ino)
            self.assertEqual([json.loads(line) for line in path.read_bytes().splitlines()], [row(), row(PRIV)])
            journal = krt.Journal(path)
            self.assertEqual(journal.commit([row(), row(PRIV)], NOW), 0)
            with patch.object(krt.os, "fsync", side_effect=OSError), self.assertRaises(OSError):
                journal.commit([row(PROBE)], NOW)
            self.assertEqual(journal.commit([row(PROBE)], NOW), 0)
            with patch.object(krt, "LIMIT", 1):
                self.assertEqual(journal.commit([row(MINER, 1)], NOW), 1)
                with self.assertRaises(krt.Busy):
                    journal.commit([row(MINER, 2)], NOW)
                self.assertEqual(journal.commit([row(PRIV, 1)], NOW), 1)
            metric = Path(tmp) / "krt.prom"
            journal.publish(metric)
            self.assertIn(f'signal="{PRIV}"', metric.read_text())
            self.assertIn(f"wazuh_krt_journal_bytes {path.stat().st_size}", metric.read_text())
            self.assertNotIn("worker", metric.read_text())

    def test_poll_overflow_malformed_and_independent_retry(self):
        def streams(policy, end):
            values = [[str(end), json.dumps(source(policy, i))] for i in range(33 if policy == MINER else 1)]
            if policy == PRIV:
                values.append([str(end), "malformed"])
            return [{"stream": LABELS, "values": values}]

        with patch.object(krt, "query", side_effect=streams), patch.object(krt, "send", return_value=0) as send:
            self.assertFalse(krt.poll(clock=fixed_clock()))
            self.assertEqual([len(call.args[0]) for call in send.call_args_list], [32, 1, 1, 1, 1, 1])
        with patch.object(krt, "query", return_value=[]), patch.object(krt, "send", side_effect=[OSError()] + [0] * 6) as send:
            self.assertFalse(krt.poll(True, clock=fixed_clock()))
            self.assertEqual(send.call_count, 7)

    def test_each_policy_gets_a_fresh_window(self):
        now = NOW + krt.WINDOW + 5 * krt.SECOND
        delivered = []

        def streams(policy, end):
            nonlocal now
            now += 9 * krt.SECOND
            stamp = end - krt.WINDOW
            event = source(policy)
            event["time"] = krt.datetime.datetime.fromtimestamp(
                stamp // krt.SECOND, krt.datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123Z")
            return [{"stream": LABELS, "values": [[str(stamp), json.dumps(event)]]}]

        def commit(lines):
            nonlocal now
            now += 7 * krt.SECOND
            for line in lines:
                _, stamp = krt.canonical(json.loads(line), now)
                delivered.append((now - stamp) // krt.SECOND)
            return len(lines)

        with patch.object(krt, "query", side_effect=streams), patch.object(krt, "send", side_effect=commit):
            self.assertTrue(krt.poll(clock=lambda: now))
        self.assertEqual(delivered, [321] * 6)

    def test_late_source_cannot_expire_the_whole_batch(self):
        def streams(policy, end):
            if policy != MINER:
                return []
            old = source() | {"time": "2026-12-19T03:54:10Z"}
            return [{"stream": LABELS, "values": [[str(end), json.dumps(v)] for v in (old, source())]}]

        with patch.object(krt, "query", side_effect=streams), patch.object(krt, "send", return_value=0) as send:
            self.assertFalse(krt.poll(clock=fixed_clock()))
            line, = send.call_args_list[0].args[0]
            self.assertEqual(json.loads(line), row())

    def test_isolation(self):
        objects = {(d["kind"], d["metadata"]["name"]): d["spec"] for d in
                   yaml.safe_load_all(subprocess.check_output(["kustomize", "build", APP])) if "spec" in d}
        reader = "wazuh-krt-reader"
        pod = objects["Deployment", reader]["template"]
        self.assertFalse(pod["spec"]["automountServiceAccountToken"])
        self.assertEqual(objects["Certificate", reader]["dnsNames"], [krt.CLIENT])
        self.assertEqual(objects["Certificate", "wazuh-krt-server"]["dnsNames"], [krt.SERVER])
        policy = objects["NetworkPolicy", reader]
        self.assertEqual(policy["ingress"], [])
        self.assertEqual({p["port"] for rule in policy["egress"] for p in rule["ports"]}, {53, 3100, 8446})
        allow, = objects["NetworkPolicy", "wazuh-krt-receive"]["ingress"]
        self.assertEqual(allow, {"from": [{"podSelector": {"matchLabels": pod["metadata"]["labels"]}}],
                                 "ports": [{"port": 8446, "protocol": "TCP"}]})
        core = objects["StatefulSet", "wazuh-core"]["template"]["spec"]
        receiver, = [c for c in core["containers"] if c["name"] == "krt-receiver"]
        self.assertEqual([m["subPath"] for m in receiver["volumeMounts"] if m["name"] == "state"], ["krt-feed"])
        for c in (receiver, pod["spec"]["containers"][0]):
            self.assertTrue(c["securityContext"]["runAsNonRoot"])
            self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
            self.assertEqual(c["securityContext"]["capabilities"]["drop"], ["ALL"])

    def test_tls_identity_rotation_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            identity = lab_identity(root)
            with krt.Receiver(("127.0.0.1", 0), krt.Handler) as server:
                server.tls = identity("localhost", True)
                server.journal = krt.Journal(root / "events.json")
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()

                def submit(name, path="/krt"):
                    client = http.client.HTTPSConnection("localhost", server.server_port, context=identity(name), timeout=3)
                    try:
                        client.request("POST", path, json.dumps([row()]), {"Content-Type": "application/json"})
                        result = client.getresponse()
                        return result.status, result.read()
                    finally:
                        client.close()

                try:
                    with patch.object(krt.time, "time_ns", return_value=NOW), patch.object(
                            server.journal, "publish", return_value=None):
                        with self.assertRaises(OSError):
                            submit("other.siem.svc")
                        self.assertEqual(submit(krt.CLIENT, "/audit")[0], 400)
                        self.assertEqual(submit(krt.CLIENT), (200, b"1"))
                        self.assertEqual(submit(krt.CLIENT), (200, b"0"))
                finally:
                    server.shutdown()
                    worker.join()

    def test_receiver_outage_and_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity = lab_identity(root)
            journal = krt.Journal(root / "events.json")
            # Hold the port without listening so no other process can receive
            # the drill, even during the outage. Use a fresh ephemeral CA.
            with krt.Receiver(("127.0.0.1", 0), krt.Handler, bind_and_activate=False) as server:
                server.server_bind()
                server.tls = identity("localhost", True)
                server.journal = journal
                client = identity(krt.CLIENT)
                connect = http.client.HTTPSConnection

                def loopback(host, port, **kwargs):
                    self.assertEqual((host, port), (krt.SERVER, 8446))
                    return connect("localhost", server.server_port, **kwargs)

                def streams(policy, end):
                    if end - krt.WINDOW > NOW:
                        return []
                    if policy != MINER:
                        if policy not in ("sonarr-xmrig", "media-runtime-socket"):
                            return []
                        return [{"stream": LABELS, "values": [[str(NOW), json.dumps(source(policy))]]}]
                    events = [source(policy, i) for i in range(3)]
                    for event, workload in zip(events, ["one", "one", "two"]):
                        event["process_kprobe"]["process"]["pod"]["workload"] = workload
                    return [{"stream": LABELS, "values": [[str(NOW), json.dumps(e)] for e in events]}]

                with patch.object(krt, "query", side_effect=streams), patch.object(
                        krt, "context", return_value=client), patch.object(
                        krt, "http", SimpleNamespace(client=SimpleNamespace(HTTPSConnection=loopback))), patch.object(
                        journal, "publish", side_effect=lambda: krt.Journal.publish(journal, root / "lab.prom")):
                    with self.assertRaises(ConnectionRefusedError):
                        krt.send([])
                    for offset in range(0, 240, 30):
                        self.assertFalse(krt.poll(clock=fixed_clock(offset)))
                    self.assertFalse(journal.path.exists())
                    server.server_activate()
                    worker = Thread(target=server.serve_forever, daemon=True)
                    worker.start()
                    try:
                        with patch.object(krt.time, "time_ns", return_value=NOW + 275 * krt.SECOND):
                            self.assertTrue(krt.poll(clock=fixed_clock(240)))
                            first = journal.path.read_bytes()
                            self.assertTrue(krt.poll(clock=fixed_clock(270)))
                            self.assertEqual(first, journal.path.read_bytes())
                        rows = [json.loads(line)["krt"] for line in first.splitlines()]
                        self.assertEqual([r["workload"] for r in rows[:3]], ["one", "one", "two"])
                        self.assertCountEqual([r["action"] for r in rows[3:]], ["override", "notify_enforcer"])
                        self.assertEqual(len({r["event_time"] for r in rows}), 3)
                        self.assertNotIn(b"private-marker", first)
                        # An empty successful poll beyond the replay window
                        # cannot recover missed records on a fresh receiver.
                        late = krt.Journal(root / "late.json")
                        server.journal = late
                        with patch.object(krt.time, "time_ns", return_value=NOW + 335 * krt.SECOND):
                            with patch.object(late, "publish", side_effect=lambda: krt.Journal.publish(late, root / "late.prom")):
                                self.assertTrue(krt.poll(clock=fixed_clock(330)))
                        self.assertEqual(late.path.read_bytes(), b"")
                    finally:
                        server.shutdown()
                        worker.join()
