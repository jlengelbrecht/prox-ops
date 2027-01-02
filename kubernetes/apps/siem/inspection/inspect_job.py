"""Offline SEC-07 inspection workers. Verdicts are advisory, never publish authority."""
import datetime as dt
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time

INBOX = Path("/inbox")
AV = Path("/av")
REPORT = Path("/reports")
HEARTBEAT = Path("/tmp/inspection-alive")
JOB = re.compile(r"([0-9a-f]{32})-([0-9a-f]{64})\.(mp4|bin)")
MAX_SIZE = 32 * 1024**2
TTL = 900
LIMIT = 64
ATTEMPTS = ".attempts"
# One initial scan and two retries. The first delay exceeds normal pod termination.
RETRY_DELAYS = (45, 90)
RETRY_EXHAUSTED = "retry-exhausted"


def require(condition):
    if not condition:
        raise ValueError("incomplete")


def read(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1)
        require(0 < before.st_size <= limit)
        data = stream.read(before.st_size + 1)
        after = path.lstat()
        require(os.path.samestat(before, after) and before.st_mtime_ns == after.st_mtime_ns)
        require(before.st_size == len(data) == after.st_size and after.st_nlink == 1)
        return data


def send(command, data=b""):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        end = time.monotonic() + 135
        def remaining():
            seconds = end - time.monotonic()
            if seconds <= 0:
                raise TimeoutError("clamd deadline exceeded")
            return seconds

        sock.settimeout(10)
        sock.connect("/run/clamav/clamd.sock")
        sock.sendall(command)
        if data:
            for start in range(0, len(data), 1024**2):
                chunk = data[start:start + 1024**2]
                sock.settimeout(remaining())
                sock.sendall(struct.pack(">I", len(chunk)) + chunk)
            sock.settimeout(remaining())
            sock.sendall(bytes(4))
        reply = bytearray()
        while not reply.endswith(b"\0"):
            sock.settimeout(remaining())
            part = sock.recv(1024)
            if not part:
                raise ConnectionError("clamd closed the stream")
            require(len(reply) + len(part) <= 1024)
            reply.extend(part)
        return reply[:-1].decode("ascii")


def fresh(value):
    engine, daily, stamp = value.split("/")
    require(engine.startswith("ClamAV ") and daily.isdecimal())
    built = dt.datetime.strptime(stamp, "%a %b %d %H:%M:%S %Y").replace(tzinfo=dt.UTC)
    require(-300 <= time.time() - built.timestamp() < 72 * 3600)
    return value


def antivirus(data):
    before = fresh(send(b"zVERSION\0"))
    answer = send(b"zINSTREAM\0", data)
    if answer == "stream: OK":
        result = "ok"
    elif answer.startswith("stream: ") and answer.endswith(" FOUND"):
        result = "incomplete" if "Limits.Exceeded" in answer or "Encrypted" in answer else "detected"
    else:
        raise ValueError("incomplete")
    try:
        require(fresh(send(b"zVERSION\0")) == before)
    except (OSError, ValueError, OverflowError):
        if result == "ok":
            raise
        return {"av": result, "database": before, "freshness": "incomplete"}
    return {"av": result, "database": before, "freshness": "verified"}


def yara(data, digest):
    proc = subprocess.run(
        [sys.executable, "-IB", "/config/scan.py", digest],
        input=data, capture_output=True, timeout=195,
    )
    result = json.loads(proc.stdout)
    require(not proc.stderr)
    if proc.returncode == 0 and result == {"result": "no-hit", "rules": []}:
        return "no-hit"
    require(proc.returncode == 1 and result["result"] == "review" and result["rules"])
    return "review"


def mp4_brand(data):
    # Narrow pilot allowlist. The MOV demuxer also reports "mp4" for QuickTime.
    size = int.from_bytes(data[:4], "big")
    return (16 <= size <= min(4096, len(data)) and size % 4 == 0
            and data[4:8] == b"ftyp"
            and data[8:12] in {b"isom", b"iso2", b"mp41", b"mp42", b"avc1"}
            and all(data[i:i+4] != b"qt  " for i in range(16, size, 4)))


