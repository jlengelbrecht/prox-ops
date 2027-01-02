"""Exercise real intake, receipt writers and the advisory contract on scratch files."""

import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT / sub) for sub in ("inspection", "intake/app", "release/app", "yara-x/app")
]
import assets
import authority
import correlation
import decision
import inspect_job
import publication
import reinspect
import revalidate
import shadow
import whole

import intake

VIDEO = bytes.fromhex("000000106674797069736f6d00000000")
INTENT = whole.sha(b"synthetic-request-generation-1")
ROUTES = [("q", "tv-sonarr"), ("sab", "sonarr"), ("q", "radarr"), ("sab", "radarr")]


def encode(value):
    return json.dumps(value, sort_keys=True).encode()


class Contract(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for folder in ("av", "reports", "inbox", "state", "q", "sab"):
            (self.root / folder).mkdir()
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(intake, "ROOT", self.root))
        self.enterContext(patch.object(inspect_job, "AV", self.root / "av"))
        self.enterContext(patch.object(inspect_job, "REPORT", self.root / "reports"))
        self.db = intake.ledger()
        self.addCleanup(self.db.close)
        self.now = int(time.time())
        self.clock = self.enterContext(patch("time.time", return_value=self.now))
        manifest = (ROOT / "clamav/app/deployment.yaml").read_text()
        versions = set(
            re.findall(r"image: docker.io/clamav/clamav:([^@]+)@sha256:", manifest)
        )
        (version,) = versions
        self.policy = {
            "engine": "ClamAV " + version,
            "pack": whole.sha(b"fixture rules"),
            "intent": INTENT,
        }
        stamp = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(self.now))
        self.database = self.policy["engine"] + "/12345/" + stamp
        self.enterContext(
            patch.object(
                inspect_job,
                "antivirus",
                return_value={
                    "av": "ok",
                    "database": self.database,
                    "freshness": "verified",
                },
            )
        )
        self.enterContext(patch.object(inspect_job, "yara", return_value="no-hit"))
        self.enterContext(
            patch.object(inspect_job, "video", side_effect=inspect_job.mp4_brand)
        )
        read = inspect_job.read

        def fixture_read(path, limit):
            if path == Path("/engine/pilot.yar"):
                return b"fixture rules"
            return read(path, limit)

        self.enterContext(patch.object(inspect_job, "read", side_effect=fixture_read))
        self.seq = 0

    def submit(self, route=("q", "tv-sonarr"), members=None):
        source, category = route
        self.seq += 1
        generation = f"{self.seq:032x}"
        self.identity = getattr(self, "repeat", source + str(self.seq))
        base = self.root if source == "q" else self.root / "NZB/Complete" / category
        job = base / generation
        job.mkdir(parents=True)
        members = members or {"first.mp4": VIDEO, "second.mp4": VIDEO}
        for name, data in members.items():
            (job / name).write_bytes(data)
        if source == "sab":
            history = {
                "nzo_id": self.identity,
                "status": "Completed",
                "category": category,
                "storage": str(job),
            }
            return whole.usenet(
                self.root,
                self.root / source,
                generation,
                self.identity,
                lambda _: history,
                lambda _: False,
            )
        files = [
            {
                "name": generation + "/" + name,
                "progress": 1,
                "priority": 1,
                "size": len(data),
            }
            for name, data in members.items()
        ]
        row = {
            "hash": self.identity,
            "state": "stoppedUP",
            "progress": 1,
            "amount_left": 0,
            "uploaded": 0,
            "category": category,
            "size": sum(f["size"] for f in files),
            "content_path": str(job),
        }
        return whole.torrent(
            self.root,
            self.root / source,
            generation,
            self.identity,
            lambda _: row,
            lambda _: files,
            lambda _: None,
        )

    def collect(self, key):
        (self.header,) = self.db.execute(
            "SELECT manifest FROM batches WHERE attempt=?", (key,)
        ).fetchone()
        head = json.loads(self.header)
        frozen = decision.bind(self.header, **self.policy)
        self.args = {
            "frozen": frozen,
            "current": frozen,
            "av": [],
            "reports": [],
            "quarantined": False,
        }
        for item in head["members"]:
            name = whole.member_name(key, item)
            path = self.root / "inbox" / name
            if path.exists():
                for stage, folder in (("av", "av"), ("combine", "reports")):
                    inspect_job.process(path, stage)
                    self.args[folder].append(
                        (name, (self.root / folder / name).read_bytes())
                    )

    def run_job(self, route=ROUTES[0], members=None):
        key = self.submit(route, members)
        intake.process(self.db, route[0], key, 8)
        self.collect(key)
        if hasattr(self, "feed"):
            self.link(route)

    def check(self, expected="hold", reason=None, **updates):
        result = decision.evaluate(self.db, **(self.args | updates))
        self.assertEqual(result["disposition"], expected, result)
        self.assertEqual(result["expires"] is not None, expected == "candidate")
        if reason:
            self.assertIn(reason, result["reasons"])
        return result

    def change(self, stage="reports", **fields):
        name, raw = self.args[stage][0]
        return [(name, encode(json.loads(raw) | fields)), *self.args[stage][1:]]

    def test_routes_and_duplicate_content(self):
        for route in ROUTES:
            with self.subTest(route=route):
                self.run_job(route)
                result = self.check("candidate")
                self.assertEqual(result["members"], 2)
                self.assertEqual(result["expires"], self.now + inspect_job.TTL)
                self.assertNotIn("first.mp4", str(result))
                self.assertNotIn(self.database, str(result))
                replay = self.check("candidate", reports=self.args["reports"][::-1] * 2)
                self.assertEqual(result, replay)

    def test_renovate_engine_and_rules_agree_with_release_checks(self):
        self.run_job()
        job, raw = self.args["av"][0]
        request = {
            "job": job,
            "policy": authority.POLICY,
            "route": "q",
            "until": self.now + 1,
            "action": "release",
        }
        report = json.loads(self.args["reports"][0][1])
        report["pack"] = assets.PACK
        authority.validate(job, VIDEO, request, json.loads(raw), report)
        self.assertEqual(shadow.PACK, assets.PACK)
        self.assertEqual(shadow.ENGINE, self.policy["engine"])

    def link(self, route):
        source, category = route
        manager = "radarr" if category == "radarr" else "sonarr"
        common = {
            "request": f"r{self.seq}",
            "grab": f"g{self.seq}",
            "manager": manager,
            "client": source + "-client",
            "target": f"t{self.seq}",
            "operation": "acquire",
            "revision": "1",
            "deletion": "0",
        }
        job = {"source": source, "category": category, "generation": f"{self.seq:032x}"}
        self.feed["requests"].append(
            dict(
                **common,
                status="active",
            )
        )
        self.feed["grabs"].append(
            dict(**common, **job, transport=whole.sha(self.identity.encode()))
        )
        self.feed["completions"].append(
            dict(
                **job,
                client=common["client"],
                identity=self.identity,
                manifest=whole.sha(self.header.encode()),
            )
        )
        self.publish()

    def publish(self):
        self.channel.write_bytes(encode(self.feed))

    def observer(self):
        for name in ("feed", "history"):
            (self.root / name).mkdir()
        self.channel = self.root / "feed/current.json"
        self.history = self.root / "history/shadow.db"
        correlation.initialize(self.history)
        self.feed = {
            "schema": correlation.SCHEMA,
            "at": self.now,
            "requests": [],
            "grabs": [],
            "completions": [],
        }

        self.enterContext(patch.object(shadow, "ROOT", self.root))
        self.enterContext(patch.object(shadow, "PACK", self.policy["pack"]))
        self.enterContext(
            patch.dict(shadow.OWNERS, dict.fromkeys(shadow.OWNERS, os.getuid()))
        )

    def watch_inputs(self):
        self.observer()
        headers = {}
        paths = {}
        for _ in range(2):
            self.run_job()
            key = json.loads(self.header)["attempt"]
            headers[key] = self.header.encode()
            paths[key] = f"{self.seq:032x}"
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 2)
        return {
            "feed": self.channel.read_bytes(),
            "headers": headers,
            "snapshot": lambda key: whole.snapshot(self.root, [paths[key]])[0],
            "exchange": self.exchange,
            "finished": lambda: True,
        }

    def exchange(self, old, new):
        self.assertEqual(self.channel.read_bytes(), old)
        if old != new:
            self.channel.write_bytes(new)
        return self.channel.read_bytes() == new

    def publisher(self):
        args = self.watch_inputs()
        path = self.root / "control.db"
        publication.commission(
            path, args["feed"], engine=self.policy["engine"], pack=self.policy["pack"]
        )
        gate = publication.Gate(
            path,
            args["headers"],
            lambda: whole.sha(self.channel.read_bytes()),
            args["snapshot"],
        )
        self.other, self.key = args["headers"]
        link = correlation.correlate(args["feed"])[self.key]
        self.pin = correlation.commitment(
            link, self.policy["engine"], self.policy["pack"]
        )
        return gate

    def proof(self, key):
        self.assertEqual(key, self.key)
        return self.db, reinspect.Evidence(
            key,
            self.pin,
            self.args["quarantined"],
            self.args["av"],
            self.args["reports"],
        )

    def confirm(self, key, nonce):
        self.assertEqual(key, self.key)
        return nonce, self.pin

    def recorded(self, gate):
        db = sqlite3.connect(gate.path.as_uri() + "?mode=ro", uri=True)
        try:
            return db.execute("SELECT attempt FROM simulated").fetchall()
        finally:
            db.close()

    def test_publisher_fresh_confirmation_and_single_spend(self):
        gate = self.publisher()

        def offline(key, nonce):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            gate.record(self.key, self.proof, offline)
        for response in (None, ("old", self.pin)):
            with self.assertRaises(ValueError):
                gate.record(self.key, self.proof, lambda *_, value=response: value)
        self.assertEqual(self.recorded(gate), [])
        gate.record(self.key, self.proof, self.confirm)
        with self.assertRaises(ValueError):
            gate.record(self.key, self.proof, self.confirm)
        self.assertEqual(self.recorded(gate), [(self.key,)])

    def test_publisher_pending_withdrawal_survives_restart(self):
        gate = self.publisher()
        changed = self.root / f"{1:032x}" / "first.mp4"
        changed.unlink()
        with self.assertRaises(ValueError):
            gate.record(self.key, self.proof, self.confirm)
        changed.write_bytes(VIDEO)
        with self.assertRaises(ValueError):
            gate.record(self.key, self.proof, self.confirm)
        with self.assertRaises(ValueError):
            gate.reconcile(lambda *_: False)
        raw = gate.reconcile(self.exchange)
        self.assertEqual(list(correlation.correlate(raw)), [self.key])
        self.assertEqual(json.loads(raw)["at"], self.now)
        gate.record(self.key, self.proof, self.confirm)
        self.publish()
        with self.assertRaises(ValueError):
            gate.reconcile(self.exchange)
        self.assertEqual(self.recorded(gate), [(self.key,)])

    def test_publisher_lost_ack_and_concurrent_deletion(self):
        gate = self.publisher()
        (self.root / f"{1:032x}" / "first.mp4").unlink()

        def interrupted(old, new):
            self.exchange(old, new)
            (self.root / f"{2:032x}" / "second.mp4").unlink()
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            gate.reconcile(interrupted)
        with self.assertRaises(ValueError):
            gate.record(self.key, self.proof, self.confirm)
        with patch.object(self, "exchange", wraps=self.exchange) as write:
            self.assertEqual(correlation.correlate(gate.reconcile(write)), {})
            write.assert_called_once()
            self.assertEqual(
                list(correlation.correlate(write.call_args.args[0])), [self.key]
            )
        with self.assertRaises(ValueError):
            gate.record(self.key, self.proof, self.confirm)
        self.assertEqual(self.recorded(gate), [])

    def test_publisher_rechecks_authority_and_clock_under_lock(self):
        gate = self.publisher()

        def delayed(key, nonce):
            with self.assertRaises(BlockingIOError):
                gate.reconcile(self.exchange)
            self.clock.return_value += publication.ROUND_SECONDS
            return nonce, self.pin

        with self.assertRaises(ValueError):
            gate.record(self.key, self.proof, delayed)
        self.clock.return_value = self.now + correlation.MAX_AGE - 1
        with self.assertRaises(ValueError):
            gate.record(self.key, self.proof, delayed)
        self.clock.return_value = self.now

        def cancel(key, nonce):
            self.channel.unlink()
            return nonce, self.pin

        with self.assertRaises(FileNotFoundError):
            gate.record(self.key, self.proof, cancel)
        self.assertEqual(self.recorded(gate), [])

    def test_publisher_expiry_between_evaluation_and_commit(self):
        gate = self.publisher()
        evaluate = decision.evaluate

        def tick(*args, **kwargs):
            result = evaluate(*args, **kwargs)
            self.assertEqual(result["disposition"], "candidate")
            self.clock.return_value += 1
            return result

        built = time.gmtime(self.now - 72 * 3600 + 1)
        database = self.policy["engine"] + "/12345/" + time.strftime(
            "%a %b %d %H:%M:%S %Y", built
        )
        old = {k: self.change(k, database=database) for k in ("av", "reports")}
        with patch.object(decision, "evaluate", side_effect=tick):
            with patch.dict(self.args, old), self.assertRaises(ValueError):
                gate.record(self.key, self.proof, self.confirm)
            self.clock.return_value = self.now + correlation.MAX_AGE - 1
            with self.assertRaises(ValueError):
                gate.record(self.key, self.proof, self.confirm)
        self.assertEqual(self.recorded(gate), [])

    def test_publisher_rejects_clock_rollback_before_last_report(self):
        gate = self.publisher()
        evaluate = decision.evaluate

        def evidence(key):
            self.clock.return_value = self.now + 2
            with patch.dict(self.args, reports=self.change("reports", at=self.now + 2)):
                return self.proof(key)

        def rollback(*args, **kwargs):
            result = evaluate(*args, **kwargs)
            self.assertEqual(result["disposition"], "candidate")
            self.clock.return_value -= 1
            return result

        with (
            patch.object(decision, "evaluate", side_effect=rollback),
            self.assertRaises(ValueError),
        ):
            gate.record(self.key, evidence, self.confirm)
        self.assertEqual(self.recorded(gate), [])

    def test_nested_publisher_cannot_drop_sqlite_exclusion(self):
        import subprocess
        from dataclasses import replace

        gate = self.publisher()
        reader = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], uri=True, timeout=0)
