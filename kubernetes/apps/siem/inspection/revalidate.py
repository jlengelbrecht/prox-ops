"""Automatic source withdrawal for a single serialized synthetic controller."""

import json
import time

import correlation
import whole
from sources import require, sha


def check_sources(raw, headers, snapshot, *, first_failure=False):
    """Return a subset of the existing authorities, never extend their lifetime."""
    require(type(raw) is bytes and len(raw) <= 65536)
    links = correlation.correlate(raw)
    doc = json.loads(raw)
    # The controller owns complete triples. Do not guess how to prune a partial
    # or ambiguous feed, even if some of the rows would correlate in isolation.
    for group in ("requests", "grabs", "completions"):
        require(len(doc[group]) == len(links))
    require(headers.keys() == links.keys() and all(links.values()))

    failed = set()
    for key in headers:
        link = links[key]
        completion = link[3]
        header = headers[key]
        require(type(header) is bytes and sha(header) == completion["manifest"])
        head = json.loads(header)
        require(len(header) <= whole.HEADER and correlation.encode(head) == header)
        require(type(head["members"]) is list and 1 <= len(head["members"]) <= 8)
        require(head["attempt"] == key and head["source"] == completion["source"])
        require(head["category"] == completion["category"])
        try:
            # The adapter reads the original, independently mapped directory.
            # Compare canonical bytes so bools/floats cannot stand in for sizes.
            current = correlation.encode(snapshot(key))
        except (
            OSError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
            RecursionError,
        ):
            failed.add(key)
        else:
            if current != correlation.encode(head["members"]):
                failed.add(key)
        if first_failure and failed:
            # Let the durable controller journal this before any more remote reads.
            break

    # Preserve order, timestamp and every unrelated row, including jobs on
    # the same client with identical content. Never match by category or hash alone.
    identities = {links[key][3]["identity"] for key in failed}
    transports = {sha(identity.encode()) for identity in identities}
    removed = {g["grab"] for g in doc["grabs"] if g["transport"] in transports}
    doc["requests"] = [r for r in doc["requests"] if r["grab"] not in removed]
    doc["grabs"] = [g for g in doc["grabs"] if g["grab"] not in removed]
    doc["completions"] = [
        c for c in doc["completions"] if c["identity"] not in identities
    ]
    updated = correlation.encode(doc)
    remaining = {k: v for k, v in links.items() if k not in failed}
    require(correlation.correlate(updated) == remaining)
    return updated, remaining


def watch(feed, headers, *, snapshot, exchange, finished):
    """Recheck while inspection runs and once after its final acknowledgement.

    Supply canonical JOB2 headers from verified staging, keyed by attempt.
    snapshot(key) returns whole.snapshot(...)[0] or raises OSError/ValueError.
    exchange(old, new) must check the installed bytes even on a no-op, atomically
    replace only on a match and return True on verified success. Serialize all
    writers. Never retry an ambiguous write. finished() checks scanner progress.

    Return the last checked feed for shadow accounting only. A changed feed,
    timeout, or any exception stops the caller. Never restore an older feed.
    """
    active = dict(headers)
    while True:
        done = finished()
        require(type(done) is bool)
        updated, remaining = check_sources(feed, active, snapshot)
        require(exchange(feed, updated) is True)
        # Include publication time in the freshness check.
        require(correlation.correlate(updated) == remaining)
        if done or not remaining:
            return updated
        feed = updated
        active = {key: active[key] for key in remaining}
        time.sleep(1)
