"""SEC-07 advisory whole-job contract. No queue, release or filesystem writes."""

import json
import re
import sqlite3
import time

import inspect_job as scanner
import whole
from sources import CATEGORIES, ID, MAX, STATES, require, sha

SCHEMA = "whole-job-v1"
# Metadata-only. These limits never change what the intake worker accepts.
EXPANDED_HEADER = 32 * 1024
AV_LAB_LIMIT = 2000 * 1024**2
OBSERVATION = {"binding", "job", "bytes"}
AV = {"job", "bytes", "at", "av", "database", "freshness"}
REPORT = AV | {"result", "pack", "media", "yara", "expires"}
INVALID = (KeyError, ValueError, TypeError, RecursionError, OverflowError)


def _encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False).encode()


def _decode(raw, limit):
    require(type(raw) is bytes and 0 < len(raw) <= limit)
    value = json.loads(raw)
    # The deployed writers use this canonical form. Reject duplicate keys too.
    require(type(value) is dict and _encode(value) == raw)
    return value


def bind(header, *, intent, engine, pack):
    """Freeze a JOB2 or observational inventory, acquisition revision and policy."""
    head = _decode(header.encode(), EXPANDED_HEADER)
    expanded = head.get("profile") == "expanded"
    fields = {"attempt", "source", "category", "state", "at", "members"}
    require(set(head) == (fields | {"profile"} if expanded else fields))
    require(expanded or len(header) <= whole.HEADER)
    source = head["source"]
    require(ID.fullmatch(head["attempt"]) and head["category"] in CATEGORIES[source])
    require(head["state"] == STATES[source] and type(head["at"]) is int)
    items = head["members"]
    require(
        type(items) is list and 1 <= len(items) <= (scanner.LIMIT if expanded else 8)
    )
    fields = {"key", "digest", "size", "kind"}
    if expanded:
        fields.add("parent")
    for item in items:
        require(type(item) is dict and set(item) == fields)
        require(
            whole.HEX.fullmatch(item["key"]) and whole.HEX.fullmatch(item["digest"])
        )
        require(type(item["size"]) is int and 0 < item["size"] <= 2**63 - 1)
        if expanded:
            require(item["kind"] in ("leaf", "container", "volume"))
            require(item["parent"] is None or whole.HEX.fullmatch(item["parent"]))
        else:
            require(item["kind"] in ("mp4", "bin"))
    require(len({item["key"] for item in items}) == len(items))
    require(expanded or sum(item["size"] for item in items) <= whole.STREAM)
    require(whole.HEX.fullmatch(intent) and whole.HEX.fullmatch(pack))
    require(
        len(engine) <= 64 and re.fullmatch(r"ClamAV [0-9]+\.[0-9]+\.[0-9]+", engine)
    )
    return _encode(
        {
            "schema": SCHEMA,
            "manifest": head,
            "intent": intent,
            "engine": engine,
            "pack": pack,
        }
    )


def _submitted(db, head, jobs):
    """Read a consistent intake snapshot supplied by the caller. Never repair it."""
    require(isinstance(db, sqlite3.Connection))
    parent = head["attempt"]
    row = db.execute(
        "SELECT manifest FROM batches WHERE attempt=?", (parent,)
    ).fetchone()
    require(row and row[0] == _encode(head).decode())
    expected = {parent: None, **{job[:32]: job for job in jobs}}
    require(len(expected) == len(jobs) + 1)
    stamps = set()
    for key, name in expected.items():
        row = db.execute(
            "SELECT source, outcome, job, submitted FROM intake WHERE attempt=?", (key,)
        ).fetchone()
        require(row and row[:3] == (head["source"], "submitted", name))
        require(type(row[3]) is int and row[3] >= head["at"])
        stamps.add(row[3])
    require(len(stamps) == 1)
    return stamps.pop()


def _collect(records, jobs, fields, reasons, binding=None):
    """One final record per worker and member. Preserve positives across conflicts."""
    found = {}
    conflicts = set()
    if type(records) not in (list, tuple) or len(records) > scanner.LIMIT:
        reasons.add("invalid-batch")
        return found
    for pair in records:
        try:
            name, raw = pair
            require(name in jobs)
            row = _decode(raw, 2048)
            require(row["job"] == name)
            if binding is not None:
                require(row["binding"] == binding)
            if row.get("av") == "detected" or row.get("result") == "quarantine":
                reasons.add("detection")
            if row.get("yara") == "review":
                reasons.add("rule-review")
            require(type(row["bytes"]) is int and row["bytes"] == jobs[name]["size"])
            require(set(row) == fields or (binding is None and scanner.is_retry_hold(row)))
            require(binding is not None or type(row["at"]) is int)
            # A conflict invalidates the receipt count but cannot erase a
            # coverage gap observed for this exact attempt and member.
            if binding is not None and row.get("av") in ("limit", "uncovered"):
                reasons.add("av-" + row["av"])
            if name in found:
                if _encode(found[name]) != raw:
                    conflicts.add(name)
                continue
            found[name] = row
        except INVALID:
            reasons.add("invalid-evidence")
    if conflicts:
        reasons.add("conflicting-evidence")
        for name in conflicts:
            del found[name]
    return found


