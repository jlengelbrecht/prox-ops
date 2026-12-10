"""Stage subscription logins and report redacted health from the auth volume."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ROOT = Path("/var/lib/litellm/chatgpt")
MODELS = {"codex": "chatgpt-gpt-6-luna", "grok": "project-grok-native"}
TOKEN_DIRECTORIES = {
    "codex": ROOT / "chatgpt-gen-20261110-01",
    "grok": ROOT / "xai",
}
PROXY_UID = 65532
PROXY_GID = 65532
MAX_RECORD = 65536
MAX_PENDING_AGE = 3600
ACTIVATION = "_subscription_renewal"


def read_record(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RECORD:
            raise ValueError("invalid_record")
        record = json.loads(stream.read(MAX_RECORD + 1))
    if not isinstance(record, dict):
        raise ValueError("invalid_record")
    return record


def valid_token(value):
    return isinstance(value, str) and bool(value) and all(33 <= ord(c) <= 126 for c in value)


def expiry(record):
    value = record.get("expires_at")
    if type(value) in (float, int) and math.isfinite(value) and value > 0:
        return value
    return None


def fresh_record(provider, record):
    fields = ["access_token", "refresh_token"]
    fields += ["account_id"] if provider == "codex" else ["token_type", "token_endpoint"]
    if not all(valid_token(record.get(field)) for field in fields):
        raise ValueError("invalid_record")
    if provider == "grok" and record["token_endpoint"] != "https://auth.x.ai/oauth2/token":
        raise ValueError("invalid_token_endpoint")
    expires = expiry(record)
    if expires is None or expires <= time.time() + 120:
        raise ValueError("access_token_expiring")
    clean = {field: record[field] for field in fields}
    if valid_token(record.get("id_token")):
        clean["id_token"] = record["id_token"]
    return {**clean, "expires_at": expires}


def directory(provider):
    path = TOKEN_DIRECTORIES[provider]
    if path.is_symlink():
        raise ValueError("invalid_token_directory")
    return path


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare_token_directory(target):
    # The stock proxy needs to traverse the mount and rotate its own credential.
    root_fd = os.open(target.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        root = os.fstat(root_fd)
        mode = stat.S_IMODE(root.st_mode)
        if not (mode & 0o001 or (root.st_gid == PROXY_GID and mode & 0o010)
                or (root.st_uid == PROXY_UID and mode & 0o100)):
            os.fchown(root_fd, -1, PROXY_GID)
            os.fchmod(root_fd, mode | 0o010)
    finally:
        os.close(root_fd)
    fd = os.open(target, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchown(fd, PROXY_UID, PROXY_GID)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def stage(provider, source, operation):
    if not re.fullmatch(r"[a-f0-9]{32}", operation):
        raise ValueError("invalid_operation")
    record = fresh_record(provider, read_record(source))
    target = directory(provider)
    target.mkdir(mode=0o700, exist_ok=True)
    prepare_token_directory(target)
    pending = target / ".subscription-pending.json"
    # The workstation Job serializes renewal. Supersede an abandoned staged file.
    fd, temporary = tempfile.mkstemp(prefix=".subscription-", dir=target)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump({**record, ACTIVATION: operation}, stream)
            stream.flush()
            os.fchown(stream.fileno(), PROXY_UID, PROXY_GID)
            os.fsync(stream.fileno())
        os.replace(temporary, pending)
        sync_dir(target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    print("staged", flush=True)


def activate():
    requested = os.environ.get("SUBSCRIPTION_ACTIVATION", "")
    if not requested:
        return
    for provider in MODELS:
        target = directory(provider)
        pending = target / ".subscription-pending.json"
        try:
            record = read_record(pending)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            print(f"{provider} staged login unreadable", flush=True)
            continue
        if record.get(ACTIVATION) != requested:
            continue
        try:
            operation = record[ACTIVATION]
            if not re.fullmatch(r"[a-f0-9]{32}", operation):
                raise ValueError("invalid_operation")
            if pending.stat().st_mtime < time.time() - MAX_PENDING_AGE:
                raise ValueError("staging_expired")
            fresh_record(provider, record)
        except (KeyError, TypeError, ValueError):
            pending.unlink()
            sync_dir(target)
            print(f"{provider} discarded invalid or stale staged login", flush=True)
            continue
        # Recreate stops the serving pod before this init container starts.
        os.replace(pending, target / "auth.json")
        sync_dir(target)
        print(f"{provider} activated {operation}", flush=True)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def probe(provider, gateway, key):
    if not valid_token(key):
        return "probe_credentials_missing"
    headers = {"Content-Type": "application/json", "Cache-Control": "no-cache, no-store"}
    if provider == "codex":
        headers["Authorization"] = "Bearer " + key
    else:
        headers["x-litellm-api-key"] = key
    body = {
        "model": MODELS[provider],
        "messages": [{"role": "user", "content": f"Health check {uuid.uuid4().hex}. Reply with OK."}],
        "cache": {"no-cache": True, "no-store": True},
    }
    request = Request(gateway + "/v1/chat/completions", json.dumps(body).encode(), headers)
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=45) as response:
            payload = json.loads(response.read(MAX_RECORD))
            if isinstance(payload, dict) and payload.get("choices"):
                return "connected"
            return "unexpected_response"
    except HTTPError as error:
        with error:
            detail = error.read(MAX_RECORD)
        if provider == "codex" and b"ChatGPT device-code login needs a human" in detail:
            return "refresh_failed"
        return f"route_http_{error.code}"
    except (OSError, URLError, ValueError):
        return "route_unavailable"


def token_state(provider):
    try:
        record = read_record(directory(provider) / "auth.json")
    except FileNotFoundError:
        return "missing", None
    except (OSError, ValueError):
        return "unreadable", None
    expires = expiry(record)
    if not valid_token(record.get("refresh_token")) and (expires is None or expires <= time.time()):
        return "missing", expires
    return "present", expires


def check(provider):
    _, before = token_state(provider)
    state = probe(
        provider, "http://litellm.ai.svc.cluster.local:4000",
        os.environ.get("SUBSCRIPTION_PROBE_KEY", "").strip(),
    )
    # Inspect the PVC after the request, which may have refreshed the token.
    stored, expires = token_state(provider)
    if state != "connected":
        if stored == "missing":
            state = "sign_in_required"
        elif stored == "unreadable":
            state = "credential_unreadable"
    print(json.dumps({"provider": provider, "status": state, "access_expires_at": expires,
                      "expiry_advanced": bool(before and expires and expires > before),
                      "checked_at": int(time.time())}), flush=True)
    return 0 if state == "connected" else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("activate", "stage", "check"))
    parser.add_argument("provider", nargs="?", choices=MODELS)
    parser.add_argument("operation", nargs="?")
    args = parser.parse_args()
    try:
        if args.action == "activate":
            activate()
        elif args.action == "stage":
            stage(args.provider, Path("/input/auth.json").resolve(strict=True), args.operation)
        else:
            return check(args.provider)
    except (OSError, KeyError, TypeError, ValueError):
        print("subscription credential operation failed", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
