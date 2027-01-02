"""Trusted synthetic controller only. Spend one rescan approval, never a release."""

import datetime as dt
import json
import os
import time
from dataclasses import dataclass

import correlation
import decision
import inspect_job
import whole
from sources import ID, require, sha


@dataclass(frozen=True)
class Evidence:
    attempt: str
    pinned: str  # Current, unrevoked history commitment from the independent observer.
    quarantined: bool | None
    av: list
    reports: list


def _verify(db, item, links, engine, pack, expected):
    link = links.get(item.attempt)
    require(link and correlation.commitment(link, engine, pack) == item.pinned)
    (header,) = db.execute(
        "SELECT manifest FROM batches WHERE attempt=?", (item.attempt,)
    ).fetchone()
    head = json.loads(header)
    completion = link[3]
    require(sha(header.encode()) == completion["manifest"])
    require(head["attempt"] == item.attempt and head["source"] == completion["source"])
    require(head["category"] == completion["category"])
    binding = decision.bind(header, intent=item.pinned, engine=engine, pack=pack)
    result = decision.evaluate(
        db,
        frozen=binding,
        current=binding,
        av=item.av,
        reports=item.reports,
        quarantined=item.quarantined,
    )
    require(result["disposition"] == expected)
    if expected == "hold":
        require(result["reasons"] == [inspect_job.RETRY_EXHAUSTED])
        # The exhausted reason can mask a separate file-level veto in a sibling.
        for _, raw in item.reports:
            row = json.loads(raw)
            require(
                inspect_job.is_retry_hold(row)
                or (
                    row["result"] == "candidate"
                    and row["media"] == "valid"
                    and row["yara"] == "no-hit"
                )
            )
    return head


def _window(feed_at, old, healthy, held, control):
    """Intersect the verified JOB2, feed and ClamAV windows for one final check."""
    # The feed is at least as recent as the successor and both sets of
    # reports. Each AV start is at or after its parent capture.
    start = feed_at
    end = min(
        feed_at + correlation.MAX_AGE,
        old["at"] + inspect_job.TTL,
        healthy["at"] + inspect_job.TTL,
    )
    return intersect_databases(start, end, held, control)


def intersect_databases(start, end, *items):
    """Limit an operation to the shared validity window of verified receipts."""
    for item in items:
        for _, raw in item.av:
            row = json.loads(raw)
            if inspect_job.is_retry_hold(row):
                continue
            # Mirror inspect_job.fresh for the final instant after preparation.
            stamp = row["database"].split("/")[2]
            built = dt.datetime.strptime(stamp, "%a %b %d %H:%M:%S %Y").replace(
                tzinfo=dt.UTC
            )
            start = max(start, built.timestamp() - 300)
            end = min(end, built.timestamp() + 72 * 3600)
    return start, end


def reserve(
    db,
    *,
    held,
    control,
    feed,
    engine,
    pack,
    batch_inputs,
    approved_pin,
    generation,
    envelope,
    journal,
):
    """Return the next controller feed only after recording the spent parent.

    Caller supplies verified, complete snapshots and a private, persistent journal.
    A failure (including an ambiguous write) never permits publication.
    """
    require(held.pinned == approved_pin and ID.fullmatch(generation))
    require(type(feed) is bytes and len(feed) <= 65536)
    require(type(envelope) is bytes and len(envelope) <= whole.BATCH + whole.HEADER + 6)
    links = correlation.correlate(feed)
    old = _verify(db, held, links, engine, pack, "hold")
    healthy = _verify(db, control, links, engine, pack, "candidate")
    require(healthy["at"] > max(json.loads(raw)["at"] for _, raw in held.reports))
    # The old drop and its inputs stay charged even after its feed link retires.
    # Include the entire batch, including unrelated jobs and unlinked drops.
    require(type(batch_inputs) is dict and len(batch_inputs) + 1 <= 16)
    require(links.keys() <= batch_inputs.keys())
    for attempt, count in batch_inputs.items():
        require(ID.fullmatch(attempt) and type(count) is int and 0 <= count <= 8)
    for head in (old, healthy):
        require(batch_inputs[head["attempt"]] == len(head["members"]))
    require(sum(batch_inputs.values()) + len(old["members"]) <= 16)

    doc = json.loads(feed)
    previous = links[held.attempt][3]
    require(generation != previous["generation"])
    identity = correlation.encode([old["source"], generation, previous["identity"]])
    key = sha(identity)[:32]
    require(key not in batch_inputs)
    header, jobs = whole.decode(envelope, old["source"], key)
    new = json.loads(header)
    require(new == dict(old, attempt=key, at=new["at"]) and jobs)
    require(
        max(json.loads(raw)["at"] for _, raw in control.reports)
        <= new["at"]
        <= doc["at"]
    )
    for attempt in [key, *(n[:32] for n in jobs)]:
        require(
            not db.execute(
                "SELECT 1 FROM intake WHERE attempt=?", (attempt,)
            ).fetchone()
        )

    # Replace just the matched link. Preserve the original authority, target,
    # revision, deletion generation, transport identity and all unrelated links.
    (completion,) = [c for c in doc["completions"] if c == previous]
    (grab,) = [
        g for g in doc["grabs"] if g["transport"] == sha(previous["identity"].encode())
    ]
    (request,) = [r for r in doc["requests"] if r["grab"] == grab["grab"]]
    fresh = "rescan-" + key
    require(fresh != grab["grab"])
    request["grab"] = fresh
    grab.update(grab=fresh, generation=generation)
    completion.update(generation=generation, manifest=sha(header.encode()))
    updated = correlation.encode(doc)
    require(len(updated) <= 65536)
    next_links = correlation.correlate(updated)
    require(next_links[key] and held.attempt not in next_links)

    receipt = {
        "schema": "shadow-rescan-v1",
        "parent": held.attempt,
        "pin": held.pinned,
        "control": control.attempt,
        "attempt": key,
        "successor": correlation.commitment(next_links[key], engine, pack),
        "envelope": sha(envelope),
        "reason": inspect_job.RETRY_EXHAUSTED,
    }
    # Exclusive creation also blocks replay after a crash or partial write.
    require(
        journal.is_dir()
        and not journal.is_symlink()
        and not journal.stat().st_mode & 0o077
    )
    # Sample once after hashing. Sequential checks can cross an earlier deadline.
    start, end = _window(doc["at"], old, healthy, held, control)
    now = time.time()
    require(start <= now < end)
    receipt["at"] = int(now)
    with (journal / held.attempt).open("xb") as out:
        out.write(correlation.encode(receipt))
        out.flush()
        os.fsync(out.fileno())
    fd = os.open(journal, whole.DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return updated