try:
    db.execute("SELECT * FROM simulated").fetchall()
except sqlite3.OperationalError as exc:
    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
        raise
    print("busy")
else:
    print("open")
"""

        def external_read():
            return subprocess.check_output(
                [sys.executable, "-IBc", reader, gate.path.as_uri() + "?mode=ro"],
                timeout=10,
                text=True,
            ).strip()

        def observe(key):
            with self.assertRaises(BlockingIOError):
                gate.reconcile(self.exchange)
            self.assertEqual(external_read(), "busy")
            return gate.snapshot(key)

        replace(gate, snapshot=observe).reconcile(self.exchange)
        self.assertEqual(external_read(), "open")

    def test_publisher_refuses_busy_locks_before_read_and_commit(self):
        from dataclasses import replace
        from unittest.mock import Mock

        gate = self.publisher()
        snapshot = Mock(wraps=gate.snapshot)
        reader = sqlite3.connect(gate.path.as_uri() + "?mode=ro", uri=True)

        def audit():
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM simulated").fetchall()

        def observe(key):
            # A new reader arriving during the sweep cannot prevent its commit.
            with self.assertRaises(sqlite3.OperationalError):
                audit()
            reader.rollback()
            return gate.snapshot(key)

        try:
            reader.execute("PRAGMA busy_timeout=0")
            audit()
            with self.assertRaises(sqlite3.OperationalError):
                replace(gate, snapshot=snapshot).reconcile(self.exchange)
            snapshot.assert_not_called()
            reader.rollback()

            # Acquire a reader only after both source sweeps finish.
            def busy_digest():
                digest = gate.installed()
                if snapshot.call_count == 4:
                    audit()
                return digest

            with self.assertRaises(sqlite3.OperationalError):
                replace(gate, snapshot=snapshot, installed=busy_digest).record(
                    self.key, self.proof, self.confirm
                )
            self.assertEqual(snapshot.call_count, 4)
            reader.rollback()
            (self.root / f"{1:032x}" / "first.mp4").unlink()
            updated = replace(gate, snapshot=observe).reconcile(self.exchange)
            self.assertEqual(list(correlation.correlate(updated)), [self.key])
        finally:
            reader.close()
        self.assertEqual(self.recorded(gate), [])

    def test_publisher_source_changed_during_confirmation(self):
        gate = self.publisher()

        def change(key, nonce):
            (self.root / f"{2:032x}" / "second.mp4").unlink()
            return nonce, self.pin

        with self.assertRaises(ValueError):
            gate.record(self.key, self.proof, change)
        raw = gate.reconcile(self.exchange)
        self.assertEqual(list(correlation.correlate(raw)), [self.other])
        self.assertEqual(self.recorded(gate), [])

    def test_publisher_rejects_missing_state_and_bad_evidence(self):
        gate = self.publisher()
        for change in (
            {"quarantined": None},
            {"quarantined": True},
            {"reports": self.args["reports"][:1]},
            {"av": self.change("av", av="detected")},
        ):
            with patch.dict(self.args, change), self.assertRaises(ValueError):
                gate.record(self.key, self.proof, self.confirm)
        self.assertEqual(self.recorded(gate), [])
        gate.path.unlink()
        with self.assertRaises(FileNotFoundError):
            gate.record(self.key, self.proof, self.confirm)
        self.assertFalse(gate.path.exists())

    def test_monitor_selectively_retires_identical_sibling_on_final_read(self):
        args = self.watch_inputs()
        self.assertEqual(revalidate.watch(**args), args["feed"])
        with patch("time.sleep") as wait:
            wait.side_effect = lambda _: (
                self.root / f"{1:032x}" / "first.mp4"
            ).write_bytes(b"x" + VIDEO[1:])
            args["finished"] = lambda: wait.called
            result = json.loads(revalidate.watch(**args))
        self.assertEqual(result["at"], self.now)
        for group in ("requests", "grabs", "completions"):
            self.assertEqual(result[group], self.feed[group][1:])
        self.assertEqual(shadow.snapshot()["reasons"], {"unverified-request": 1})
        self.publish()
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)

    def test_monitor_withdraws_deleted_added_and_unreadable_sources(self):
        args = self.watch_inputs()
        (self.root / f"{1:032x}" / "first.mp4").unlink()
        (self.root / f"{2:032x}" / "new.mp4").write_bytes(VIDEO)
        result = revalidate.watch(**args)
        self.assertEqual(correlation.correlate(result), {})
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 2)
        self.publish()
        bad, good = args["headers"]
        original = args["snapshot"]

        def timeout(key):
            if key == bad:
                raise TimeoutError
            return original(key)

        (self.root / f"{2:032x}" / "new.mp4").unlink()
        args["snapshot"] = timeout
        self.assertEqual(list(correlation.correlate(revalidate.watch(**args))), [good])

    def test_monitor_stops_on_ambiguous_or_expired_authority(self):
        args = self.watch_inputs()
        for updates in (
            {"headers": {}},
            {"headers": dict(zip(args["headers"], reversed(args["headers"].values())))},
            {"feed": encode(self.feed | {"requests": []})},
            {"exchange": lambda old, new: False},
        ):
            with self.assertRaises(ValueError):
                revalidate.watch(**(args | updates))
        self.assertEqual(self.channel.read_bytes(), args["feed"])

        def expire(key):
            self.clock.return_value = self.now + correlation.MAX_AGE
            return []

        with patch.object(self, "exchange") as exchange, self.assertRaises(ValueError):
            revalidate.watch(**(args | {"snapshot": expire, "exchange": exchange}))
        exchange.assert_not_called()

    def test_monitor_withdraws_successor_during_scan_without_reviving_parent(self):
        args = self.reinspection()
        feed = reinspect.reserve(self.db, **args)
        self.channel.write_bytes(feed)
        control = args["control"].attempt
        (successor,) = set(correlation.correlate(feed)) - {control}
        whole.commit(self.root / "q" / successor, args["envelope"])
        intake.process(self.db, "q", successor, 8)
        shadow.snapshot()
        headers = {control: self.header.encode()}
        self.collect(successor)
        headers[successor] = self.header.encode()
        calls = []

        def observe(key):
            calls.append(key)
            if key == successor:
                return whole.snapshot(self.root, [args["generation"]])[0]
            return whole.snapshot(
                self.root, ["NZB", "Complete", "sonarr", f"{2:032x}"]
            )[0]

        (self.root / args["generation"] / "second.mp4").unlink()
        with patch("time.sleep") as wait:
            result = revalidate.watch(
                feed,
                headers,
                snapshot=observe,
                exchange=self.exchange,
                finished=lambda: wait.called,
            )
        self.assertEqual(calls.count(successor), 1)
        self.assertEqual(calls.count(control), 2)
        self.assertEqual(list(correlation.correlate(result)), [control])
        self.assertEqual(shadow.snapshot()["reasons"], {"unverified-request": 2})
        self.channel.write_bytes(feed)
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        self.assertTrue((args["journal"] / args["held"].attempt).exists())

    def test_untrusted_or_ambiguous_feed_never_qualifies(self):
        self.observer()
        self.run_job()
        original = self.channel.read_bytes()
        self.channel.unlink()
        self.assertEqual(shadow.snapshot()["reasons"], {"unverified-request": 1})

        def check():
            # Each input gets a fresh store so a prior rejection cannot mask a regression.
            self.history.unlink()
            correlation.initialize(self.history)
            self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)

        for group in ("grabs", "requests", "completions"):
            self.feed = json.loads(original)
            self.feed[group] *= 2
            self.publish()
            check()
            self.feed[group] = []
            self.publish()
            check()
        for group, fields in [
            ("requests", "request manager target operation status grab client"),
            (
                "grabs",
                "request category source generation transport revision deletion operation",
            ),
            ("completions", "identity generation client category manifest"),
        ]:
            for field in fields.split():
                self.feed = json.loads(original)
                self.feed[group][0][field] = "0" * 64
                self.publish()
                check()
        for raw in (
            original + b" ",
            b"0",
            b"x" * 65537,
            encode(json.loads(original) | {"at": self.now - 180}),
        ):
            self.channel.write_bytes(raw)
            check()
        self.channel.write_bytes(original)
        with patch.dict(shadow.OWNERS, feed=os.getuid() + 1):
            check()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)

    def test_revocation_and_new_deletion_generation_are_sticky(self):
        self.observer()
        for route in ROUTES:
            self.run_job(route)
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 4)
        old = self.channel.read_bytes()
        for r, change in zip(
            self.feed["requests"],
            [
                {"status": "revoked"},
                {"deletion": "1"},
                {"revision": "2"},
                {"operation": "restore"},
            ],
        ):
            r.update(change)
        # Even a coherent fresh revision cannot rebind a frozen attempt.
        self.feed["grabs"][2]["revision"] = "2"
        self.publish()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 4)
        self.channel.write_bytes(old)
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 4)

    def test_retry_cannot_extend_release_deadline(self):
        key = self.submit(members={"clip.mp4": VIDEO})
        intake.process(self.db, "q", key, 8)
        job, = (self.root / "inbox").iterdir()
        with patch.object(inspect_job, "antivirus", side_effect=ConnectionResetError):
            inspect_job.process(job, "av")
            self.clock.return_value += 45
            inspect_job.process(job, "av")
        self.clock.return_value += 90
        self.collect(key)
        deadline = self.now + inspect_job.TTL
        self.assertEqual(self.check("candidate")["expires"], deadline)
        name, raw = self.args["av"][0]
        receipt = json.loads(raw)
        report = json.loads(self.args["reports"][0][1])
        self.assertEqual(receipt["at"], self.now)
        self.assertEqual(report["at"], self.now + 135)
        self.assertEqual(report["expires"], deadline)
        report["pack"] = assets.PACK
        request = dict(job=name, route="q", policy=authority.POLICY,
                       action="release", until=deadline)
        self.clock.return_value = deadline - 1
        authority.validate(name, VIDEO, request, receipt, report)
        self.clock.return_value = deadline
        self.check("hold")
        with self.assertRaises(ValueError):
            authority.validate(name, VIDEO, request | {"until": deadline + 1}, receipt, report)

    def test_retry_exhaustion_holds_entire_job_across_replay(self):
        self.observer()
        key = self.submit()
        intake.process(self.db, "q", key, 8)
        (self.header,) = self.db.execute(
            "SELECT manifest FROM batches WHERE attempt=?", (key,)
        ).fetchone()
        self.link(ROUTES[0])
        sibling, job = sorted((self.root / "inbox").iterdir())
        inspect_job.process(sibling, "av")
        inspect_job.process(sibling, "combine")
        with patch.object(inspect_job, "antivirus", side_effect=ConnectionResetError):
            for elapsed in (0, 45):
                self.clock.return_value = self.now + elapsed
                inspect_job.process(job, "av")
                self.assertNotIn("retry-exhausted", shadow.snapshot()["reasons"])
            self.clock.return_value = self.now + 135
            inspect_job.process(job, "av")
        self.assertIn("retry-exhausted", shadow.snapshot()["reasons"])
        with patch.object(inspect_job, "antivirus") as healthy:
            self.collect(key)
            self.clock.return_value += 30
            self.collect(key)
            healthy.assert_not_called()
        result = self.check()
        self.assertEqual(result["reasons"], ["retry-exhausted"])
        self.assertEqual((result["receipts"], result["reports"]), (2, 2))
        summary = shadow.snapshot()
        self.assertEqual(summary["counts"], {"hold": 1, "candidate": 0, "quarantine": 0})
        self.assertEqual(summary["reasons"], {"retry-exhausted": 1})
        self.check("quarantine", reason="retry-exhausted", quarantined=True)

    def reinspection(self, route=ROUTES[0], delay=1):
        self.observer()
        self.repeat = "same-transport"
        key = self.submit(route)
        intake.process(self.db, route[0], key, 8)
        job, _ = sorted((self.root / "inbox").iterdir())
        with patch.object(inspect_job, "antivirus", side_effect=TimeoutError):
            for elapsed in (0, 45, 135):
                self.clock.return_value = self.now + elapsed
                inspect_job.process(job, "av")
        self.collect(key)
        self.link(route)
        records = dict(self.args)
        del self.repeat
        self.clock.return_value += delay
        control = ROUTES[1] if route[0] == "q" else ROUTES[0]
        self.run_job(control, {"health.mp4": VIDEO + b"test"})
        self.feed["at"] = int(time.time())
        self.publish()
        self.assertEqual(shadow.snapshot()["reasons"], {"retry-exhausted": 1})

        def evidence(attempt, records):
            with sqlite3.connect(self.history) as history:
                (pin,) = history.execute(
                    "SELECT intent FROM pins WHERE attempt=? AND revoked=0", (attempt,)
                ).fetchone()
            history.close()
            return reinspect.Evidence(
                attempt, pin, False, records["av"], records["reports"]
            )

        held = evidence(key, records)
        healthy = evidence(json.loads(self.header)["attempt"], self.args)
        self.repeat = "same-transport"
        successor = self.submit(route)
        staged = self.root / route[0] / successor
        envelope = staged.read_bytes()
        staged.unlink()
        journal = self.root / "private"
        journal.mkdir(mode=0o700)
        return {
            "held": held,
            "control": healthy,
            "feed": encode(self.feed),
            "engine": self.policy["engine"],
            "pack": self.policy["pack"],
            "batch_inputs": {held.attempt: 2, healthy.attempt: 1},
            "approved_pin": held.pinned,
            "generation": f"{self.seq:032x}",
            "envelope": envelope,
            "journal": journal,
        }

    def test_rescan_torrent_tv(self):
        self.verify_rescan(ROUTES[0])

    def test_rescan_nzb_tv(self):
        self.verify_rescan(ROUTES[1])

    def test_rescan_torrent_movie(self):
        self.verify_rescan(ROUTES[2])

    def test_rescan_nzb_movie(self):
        self.verify_rescan(ROUTES[3])

    def verify_rescan(self, route):
        args = self.reinspection(route)
        old = args["held"].attempt
        originals = {
            p: (whole.fingerprint(p.stat()), p.read_bytes())
            for name in ("av", "reports", "inbox")
            for p in (self.root / name).rglob("*")
            if p.is_file()
        }
        updated = reinspect.reserve(self.db, **args)
        audit = json.loads((args["journal"] / old).read_bytes())
        key = audit["attempt"]
        self.assertNotEqual(key, old)
        self.assertEqual(audit["envelope"], whole.sha(args["envelope"]))
        self.assertEqual(audit["parent"], old)
        with self.assertRaises(FileExistsError):
            reinspect.reserve(self.db, **args)
        self.channel.write_bytes(updated)
        whole.commit(self.root / route[0] / key, args["envelope"])
        self.assertEqual(intake.process(self.db, route[0], key, 8), 2)
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        with patch.object(inspect_job, "antivirus", wraps=inspect_job.antivirus) as av:
            self.collect(key)
            self.assertEqual(av.call_count, 2)
            self.collect(old)
            self.assertEqual(av.call_count, 2)
        self.assertEqual(self.check()["reasons"], ["retry-exhausted"])
        result = shadow.snapshot()
        self.assertEqual(result["counts"], {"hold": 1, "candidate": 2, "quarantine": 0})
        self.assertEqual(result["reasons"], {"unverified-request": 1})
        for p, expected in originals.items():
            self.assertEqual((whole.fingerprint(p.stat()), p.read_bytes()), expected)
        self.publish()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 2)

    def test_rescan_rejects_stale_withdrawn_or_different_evidence(self):
        from dataclasses import replace

        args = self.reinspection()
        held, control = args["held"], args["control"]

        def deny(**changes):
            with self.assertRaises(ValueError):
                reinspect.reserve(self.db, **(args | changes))
            self.assertEqual(list(args["journal"].iterdir()), [])

        deny(approved_pin="0" * 64)
        deny(generation=self.feed["grabs"][0]["generation"])
        deny(held=replace(held, quarantined=True))
        deny(held=replace(held, quarantined=None))
        deny(held=replace(held, reports=held.reports[:1]))
        deny(control=replace(control, reports=[]))
        deny(control=replace(control, quarantined=True))
        deny(control=held)
        veto = [
            (
                name,
                raw
                if inspect_job.is_retry_hold(json.loads(raw))
                else encode(json.loads(raw) | {"media": "invalid", "result": "hold"}),
            )
            for name, raw in held.reports
        ]
        deny(held=replace(held, reports=veto))
        for changes in ({"media": "invalid"}, {"av": "detected"}):
            deny(control=replace(control, reports=self.change(**changes)))
        magic, header, body = args["envelope"].split(b"\n", 2)
        head = json.loads(header)
        for replacements in ({"at": self.now}, {"members": head["members"][::-1]}):
            deny(envelope=b"\n".join([magic, encode(head | replacements), body]))
        deny(pack="0" * 64)
        deny(envelope=args["envelope"][:-1] + b"X")
        for k, v in (("target", "other"), ("revision", "2"), ("deletion", "1")):
            changed = json.loads(args["feed"])
            for table in ("requests", "grabs"):
                changed[table][0][k] = v
            deny(feed=encode(changed))
        self.feed["requests"][0]["status"] = "revoked"
        deny(feed=encode(self.feed))
        self.clock.return_value += correlation.MAX_AGE
        deny()

    def test_rescan_checks_whole_batch_capacity_before_spending(self):
        args = self.reinspection()
        batch = args["batch_inputs"]
        others = {f"{n:032x}": 0 for n in range(10, 24)}
        a, b = list(others)[:2]
        for invalid in (
            batch | others,  # Sixteen retained parents already.
            batch | {a: 8, b: 4},  # Fifteen inputs plus two new ones.
            batch | {a: -1},
            batch | {a: True},
            batch | {args["held"].attempt: 1},
            {args["held"].attempt: 2},
        ):
            with self.assertRaises(ValueError):
                reinspect.reserve(self.db, **(args | {"batch_inputs": invalid}))
            self.assertFalse(list(args["journal"].iterdir()))
        others.popitem()
        args["batch_inputs"] = batch | others | {a: 8, b: 3}
        self.assertTrue(reinspect.reserve(self.db, **args))  # Exactly 16 of each.

    def test_rescan_concurrent_reservations_have_one_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import closing
        from threading import Barrier

        args = self.reinspection()
        path = (self.root / "state/intake.db").as_uri() + "?mode=ro"
        gate = Barrier(2, timeout=10)

        def reserve_once():
            with closing(sqlite3.connect(path, uri=True)) as db:
                gate.wait()
                try:
                    return bool(reinspect.reserve(db, **args))
                except FileExistsError:
                    return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(reserve_once) for _ in range(2)]
            self.assertEqual(sum(task.result() for task in attempts), 1)
        self.assertEqual(len(list(args["journal"].iterdir())), 1)

    def test_rescan_expiry_during_preparation_leaves_approval_unused(self):
        args = self.reinspection()
        decode = whole.decode

        def advance_during_decode(*values):
            result = decode(*values)
            self.clock.return_value += 0.02
            return result

        for deadline in (
            self.feed["at"] + correlation.MAX_AGE,
            self.now + inspect_job.TTL,
        ):
            if deadline == self.now + inspect_job.TTL:
                args["feed"] = encode(self.feed | {"at": deadline - 1})
            self.clock.return_value = deadline - 0.01
            with (
                patch.object(whole, "decode", side_effect=advance_during_decode) as decoding,
                self.assertRaises(ValueError),
            ):
                reinspect.reserve(self.db, **args)
            decoding.assert_called_once()
            self.assertFalse(list(args["journal"].iterdir()))

    def test_rescan_uses_earliest_database_expiry_across_both_jobs(self):
        from dataclasses import replace

        args = self.reinspection()
        deadline = int(time.time()) + 1
        stamp = time.gmtime(deadline - 72 * 3600)
        database = self.policy["engine"] + "/12344/" + time.strftime(
            "%a %b %d %H:%M:%S %Y", stamp
        )

        def age_records(records):
            result = []
            for name, raw in records:
                row = json.loads(raw)
                if "database" in row:
                    raw = encode(row | {"database": database})
                result.append((name, raw))
            return result

        decode = whole.decode

        def finish_at_expiry(*values):
            result = decode(*values)
            self.clock.return_value = deadline
            return result

        for role in ("control", "held"):
            item = args[role]
            older = replace(
                item, av=age_records(item.av), reports=age_records(item.reports)
            )
            self.clock.return_value = deadline - 0.01
            with (
                patch.object(whole, "decode", side_effect=finish_at_expiry) as decoding,
                self.assertRaises(ValueError),
            ):
                reinspect.reserve(self.db, **(args | {role: older}))
            decoding.assert_called_once()
            self.assertFalse(list(args["journal"].iterdir()))

    def test_rescan_requires_recovery_after_the_hold(self):
        args = self.reinspection(delay=0)
        with self.assertRaises(ValueError):
            reinspect.reserve(self.db, **args)
        self.assertFalse(list(args["journal"].iterdir()))

    def test_rescan_rejects_preexisting_successor(self):
        args = self.reinspection()
        head = json.loads(args["envelope"].split(b"\n", 2)[1])
        key = head["attempt"]
        whole.commit(self.root / "q" / key, args["envelope"])
        self.assertEqual(intake.process(self.db, "q", key, 8), 2)
        with self.assertRaises(ValueError):
            reinspect.reserve(self.db, **args)
        self.assertFalse(list(args["journal"].iterdir()))

    def test_rescan_ambiguous_journal_write_spends_approval(self):
        args = self.reinspection()
        with patch("os.fsync", side_effect=OSError), self.assertRaises(OSError):
            reinspect.reserve(self.db, **args)
        with self.assertRaises(FileExistsError):
            reinspect.reserve(self.db, **args)

    def test_exhausted_hold_is_strict_and_never_overrides_positive_evidence(self):
        self.run_job()
        name, raw = self.args["av"][0]
        hold = {
            "job": name, "at": self.now, "bytes": len(VIDEO),
            "result": "hold", "reason": "retry-exhausted",
        }
        av = [(name, encode(hold)), *self.args["av"][1:]]
        reports = [(name, encode(hold)), *self.args["reports"][1:]]
        self.check(reason="conflicting-evidence", av=av)
        self.check(reason="conflicting-evidence", reports=reports)
        self.check(reason="missing-evidence", av=av, reports=[])
        self.check(reason="conflicting-evidence", av=av + [(name, raw)], reports=reports)
        self.check("quarantine", av=av, reports=self.change(result="quarantine"))
        self.check("quarantine", av=self.change("av", av="detected"), reports=reports)
        for stamp in (self.now - 1, self.now + 1):
            bad = [(name, encode(hold | {"at": stamp})), *av[1:]]
            result = self.check(reason="invalid-time", av=bad, reports=reports)
            self.assertNotIn("retry-exhausted", result["reasons"])
        legacy = [(name, encode({k: v for k, v in hold.items() if k != "reason"})), *av[1:]]
        self.assertNotIn("retry-exhausted", self.check(av=legacy, reports=reports)["reasons"])
        for change in (
            {"job": "other"}, {"at": True}, {"bytes": 1}, {"reason": "other"},
            {"result": "candidate"}, {"av": "ok"},
        ):
            with self.subTest(change=change):
                bad = [(name, encode(hold | change)), *av[1:]]
                result = self.check(reason="invalid-evidence", av=bad, reports=reports)
                self.assertNotIn("retry-exhausted", result["reasons"])

    def test_delayed_av_retry_respects_binding_and_positive_history(self):
        self.observer()
        self.run_job()
        # Recreate an interrupted scanner with no published result for one member.
        name = self.args["av"][0][0]
        path = self.root / "inbox" / name
        for folder in ("av", "reports"):
            (self.root / folder / name).unlink()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)
        self.feed["requests"][0]["status"] = "revoked"
        self.publish()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)
        self.clock.return_value += 50
        with patch.object(inspect_job, "antivirus", return_value={
            "av": "detected", "database": self.database, "freshness": "verified"
        }):
            inspect_job.process(path, "av")
        self.assertEqual(shadow.snapshot()["counts"]["quarantine"], 1)
        (self.root / "av" / name).unlink()
        self.assertEqual(shadow.snapshot()["counts"]["quarantine"], 1)

    def test_scan_markers_do_not_reduce_receipt_capacity(self):
        self.observer()
        self.run_job()
        av = self.root / "av"
        for n in range(inspect_job.LIMIT - 2):
            (av / str(n)).touch()
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        (av / "extra").touch()
        with self.assertRaises(ValueError):
            shadow.snapshot()

    def test_withdrawal_and_late_detection_across_attempts(self):
        self.observer()
        self.repeat = "same-id"
        self.run_job(members={"good.mp4": VIDEO, "bad.mp4": VIDEO + b"bad"})
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        name, raw = self.args["av"][0]
        old = next((self.root / "q").iterdir())
        old.unlink()
        self.channel.unlink()
        # A late positive after the original request and drop disappear.
        (self.root / "av" / name).write_bytes(
            encode(json.loads(raw) | {"av": "detected"})
        )
        self.assertEqual(shadow.snapshot()["jobs"], 0)
        (self.root / "av" / name).unlink()
        for group in ("requests", "grabs", "completions"):
            self.feed[group].clear()
        self.run_job(members={"renamed.mp4": VIDEO + b"bad"})
        self.assertEqual(shadow.snapshot()["counts"]["quarantine"], 1)
        del self.repeat
        self.run_job(members={"replacement.mp4": VIDEO})
        for group in ("grabs", "requests"):
            self.feed[group][-1]["target"] = "t1"
        self.publish()
        self.run_job(ROUTES[3])
        self.assertEqual(
            shadow.snapshot()["counts"], {"candidate": 1, "hold": 1, "quarantine": 1}
        )
        self.channel.unlink()
        self.assertEqual(shadow.snapshot()["counts"]["quarantine"], 1)
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 0)

    def test_replacement_of_target_quarantined_by_content(self):
        self.observer()
        self.run_job(members={"original.mp4": VIDEO + b"flagged"})
        name, raw = self.args["av"][0]
        (self.root / "av" / name).write_bytes(
            encode(json.loads(raw) | {"av": "detected"})
        )
        self.assertEqual(shadow.snapshot()["counts"]["quarantine"], 1)
        self.run_job(ROUTES[3], {"renamed.mp4": VIDEO + b"flagged"})
        self.assertEqual(shadow.snapshot()["counts"]["quarantine"], 2)
        next((self.root / "sab").iterdir()).unlink()
        for group in ("requests", "grabs", "completions"):
            self.feed[group].pop()
        self.run_job(ROUTES[2], {"replacement.mp4": VIDEO})
        for group in ("grabs", "requests"):
            self.feed[group][-1]["target"] = "t2"
        self.publish()
        self.assertEqual(
            shadow.snapshot()["counts"], {"candidate": 0, "hold": 1, "quarantine": 1}
        )

    def test_history_loss_never_bootstraps_or_replaces(self):
        self.observer()
        self.run_job()
        with self.assertRaises(FileExistsError):
            correlation.initialize(self.history)
        self.history.unlink()
        with self.assertRaises(sqlite3.Error):
            shadow.snapshot()
        self.assertFalse(self.history.exists())
        self.history.write_bytes(b"corrupt")
        with self.assertRaises(sqlite3.Error):
            shadow.snapshot()

    def test_existing_pin_survives_outage_but_cannot_qualify_until_reverified(self):
        self.observer()
        self.run_job()
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        self.clock.return_value += correlation.MAX_AGE
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)
        self.feed["at"] = self.clock.return_value
        self.publish()
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        self.channel.unlink()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)
        self.publish()
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)

    def test_withdrawal_survives_failure_of_final_drop_scan(self):
        self.observer()
        self.run_job()
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        with (
            patch.object(shadow, "links", side_effect=[shadow.links(), {}]),
            patch.object(shadow, "active", side_effect=[shadow.active(), OSError()]),
            self.assertRaises(OSError),
        ):
            shadow.snapshot()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)

    def test_wrong_source_cannot_preserve_an_attempt_during_outage(self):
        self.observer()
        self.run_job()
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        path = next((self.root / "q").iterdir())
        self.channel.unlink()
        wrong = path.rename(self.root / "sab" / path.name)
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)
        wrong.rename(path)
        self.publish()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)

    def test_changed_feed_mid_read_invalidates_snapshot(self):
        self.observer()
        self.run_job()
        with (
            patch.object(shadow, "links", side_effect=[shadow.links(), {}]),
            self.assertRaises(ValueError),
        ):
            shadow.snapshot()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)

    def test_grab_cannot_authorize_another_attempt(self):
        self.observer()
        self.run_job()
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        next((self.root / "q").iterdir()).unlink()
        for group in ("grabs", "requests", "completions"):
            self.feed[group].clear()
        self.run_job()
        for group in ("requests", "grabs"):
            self.feed[group][0]["grab"] = "g1"
        self.publish()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)

    def test_observer_snapshot_and_expiry(self):
        self.observer()
        self.run_job()
        self.run_job(ROUTES[2], {"clip.mp4": VIDEO, "clip.srt": b"caption"})
        ledger = self.root / "state/intake.db"
        before = ledger.read_bytes()
        view = shadow.snapshot()
        self.assertEqual(view["counts"], {"candidate": 1, "hold": 1, "quarantine": 0})
        self.assertEqual(view["jobs"], 2)
        self.assertEqual(set(view), {"mode", "jobs", "counts", "reasons"})
        self.assertNotIn(self.args["av"][0][0], json.dumps(view))
        self.assertEqual(view, shadow.snapshot())
        self.clock.return_value += inspect_job.TTL
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 2)
        for folder in ("q", "sab"):
            for f in (self.root / folder).iterdir():
                f.unlink()
        self.assertEqual(shadow.snapshot()["jobs"], 0)
        self.assertEqual(before, ledger.read_bytes())

    def test_observer_late_detection_survives_missing_inputs(self):
        self.observer()
        self.run_job()
        name, raw = self.args["av"][0]
        av = self.root / "av" / name
        (self.root / "reports" / name).unlink()
        av.unlink()
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)
        (self.root / "inbox" / name).unlink()
        av.write_bytes(encode(json.loads(raw) | {"av": "detected"}))
        self.assertEqual(shadow.snapshot()["counts"]["quarantine"], 1)

    def test_observer_rechecks_bytes_ownership_and_record_bounds(self):
        self.observer()
        self.run_job()
        name, raw = self.args["reports"][0]
        report = self.root / "reports" / name
        for p in (self.root / "inbox" / name, next((self.root / "q").iterdir())):
            data = p.read_bytes()
            p.write_bytes(data[:-1] + b"!")
            self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)
            p.write_bytes(data)
        with patch.dict(shadow.OWNERS, reports=os.getuid() + 1):
            self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)
        self.assertEqual(shadow.snapshot()["counts"]["candidate"], 1)
        report.write_bytes(raw + bytes(2049))
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)
        report.unlink()
        report.symlink_to(self.root / "av" / name)
        self.assertEqual(shadow.snapshot()["counts"]["hold"], 1)

    def test_observer_limits_and_no_ledger_creation(self):
        self.observer()
        empty = self.root / "missing"
        for folder in ("q", "sab", "state"):
            (empty / folder).mkdir(parents=True)
        with (
            patch.object(shadow, "ROOT", empty),
            self.assertRaises(sqlite3.OperationalError),
        ):
            shadow.snapshot()
        self.assertFalse((empty / "state/intake.db").exists())
        for i in range(17):
            (self.root / "q" / f"{i:032x}").touch()
        with self.assertRaises(ValueError):
            shadow.snapshot()

    def test_shadow_disagreement_never_drops_subtitle(self):
        for route in ROUTES:
            self.run_job(route, {"clip.mp4": VIDEO, "clip.srt": b"caption"})
            result = self.check(reason="unsupported-member")
            self.assertEqual((result["receipts"], result["reports"]), (2, 2))
            self.check(reason="missing-evidence", reports=self.args["reports"][:1])

    def test_unsupported_and_failed_media(self):
        self.run_job(members={"game.bin": b"inert"})
        self.check(reason="unsupported-member")
        self.run_job(members={"broken.mp4": b"invalid"})
        self.check(reason="inspection-hold")

    def test_oversize_metadata_only(self):
        with patch.object(whole, "MAX", 8), patch.object(decision, "MAX", 8):
            self.run_job()
            self.check(reason="over-budget")
            self.assertEqual(list((self.root / "inbox").iterdir()), [])

    def test_interrupted_intake_and_lost_ack(self):
        key = self.submit()
        with (
            patch.object(intake, "commit", side_effect=[None, OSError]),
            self.assertRaises(OSError),
        ):
            intake.process(self.db, "q", key, 8)
        self.collect(key)
        self.check(reason="incomplete-intake")
        self.run_job()
        self.db.execute("DELETE FROM intake WHERE job=?", (self.args["av"][0][0],))
        self.check(reason="incomplete-intake")

    def test_unavailable_ledger(self):
        self.run_job()
        self.db.close()
        self.check(reason="incomplete-intake")

    def test_generation_and_policy_drift(self):
        self.run_job()
        earlier = self.args
        self.run_job()
        self.check(reason="invalid-evidence", reports=earlier["reports"])
        for current in (
            None,
            earlier["current"],
            decision.bind(
                self.header, **(self.policy | {"intent": whole.sha(b"changed target")})
            ),
        ):
            self.check(reason="binding-changed", current=current)
        self.check(reason="unknown-quarantine", quarantined=None)
        self.check(reason="wrong-rules", reports=self.change(pack="f" * 64))

    def test_duplicate_id_and_unknown_schema(self):
        self.run_job()
        plan = json.loads(self.args["frozen"])
        members = plan["manifest"]["members"]
        for altered in (
            plan | {"schema": "unknown"},
            plan
            | {"manifest": plan["manifest"] | {"members": [members[0], members[0]]}},
        ):
            raw = encode(altered)
            self.check(reason="invalid-binding", frozen=raw, current=raw)

    def test_incomplete_or_conflicting_scans(self):
        self.run_job()
        self.check(reason="missing-evidence", av=[])
        self.check(reason="missing-evidence", reports=[])
        self.check(
            reason="rule-review", reports=self.change(yara="review", result="hold")
        )
        self.check(reason="av-incomplete", av=self.change("av", av="incomplete"))
        self.check(
            reason="conflicting-evidence",
            reports=self.args["reports"] + self.change(media="invalid"),
        )
        self.check(reason="invalid-database", av=self.change("av", database="unknown"))
        for field in (
            {"freshness": "incomplete"},
            {"yara": "unknown"},
            {"media": "skipped"},
            {"result": "approved"},
            {"expires": self.now + 9999},
            {"at": True},
            {"bytes": True},
        ):
            self.check(reports=self.change(**field))

    def test_future_receipt_wrong_engine_and_stale_signatures(self):
        self.run_job()
        self.check(reason="invalid-time", av=self.change("av", at=self.now + 1))
        stale = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime(self.now - 72 * 3600))
        for bad in (
            "ClamAV 0.0.0/" + self.database.split("/", 1)[1],
            self.policy["engine"] + "/12345/" + stale,
        ):
            self.check(
                reason="invalid-database",
                av=self.change("av", database=bad),
                reports=self.change(database=bad),
            )

    def test_source_drift_and_subset_resubmission(self):
        self.run_job()
        head = json.loads(self.header)
        for changed in (
            head | {"category": "radarr"},
            head | {"members": head["members"][:1]},
        ):
            current = decision.bind(encode(changed).decode(), **self.policy)
            self.check(reason="binding-changed", current=current)
            self.check(reason="incomplete-intake", current=current, frozen=current)

    def test_scan_predating_intake_and_inconsistent_child(self):
        self.run_job()
        self.clock.return_value += 2
        self.db.execute("UPDATE intake SET submitted = submitted + 1")
        self.check(reason="invalid-time")
        self.db.execute("UPDATE intake SET submitted = submitted + 1 WHERE job IS NULL")
        self.check(reason="incomplete-intake")

    def test_duplicate_order_and_missing_snapshot(self):
        self.run_job()
        records = self.args["av"] + self.change("av", av="detected")
        left = self.check("quarantine", av=records)
        right = self.check("quarantine", av=records[::-1])
        self.assertEqual(left, right)
        self.check(reason="invalid-batch", reports=self.args["reports"] * 33)
        self.db = None
        self.check(reason="incomplete-intake")
        self.check("quarantine", av=records, current=None)

    def test_malformed_evidence(self):
        self.run_job()
        name, raw = self.args["av"][0]
        for bad in (b"", b"[]" * 2048, b'{"av":"ok",' + raw[1:], b"[" * 1500, b"null"):
            self.check(reason="invalid-evidence", av=self.args["av"] + [(name, bad)])

    def test_late_detection_overrides_other_faults(self):
        self.run_job()
        self.check("candidate")
        self.clock.return_value += inspect_job.TTL
        self.check(reason="expired")
        late = self.change("av", av="detected", freshness="incomplete")
        self.check(
            "quarantine",
            "detection",
            av=self.args["av"] + late,
            reports=[],
            current=None,
        )
        self.check(
            "quarantine", "detection", av=[], reports=self.change(result="quarantine")
        )
        self.clock.return_value = self.now
        self.check("quarantine", "detection", quarantined=True)

    def test_worker_quarantine_even_if_secondary_fails(self):
        with (
            patch.object(
                inspect_job,
                "antivirus",
                return_value={
                    "av": "detected",
                    "database": self.database,
                    "freshness": "incomplete",
                },
            ),
            patch.object(inspect_job, "yara", side_effect=TimeoutError),
        ):
            self.run_job()
        self.check("quarantine", "detection", av=[])


if __name__ == "__main__":
    unittest.main()