def video(data):
    if not mp4_brand(data):
        return False
    # A private, seekable descriptor also covers MP4s with a trailing moov box.
    with tempfile.TemporaryFile(dir="/tmp") as stream:
        stream.write(data)
        stream.seek(0)
        proc = subprocess.run(
            ["/tools/ffprobe", "-v", "error", "-protocol_whitelist", "fd",
             "-f", "mov", "-enable_drefs", "0", "-count_packets", "-show_entries",
             "format=duration:stream=codec_type,codec_name,nb_read_packets:stream_disposition=attached_pic",
             "-of", "json", "fd:"],
            stdin=stream, capture_output=True, timeout=60,
        )
    if proc.returncode or proc.stderr:
        return False
    info = json.loads(proc.stdout)
    tracks = info["streams"]
    seconds = float(info["format"]["duration"])
    kinds = {s["codec_type"] for s in tracks}
    return (0 < len(tracks) <= 16
            and math.isfinite(seconds) and seconds > 0 and "video" in kinds
            and kinds <= {"video", "audio", "subtitle"}
            and all(s.get("codec_name") and int(s["nb_read_packets"]) > 0
                    and not s["disposition"]["attached_pic"] for s in tracks))


def is_retry_hold(row):
    """A terminal transport failure has no scanner verdict or database claim."""
    return (set(row) == {"job", "at", "bytes", "result", "reason"}
            and row["result"] == "hold" and row["reason"] == RETRY_EXHAUSTED
            and type(row["at"]) is int and type(row["bytes"]) is int)


def assess(job, data, receipt):
    now = int(time.time())
    require(receipt["job"] == job.name and receipt["bytes"] == len(data))
    require(type(receipt["at"]) is int and 0 <= receipt["at"] <= now)
    if is_retry_hold(receipt):
        return {"result": "hold", "reason": RETRY_EXHAUSTED}
    require(now - receipt["at"] < TTL)
    fresh(receipt["database"])
    require(receipt["av"] in ("ok", "detected", "incomplete"))
    require(receipt["freshness"] == "verified"
            or (receipt["av"] == "detected" and receipt["freshness"] == "incomplete"))
    digest = hashlib.sha256(data).hexdigest()
    require(digest == JOB.fullmatch(job.name)[2])
    pack = hashlib.sha256(read(Path("/engine/pilot.yar"), 4 * 1024**2)).hexdigest()
    result = yara(data, digest)
    media = "skipped"
    outcome = "hold"
    if receipt["av"] == "detected":
        outcome = "quarantine"
    elif receipt["av"] == "ok" and result == "no-hit" and job.suffix == ".mp4":
        media = "valid" if video(data) else "invalid"
        if media == "valid":
            outcome = "candidate"
    expires = receipt["at"] + TTL
    fresh(receipt["database"])
    require(receipt["at"] <= time.time() < expires)
    return dict(av=receipt["av"], freshness=receipt["freshness"], database=receipt["database"], yara=result,
                pack=pack, media=media, result=outcome, expires=expires)


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def pending(target):
    return target.with_name("." + target.name + ".pending")


def reserve_scan(job, report):
    """Charge a distinct AV invocation before streaming. Missing final != free retry."""
    root = AV / ATTEMPTS
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        info = root.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid())
    else:
        sync_directory(AV)

    now = time.time()
    previous = 0.0
    oldest = now
    for number, delay in enumerate((0, *RETRY_DELAYS), start=1):
        marker = root / f"{job.name}.{number}"
        try:
            info = marker.lstat()
        except FileNotFoundError:
            # Expiry forbids a new upload, but cannot erase a spent budget.
            require(now - oldest < TTL)
            if number > 1 and now < previous + delay:
                return None
            # One writer per volume. Exclusive names survive restarts and
            # prevent overlapping workers from claiming the same scan ID.
            with marker.open("xb") as stream:
                # Persist the worker clock used for the receipt, including
                # across a restart on a different node or filesystem clock.
                os.utime(stream.fileno(), (now, now))
                os.fsync(stream.fileno())
            sync_directory(root)
            if number == 1:
                report["at"] = int(now)
            return number
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid())
        require(info.st_nlink == 1 and info.st_size == 0)
        previous = info.st_mtime
        require(0 <= previous <= now + 5)
        oldest = min(oldest, previous)
        if number == 1:
            report["at"] = int(previous)
    # A previous writer spent the final slot but died before publication.
    # Recheck the member bytes in process() before recording exhaustion.
    return RETRY_EXHAUSTED


def scan_av(data, number):
    if number != RETRY_EXHAUSTED:
        try:
            return antivirus(data)
        except (ConnectionError, FileNotFoundError, TimeoutError):
            # Only transport loss is retryable. Keep the slot charged.
            if number <= len(RETRY_DELAYS):
                print(json.dumps({"event": "inspection_retry", "role": "av",
                                  "attempt": number}), flush=True)
                return None
    return {"result": "hold", "reason": RETRY_EXHAUSTED}