def _check_scans(plan, submitted, receipts, combined, reasons):
    head = plan["manifest"]
    now = time.time()
    deadline = head["at"] + scanner.TTL
    for name, receipt in receipts.items():
        report = combined.get(name)
        if scanner.is_retry_hold(receipt):
            if not submitted <= receipt["at"] <= now:
                reasons.add("invalid-time")
            else:
                reasons.add(scanner.RETRY_EXHAUSTED)
            if report is not None:
                if not scanner.is_retry_hold(report):
                    reasons.add("conflicting-evidence")
                elif not receipt["at"] <= report["at"] <= now:
                    reasons.add("invalid-time")
            continue
        if report is not None and scanner.is_retry_hold(report):
            reasons.add("conflicting-evidence")
            continue
        if (
            receipt["av"] not in ("ok", "detected")
            or receipt["freshness"] != "verified"
        ):
            reasons.add("av-incomplete")
        try:
            database = receipt["database"]
            require(
                type(database) is str
                and scanner.fresh(database).split("/")[0] == plan["engine"]
            )
        except (ValueError, OverflowError, OSError):
            reasons.add("invalid-database")
        if report is None:
            continue
        if any(receipt[k] != report[k] for k in ("av", "database", "freshness")):
            reasons.add("conflicting-evidence")
        if report["pack"] != plan["pack"]:
            reasons.add("wrong-rules")
        if (
            type(report["expires"]) is not int
            or report["expires"] != receipt["at"] + scanner.TTL
            or not submitted <= receipt["at"] <= report["at"] <= now
        ):
            reasons.add("invalid-time")
        deadline = min(deadline, receipt["at"] + scanner.TTL)
    if not head["at"] <= now < deadline:
        reasons.add("expired")
    return deadline


def _expanded(jobs, receipts, reports, reasons):
    """Audit a parent-first inventory, including outer volumes and nested objects."""
    reasons.add("observation-only")
    containers = {}
    children = set()
    count = total = 0
    for name, item in jobs.items():
        parent = item["parent"]
        depth = 0
        if parent is not None:
            if parent not in containers:
                reasons.add("invalid-tree")
            depth = containers.get(parent, 0) + 1
            children.add(parent)
            count += 1
            total += item["size"]
        if item["kind"] == "container":
            containers[item["key"]] = depth
        if depth > 5 or count > 32 or total > 3 * 1024**3:
            reasons.add("expansion-limit")

        av = receipts.get(name, {}).get("av")
        if av not in ("ok", "limit", "uncovered", "detected"):
            reasons.add("av-incomplete")
        if item["size"] > AV_LAB_LIMIT:
            reasons.add("av-uncovered")
        if reports.get(name, {}).get("yara") not in ("no-hit", "review"):
            reasons.add("yara-incomplete")
    if containers.keys() != children:
        reasons.add("incomplete-tree")


def evaluate(db, *, frozen, current, av, reports, quarantined):
    """Evaluate a single attempt from trusted snapshots. A candidate grants nothing."""
    reasons = set()
    if quarantined is True:
        reasons.add("detection")
    elif quarantined is not False:
        reasons.add("unknown-quarantine")
    result = {
        "schema": SCHEMA,
        "binding": None,
        "members": 0,
        "receipts": 0,
        "reports": 0,
        "expires": None,
    }
    try:
        plan = _decode(frozen, EXPANDED_HEADER + 512)
        head = plan["manifest"]
        require(
            bind(
                _encode(head).decode(),
                intent=plan["intent"],
                engine=plan["engine"],
                pack=plan["pack"],
            )
            == frozen
        )
        items = head["members"]
        jobs = {whole.member_name(head["attempt"], item): item for item in items}
        require(len(jobs) == len(items))
    except INVALID:
        reasons.add("invalid-binding")
    else:
        if type(current) is not bytes or current != frozen:
            reasons.add("binding-changed")
        deadline = None
        if head.get("profile") == "expanded":
            binding = sha(frozen)
            receipts = _collect(av, jobs, OBSERVATION | {"av"}, reasons, binding)
            combined = _collect(reports, jobs, OBSERVATION | {"yara"}, reasons, binding)
            _expanded(jobs, receipts, combined, reasons)
        else:
            if any(item["kind"] != "mp4" for item in items):
                reasons.add("unsupported-member")
            if (
                any(item["size"] > MAX for item in items)
                or sum(i["size"] for i in items) > whole.BATCH
            ):
                reasons.add("over-budget")
            try:
                submitted = _submitted(db, head, jobs)
            except (ValueError, sqlite3.Error):
                reasons.add("incomplete-intake")
                submitted = head["at"]  # Continue checking for positive evidence.

            receipts = _collect(av, jobs, AV, reasons)
            combined = _collect(reports, jobs, REPORT, reasons)
            deadline = _check_scans(plan, submitted, receipts, combined, reasons)
        result.update(
            binding=sha(frozen),
            members=len(items),
            receipts=len(receipts),
            reports=len(combined),
        )
        if receipts.keys() != jobs.keys() or combined.keys() != jobs.keys():
            reasons.add("missing-evidence")
        # Keep the pilot's file-level gate as a final veto. Never call deliver().
        if not reasons and deadline is not None:
            if whole.eligible(
                head, json.loads(current)["manifest"], combined, plan["pack"]
            ):
                result["expires"] = deadline
            else:
                reasons.add("inspection-hold")

    disposition = "hold"
    if "detection" in reasons:
        disposition = "quarantine"
    elif not reasons and result["expires"] is not None:
        disposition = "candidate"
    return dict(result, disposition=disposition, reasons=sorted(reasons))
