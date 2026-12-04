"""Preview, apply or restore the one Open Connector v1.11 pilot grant."""
import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path
from uuid import UUID

ORIGIN = "https://open-connector.homelab0.org"
SERVICE = "approval_relay"
ENDPOINT = "http://open-flow-approval:8080/mcp"
ACTIONS = (f"{SERVICE}.request_approval", f"{SERVICE}.approval_status")
TIMED_ACTIONS = tuple(f"{SERVICE}.{name}" for name in (
    "request_timed_access", "timed_access_status", "read_approved_vault_metadata",
))
POLICY_FIELDS = ("allowedActions", "blockedActions", "allowedProxies", "allowedConnections", "allowedTriggers")


class CutoverError(Exception):
    pass


def matches(rule, action):
    return rule == "*" or (action.startswith(rule[:-1]) if rule.endswith(".*") else action == rule)


def exact(items, predicate, label):
    found = [item for item in items if predicate(item)]
    if len(found) != 1:
        raise CutoverError(f"expected one exact {label}")
    return found[0]


def identity(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise CutoverError("expected exact Open Connector UUID")
    return value


def policy(record):
    result = {}
    for field in POLICY_FIELDS:
        values = record.get(field, []) if field == "allowedTriggers" else record.get(field)
        if (not isinstance(values, list) or not all(isinstance(value, str) and value for value in values)
                or len(set(values)) != len(values)):
            raise CutoverError(f"unexpected {field}")
        result[field] = list(values)
    return result


def require_exclusive(records, omarchy, relay_id=None, actions=ACTIONS):
    for record in records:
        if record.get("id") == omarchy["id"] or record.get("scope") != omarchy.get("scope"):
            continue
        grant = policy(record)
        connections = grant["allowedConnections"]
        if connections and (relay_id is None or relay_id not in connections):
            continue
        for action in actions:
            allowed = grant["allowedActions"]
            if ((not allowed or any(matches(rule, action) for rule in allowed))
                    and not any(matches(rule, action) for rule in grant["blockedActions"])):
                raise CutoverError("another same-scope runtime grant can use the approval service")


def plan(record, connections, catalog, ids):
    _, homelab, lumose, relay = ids
    for cid, service, name in ((homelab, "one_password", "homelab-ai-access"),
                               (lumose, "one_password", "lumose-develop"),
                               (relay, SERVICE, "default")):
        exact(connections, lambda item: item.get("id") == cid and item.get("service") == service
              and item.get("connectionName") == name and item.get("configured") is True
              and item.get("scope") == record.get("scope"), name + " connection")
    if (catalog.get("service") != SERVICE or catalog.get("endpoint") != ENDPOINT
            or catalog.get("syncConnectionId") != relay or catalog.get("enabled") is not True
            or catalog.get("syncError") or sorted(item["id"] for item in catalog["actions"]) != sorted(ACTIONS)):
        raise CutoverError("relay catalog does not match the two tools and exact synced connection")
    before = policy(record)
    allowed = before["allowedConnections"]
    if homelab not in allowed or lumose not in allowed or relay in allowed:
        raise CutoverError("Omarchy must explicitly grant both original connections and exclude the relay before cutover")
    if any(matches(rule, action) for rule in before["blockedActions"] for action in ACTIONS):
        raise CutoverError("an existing block excludes a relay action")
    after = {**before, "allowedConnections": [value for value in allowed if value != homelab] + [relay]}
    if before["allowedActions"]:
        after["allowedActions"] = before["allowedActions"] + [
            action for action in ACTIONS if not any(matches(rule, action) for rule in before["allowedActions"])
        ]
    return {"version": 1, "ids": ids, "before": before, "after": after}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def read_admin(credential):
    if set(credential) - {"administrator", "cookie"} or not credential.get("administrator"):
        raise CutoverError("provide existing administrator session and credential via stdin")
    headers = {"Accept": "application/json", "Authorization": "Bearer " + credential["administrator"]}
    if credential.get("cookie"):
        headers["Cookie"] = credential["cookie"]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def api(path, body=None):
        req = urllib.request.Request(ORIGIN + "/api/" + path,
                                     headers={**headers, **({"Content-Type": "application/json"} if body else {})},
                                     method="GET" if body is None else "PUT",
                                     data=None if body is None else json.dumps(body).encode())
        with opener.open(req, timeout=8) as response:
            return json.load(response)

    return api


def save_snapshot(path, result):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")


def run(api, mode, ids, path):
    token_id = ids[0]

    def current(*, exclusive=False):
        records = api("runtime-tokens")
        omarchy = exact(records, lambda item: item.get("id") == token_id
                        and item.get("name") == "omarchy-ai-access", "Omarchy runtime record")
        if exclusive:
            require_exclusive(records, omarchy, ids[3] if len(ids) == 4 else None)
        return omarchy

    if mode == "check-clients":
        current(exclusive=True)
        return "No other current runtime key can use the proposed approval service."

    def preview(record):
        return plan(record, api("connections"), api("custom-mcp/" + SERVICE), ids)

    if mode == "preview":
        result = preview(current(exclusive=True))
        save_snapshot(path, result)
        return "Preview saved. Homelab removal and Lumose preservation verified."

    snapshot = json.loads(Path(path).read_text())
    if snapshot["version"] != 1 or snapshot["ids"] != ids:
        raise CutoverError("snapshot does not match exact IDs")
    record = current(exclusive=mode == "apply")
    before = policy(snapshot["before"])
    after = policy(snapshot["after"])
    # A snapshot is local input. Validate its delta even when restoring.
    if mode == "apply":
        if preview(record) != snapshot:
            raise CutoverError("current policy or relay catalog drifted since preview")
        expected, intended = before, after
    else:
        homelab, lumose, relay = ids[1:]
        if (homelab not in before["allowedConnections"] or relay in before["allowedConnections"]
                or lumose not in before["allowedConnections"]
                or after["allowedConnections"] != [v for v in before["allowedConnections"] if v != homelab] + [relay]
                or any(before[f] != after[f] for f in ("blockedActions", "allowedProxies", "allowedTriggers"))
                or after["allowedActions"] != before["allowedActions"] + [
                    action for action in ACTIONS
                    if before["allowedActions"] and not any(matches(rule, action) for rule in before["allowedActions"])
                ]):
            raise CutoverError("snapshot has an unexpected rollback delta")
        expected, intended = after, before
    if policy(current(exclusive=mode == "apply")) != expected:
        raise CutoverError("Omarchy policy changed before write")
    written = api("runtime-tokens/" + token_id, intended)
    if written.get("id") != token_id or policy(written) != intended or policy(current(exclusive=mode == "apply")) != intended:
        raise CutoverError("policy write could not be verified; inspect the current grant")
    return "Omarchy policy verified after " + mode + "."


def timed_grant(api, mode, ids, snapshot_path):
    token_id, homelab_id, lumose_id, relay_id = ids

    def current():
        records = api("runtime-tokens")
        record = exact(records, lambda item: item.get("id") == token_id
                       and item.get("name") == "omarchy-ai-access", "Omarchy runtime record")
        if mode != "timed-restore":
            require_exclusive(records, record, relay_id, ACTIONS + TIMED_ACTIONS)
        grant = policy(record)
        if (relay_id not in grant["allowedConnections"] or lumose_id not in grant["allowedConnections"]
                or homelab_id in grant["allowedConnections"]):
            raise CutoverError("Omarchy must grant the relay and Lumose with direct Homelab access removed")
        return record, grant

    record, before = current()
    for cid, service, name in ((homelab_id, "one_password", "homelab-ai-access"),
                               (lumose_id, "one_password", "lumose-develop"), (relay_id, SERVICE, "default")):
        exact(api("connections"), lambda item: item.get("id") == cid and item.get("service") == service
              and item.get("connectionName") == name and item.get("configured") is True
              and item.get("scope") == record.get("scope"), name + " connection")
    def intended(grant):
        if any(matches(rule, action) for rule in grant["blockedActions"] if rule not in TIMED_ACTIONS
               for action in TIMED_ACTIONS):
            raise CutoverError("a broader rule explicitly blocks timed approval")
        if not set(TIMED_ACTIONS) <= set(grant["blockedActions"]):
            raise CutoverError("expected the three explicit timed-action blocks")
        allowed = grant["allowedActions"]
        return {**grant,
                "blockedActions": [rule for rule in grant["blockedActions"] if rule not in TIMED_ACTIONS],
                "allowedActions": allowed + [a for a in TIMED_ACTIONS
                                             if allowed and not any(matches(rule, a) for rule in allowed)]}

    if mode == "timed-precheck":
        intended(before)
        return "Verified the timed actions stay blocked for every runtime key before catalog sync."
    if mode != "timed-restore":
        catalog = api("custom-mcp/" + SERVICE)
        if (catalog.get("service") != SERVICE or catalog.get("endpoint") != ENDPOINT
                or catalog.get("syncConnectionId") != relay_id or catalog.get("enabled") is not True
                or catalog.get("syncError")
                or sorted(item["id"] for item in catalog["actions"]) != sorted(ACTIONS + TIMED_ACTIONS)):
            raise CutoverError("sync and verify the five approval tools before enabling the pilot")

    if mode == "timed-preview":
        after = intended(before)
        save_snapshot(snapshot_path, {"version": 2, "ids": ids, "before": before, "after": after})
        return "Timed grant preview saved."
    snapshot = json.loads(Path(snapshot_path).read_text())
    if snapshot["version"] != 2 or snapshot["ids"] != ids:
        raise CutoverError("snapshot does not match the exact timed grant")
    original, updated = policy(snapshot["before"]), policy(snapshot["after"])
    if intended(original) != updated:
        raise CutoverError("snapshot changes an unrelated grant")
    expected, target = (original, updated) if mode == "timed-apply" else (updated, original)
    if current()[1] != expected:
        raise CutoverError("Omarchy grant changed since the timed preview")
    written = api("runtime-tokens/" + token_id, target)
    if written.get("id") != token_id or policy(written) != target or current()[1] != target:
        raise CutoverError("timed grant could not be verified")
    return "Omarchy timed grant verified after " + mode + "."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--restore", action="store_true")
    mode.add_argument("--check-clients", action="store_true")
    for step in ("precheck", "preview", "apply", "restore"):
        mode.add_argument("--timed-" + step, action="store_const", const="timed-" + step, dest="timed")
    parser.add_argument("--token-id", required=True)
    for name in ("homelab-id", "lumose-id", "relay-id", "snapshot"):
        parser.add_argument("--" + name)
    args = parser.parse_args()
    try:
        ids = [identity(args.token_id)]
        if not args.check_clients:
            if (not all((args.homelab_id, args.lumose_id, args.relay_id))
                    or not (args.snapshot or args.timed == "timed-precheck")):
                raise CutoverError("preview, apply and restore require all IDs and --snapshot")
            ids.extend(identity(value) for value in (args.homelab_id, args.lumose_id, args.relay_id))
        if len(set(ids)) != len(ids):
            raise CutoverError("the four immutable IDs must be distinct")
        admin = read_admin(json.load(sys.stdin))
        if args.timed:
            print(timed_grant(admin, args.timed, ids, args.snapshot))
            return
        action = "check-clients" if args.check_clients else "apply" if args.apply else "restore" if args.restore else "preview"
        print(run(admin, action, ids, args.snapshot))
    except CutoverError as error:
        parser.exit(1, str(error) + "\n")
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as error:
        parser.exit(1, "Cutover stopped: " + type(error).__name__ + "\n")


if __name__ == "__main__":
    main()