def recover(target):
    # Each role has a single Recreate writer and its own output claim.
    # Only that writer removes its private pending name. Never modify a final name.
    path = pending(target)
    try:
        tmp = path.lstat()
    except FileNotFoundError:
        return
    require(stat.S_ISREG(tmp.st_mode) and tmp.st_uid == os.getuid())
    try:
        published = target.lstat()
    except FileNotFoundError:
        require(tmp.st_nlink == 1)
        # A crash between fsync and publication must not turn a positive
        # into a fresh clean scan. Only salvage a complete positive, never a pass.
        if 0 < tmp.st_size <= 2048:
            try:
                row = json.loads(read(path, 2048))
            except (ValueError, RecursionError):
                row = None
            if isinstance(row, dict) and row.get("job") == target.name and (
                row.get("av") == "detected" or row.get("result") == "quarantine"
            ):
                # The previous writer may have stopped after flush but before
                # chmod/fsync. Publish only the same durable, readable inode.
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    current = os.fstat(fd)
                    require(os.path.samestat(tmp, current) and tmp.st_ctime_ns == current.st_ctime_ns)
                    os.fchmod(fd, 0o644)
                    os.fsync(fd)
                    require(os.path.samestat(current, path.lstat()))
                    os.link(path, target)
                    sync_directory(target.parent)
                finally:
                    os.close(fd)
    else:
        require(tmp.st_nlink == 2 and os.path.samestat(tmp, published))
    path.unlink()
    sync_directory(target.parent)


def commit(target, report):
    path = pending(target)
    with path.open("xb") as tmp:
        tmp.write(json.dumps(report, sort_keys=True).encode())
        tmp.flush()
        os.fchmod(tmp.fileno(), 0o644)
        os.fsync(tmp.fileno())
    try:
        os.link(path, target)
    except FileExistsError:
        path.unlink()
        raise
    sync_directory(target.parent)
    path.unlink()
    sync_directory(target.parent)


def process(job, role):
    target = (AV if role == "av" else REPORT) / job.name
    recover(target)
    if target.exists():
        return
    try:
        if job.lstat().st_nlink != 1:
            return  # Input hard link exists but the producer still owns its temporary name.
    except FileNotFoundError:
        return
    if role == "combine":
        try:
            if (AV / job.name).lstat().st_nlink != 1:
                return  # Writer is still unlinking the temporary name.
        except FileNotFoundError:
            return
    report = {"job": job.name, "at": int(time.time())}
    try:
        if role == "av":
            number = reserve_scan(job, report)
            if number is None:
                return
        data = read(job, MAX_SIZE)
        require(hashlib.sha256(data).hexdigest() == JOB.fullmatch(job.name)[2])
        report["bytes"] = len(data)
        if role == "av":
            outcome = scan_av(data, number)
            if outcome is None:
                return
            report.update(outcome)
        else:
            receipt = json.loads(read(AV / job.name, 2048))
            if receipt.get("av") == "detected":
                # Even a failing secondary engine must not downgrade an AV detection.
                report.update(result="quarantine", av="detected", freshness="incomplete")
            report.update(assess(job, data, receipt))
    except Exception:
        # Final records are immutable, including exhausted and non-retryable holds.
        report.setdefault("result", "hold")
    commit(target, report)
    event = {"event": "inspection", "role": role,
             "result": report.get("result", report.get("av"))}
    if is_retry_hold(report):
        event["reason"] = RETRY_EXHAUSTED
    print(json.dumps(event), flush=True)


def cycle(role):
    # Producers own cleanup. Refuse overload rather than silently skipping entries.
    with os.scandir(INBOX) as entries:
        jobs = list(itertools.islice(entries, LIMIT + 1))
    require(len(jobs) <= LIMIT)
    require((AV if role == "av" else REPORT).is_dir())
    for entry in jobs:
        if JOB.fullmatch(entry.name):
            process(INBOX / entry.name, role)
        HEARTBEAT.touch()
    HEARTBEAT.touch()


def wait_for_clamd():
    # clamd and its client start concurrently. Leave durable work untouched
    # until the daemon can report a fresh database. No heartbeat while waiting.
    while True:
        try:
            fresh(send(b"zVERSION\0"))
            return
        except (OSError, ValueError, OverflowError):
            print(json.dumps({"event": "waiting_for_clamd", "role": "av"}), flush=True)
            time.sleep(10)


if __name__ == "__main__":
    role, = sys.argv[1:]
    if role == "health":
        sys.exit(0 if HEARTBEAT.exists() and 0 <= time.time() - HEARTBEAT.stat().st_mtime < 300 else 1)
    require(role in ("av", "combine"))
    HEARTBEAT.unlink(missing_ok=True)
    if role == "av":
        wait_for_clamd()
    while True:
        try:
            cycle(role)
        except Exception:
            print(json.dumps({"event": "queue_unavailable", "role": role}), flush=True)
            time.sleep(15)
        time.sleep(3)
