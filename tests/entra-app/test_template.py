# /// script
# requires-python = ">=3.12"
# dependencies = ["crossplane-function-sdk-python==0.15.1", "pyyaml==6.0.5"]
# ///
"""Tests for the EntraApp template.

Runs the template from the Composition in the real function-go-templating image,
at the version pinned in function.yaml, against a simulated Entra, 1Password and
clock. Nothing leaves this machine apart from the image download.

    uv run tests/entra-app/test_template.py

Every test runs in a process of its own, a few at a time. Give names to run only
those: test_template.py test_new_app
"""

import base64
import concurrent.futures
import datetime as dt
import os
import pathlib
import subprocess
import sys
import unittest
import uuid
import zlib

import grpc
import yaml
from crossplane.function import resource as xr
from crossplane.function.proto.v1 import run_function_pb2 as fnv1
from crossplane.function.proto.v1 import run_function_pb2_grpc as grpcv1

APP = pathlib.Path(__file__).parents[2] / "kubernetes/apps/crossplane-system/entra-app/app"
IMAGE = yaml.safe_load((APP / "function.yaml").read_text())["spec"]["package"]
STEP = yaml.safe_load((APP / "composition.yaml").read_text())["spec"]["pipeline"][0]
CLOCK = "{{- $now := now | unixEpoch | int64 }}"
NAME = "gotemplating.fn.crossplane.io/composition-resource-name"

OWNER = "11111111-1111-1111-1111-111111111111"
GRAPH = "22222222-2222-2222-2222-222222222222"
GROUP = "33333333-3333-3333-3333-333333333333"
OTHER_GROUP = "44444444-4444-4444-4444-444444444444"
SETTINGS = {"owner-principal-id": OWNER, "graph-principal-id": GRAPH}

MINUTE, HOUR, DAY = 60, 3600, 86400
START = 1_800_000_000
LIFETIME = 90 * DAY
# The longest an app may hold on to an old value: the hourly refresh that brings
# secrets to the apps, and a little for the restart.
SLOW_APP = HOUR + 5 * MINUTE


def next_period(t, name="demo", period=30 * DAY):
    offset = zlib.adler32(name.encode()) % period
    return ((t + offset) // period + 1) * period - offset


def stamp(t):
    return dt.datetime.fromtimestamp(t, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def app(**spec):
    base = {
        "displayName": "Demo",
        "homepage": "https://demo.homelab0.org",
        "redirectURIs": ["https://demo.homelab0.org/callback"],
        "scopes": ["openid", "profile", "email"],
        "access": [{"name": "friends", "groupId": GROUP}],
        "credential": {
            "item": "demo",
            "clientIdField": "clientId",
            "clientSecretField": "clientSecret",
            "rotation": 0,
        },
        "enabled": True,
    }
    return {
        "apiVersion": "identity.homelab0.org/v1alpha1",
        "kind": "EntraApp",
        "metadata": {"name": "demo", "namespace": "identity-apps"},
        "spec": base | spec,
    }


class World:
    """One EntraApp with everything around it."""

    def __init__(self, stub, composite=None, settings=SETTINGS):
        self.stub = stub
        self.composite = composite or app()
        self.settings = settings
        self.now = START
        self.observed = {}  # name in the composition -> (object, connection details)
        self.entra = {}  # key ID -> client secret
        self.item = None  # what 1Password holds
        self.seen = []  # (when it was replaced, key ID) of earlier values
        self.entra_up = self.onepassword_up = self.value_arrives = True
        self.status = {}
        self.ready = {}

    def render(self):
        template = STEP["input"]["inline"]["template"]
        assert template.count(CLOCK) == 1
        step = STEP["input"] | {
            "inline": {"template": template.replace(CLOCK, f"{{{{- $now := int64 {self.now} }}}}")}
        }
        req = fnv1.RunFunctionRequest()
        req.input.update(step)
        xr.update(req.observed.composite, self.composite)
        for name, (obj, details) in self.observed.items():
            xr.update(req.observed.resources[name], obj)
            for k, v in details.items():
                req.observed.resources[name].connection_details[k] = v
        items = req.required_resources["settings"].items
        if self.settings is not None:
            xr.update(items.add(), {"apiVersion": "v1", "kind": "ConfigMap", "data": self.settings})
        return self.stub.RunFunction(req)

    def step(self):
        rsp = self.render()
        fatal = [r.message for r in rsp.results if r.severity == fnv1.SEVERITY_FATAL]
        if fatal:
            return fatal[0]
        self.status = xr.struct_to_dict(rsp.desired.composite.resource)["status"]
        desired = {n: xr.struct_to_dict(r.resource) for n, r in rsp.desired.resources.items()}
        self.ready = {n: r.ready for n, r in rsp.desired.resources.items()}
        for gone in self.observed.keys() - desired.keys():
            obj, _ = self.observed.pop(gone)
            if obj["kind"] == "Password" and "Delete" in obj["spec"]["managementPolicies"]:
                self.entra.pop(obj.get("status", {}).get("atProvider", {}).get("keyId"), None)
        for name, new in desired.items():
            old, details = self.observed.get(name, ({"metadata": {"generation": 0}}, {}))
            generation = old["metadata"]["generation"] + (old.get("spec") != new.get("spec"))
            new["metadata"]["generation"] = generation
            new["metadata"].setdefault("name", name)
            if "status" in old:
                new["status"] = old["status"]
            self.observed[name] = (new, details)
        self.provider()
        self.external_secrets()
        self.check()
        return None

    def provider(self):
        for obj, details in self.observed.values():
            kind = obj["kind"]
            if kind in ("Secret", "PushSecret") or obj.get("status", {}).get("atProvider"):
                continue
            end = obj["spec"]["forProvider"].get("endDate")
            until = int(dt.datetime.fromisoformat(end).timestamp()) if end else None
            # Entra makes no secret that has expired already.
            if not self.entra_up or (until and until <= self.now):
                obj["status"] = {"conditions": [condition("False")]}
                continue
            at = {}
            if kind == "Application":
                at = {"clientId": "55555555-5555-5555-5555-555555555555"}
            if kind == "Principal":
                at = {"objectId": "66666666-6666-6666-6666-666666666666"}
            if kind == "Password":
                key = str(uuid.uuid4())
                assert until <= self.now + LIFETIME, end  # V12
                # Entra adds fractions of a second to the start.
                at = {"keyId": key, "startDate": stamp(self.now).replace("Z", ".2512546Z"), "endDate": end}
                self.entra[key] = {"from": self.now, "until": until}
                if self.value_arrives:
                    details["attribute.value"] = f"value of {key}".encode()
            obj["status"] = {"atProvider": {"id": str(uuid.uuid4())} | at, "conditions": [condition("True")]}

    def external_secrets(self):
        push = self.observed.get("push", ({},))[0]
        if not push:
            return
        status = push.setdefault("status", {"conditions": [condition("False")]})
        version = f"{push['metadata']['generation']}-hash"
        if status.get("syncedResourceVersion") == version:
            return
        name = push["spec"]["selector"]["secret"]["name"]
        secrets = [o for o, _ in self.observed.values() if o["kind"] == "Secret" and o["metadata"]["name"] == name]
        if not (self.onepassword_up and secrets):
            status["conditions"] = [condition("False")]
            return
        value = base64.b64decode(secrets[0]["data"]["clientSecret"]).decode().removeprefix("value of ")
        if self.item and self.item != value:
            self.seen.append((self.now, self.item))
        self.item = value
        push["status"] = {
            "syncedResourceVersion": version,
            "refreshTime": stamp(self.now),
            "conditions": [condition("True")],
        }

    def check(self):
        """What apps hold must work: the value in 1Password, and for a while the one before."""
        holds = [self.item] if self.item else []
        holds += [key for when, key in self.seen if self.now - when <= SLOW_APP]
        for key in holds:
            secret = self.entra.get(key)
            assert secret, f"{stamp(self.now)}: an app still uses {key}, and it is gone in Entra"
            assert secret["until"] > self.now, f"{stamp(self.now)}: an app still uses {key}, and it has expired"

    def run(self, duration, every=15 * MINUTE):
        end = self.now + duration
        while self.now < end:
            self.now += every
            error = self.step()
            assert error is None, error

    def kinds(self, kind):
        return {n: o for n, (o, _) in self.observed.items() if o["kind"] == kind}


def condition(status):
    return {"type": "Ready", "status": status, "reason": "Test", "lastTransitionTime": stamp(START)}


class TemplateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        channel = grpc.insecure_channel(os.environ["FUNCTION"])
        cls.addClassCleanup(channel.close)
        grpc.channel_ready_future(channel).result(timeout=30)
        cls.stub = grpcv1.FunctionRunnerServiceStub(channel)

    def world(self, *args, **kwargs):
        return World(self.stub, *args, **kwargs)

    # The objects

    def test_new_app(self):
        w = self.world(app(
            roles=[{"value": "Admin", "displayName": "Admin", "description": "Everything"}],
            access=[{"name": "friends", "groupId": GROUP, "role": "Admin"}],
            idTokenClaims=["auth_time"],
        ))
        self.assertIsNone(w.step())
        self.assertIsNone(w.step())
        application = w.kinds("Application")["application"]["spec"]
        self.assertEqual(application["managementPolicies"], ["Observe", "Create", "Update"])
        self.assertEqual(application["forProvider"]["owners"], [OWNER])
        self.assertEqual(application["forProvider"]["optionalClaims"], {"idToken": [{"name": "auth_time"}]})
        principal = w.kinds("Principal")["principal"]["spec"]["forProvider"]
        self.assertTrue(principal["appRoleAssignmentRequired"])
        self.assertTrue(principal["accountEnabled"])
        role = w.kinds("AppRole")["role-Admin"]["spec"]["forProvider"]
        self.assertEqual(str(uuid.UUID(role["roleId"])), role["roleId"])
        (access,) = w.kinds("RoleAssignment").values()
        self.assertEqual(access["spec"]["forProvider"]["appRoleId"], role["roleId"])
        self.assertEqual(access["spec"]["forProvider"]["principalObjectId"], GROUP)
        grant = w.kinds("PermissionGrant")["permission-grant"]["spec"]["forProvider"]
        self.assertEqual(grant["resourceServicePrincipalObjectId"], GRAPH)
        self.assertEqual(grant["claimValues"], ["openid", "profile", "email"])
        self.assertIn(w.item, w.entra)
        w.step()
        self.assertTrue(all(r == fnv1.READY_TRUE for r in w.ready.values()), w.ready)
        self.assertEqual(w.status["credential"]["deliveredAt"], stamp(w.now))

    def test_only_passwords_and_access_may_be_deleted(self):
        w = self.world(app(roles=[{"value": "A", "displayName": "A", "description": "A"}],
                           access=[{"name": "a", "groupId": GROUP, "role": "A"}]))
        w.step(), w.step()
        for obj, _ in w.observed.values():
            deletes = "Delete" in obj["spec"].get("managementPolicies", []) if "spec" in obj else False
            self.assertEqual(deletes, obj["kind"] in ("Password", "RoleAssignment"), obj["kind"])

    def test_ids_are_recorded(self):
        """Without its ID an object is made again in Entra when the provider restarts."""
        external = "crossplane.io/external-name"
        w = self.world(app(roles=[{"value": "A", "displayName": "A", "description": "A"}],
                           access=[{"name": "a", "groupId": GROUP, "role": "A"}]))
        w.step()
        self.assertFalse([n for n, (o, _) in w.observed.items() if external in o["metadata"]["annotations"]])
        w.step()
        entra = {n: o for n, (o, _) in w.observed.items() if o["kind"] not in ("Secret", "PushSecret")}
        self.assertEqual(len(entra), 6)
        ids = {n: o["status"]["atProvider"]["id"] for n, o in entra.items()}
        recorded = lambda: {n: w.observed[n][0]["metadata"]["annotations"].get(external) for n in ids}
        self.assertEqual(recorded(), ids)
        for n in ids:  # the status is gone for a moment: keep what was recorded
            w.observed[n][0]["status"]["atProvider"].pop("id")
        w.step()
        self.assertEqual(recorded(), ids)
        for n in ids:  # removed in Entra and made again by the provider
            w.observed[n][0]["status"]["atProvider"]["id"] = ids[n] = str(uuid.uuid4())
        w.step()
        self.assertEqual(recorded(), ids)

    def test_disabled(self):
        w = self.world(app(enabled=False))
        w.step()
        self.assertFalse(w.kinds("Principal")["principal"]["spec"]["forProvider"]["accountEnabled"])

    def test_access_change_is_a_new_object(self):
        w = self.world()
        w.step()
        before = set(w.kinds("RoleAssignment"))
        w.composite["spec"]["access"][0]["groupId"] = OTHER_GROUP
        w.step()
        after = w.kinds("RoleAssignment")
        self.assertEqual(len(after), 1)
        self.assertFalse(before & set(after))

    def test_no_access(self):
        w = self.world(app(access=[]))
        w.step()
        self.assertEqual(w.kinds("RoleAssignment"), {})

    def test_text_cannot_add_objects(self):
        plain = self.world(app(roles=[{"value": "A", "displayName": "a", "description": "a"}],
                               access=[{"name": "a", "groupId": GROUP, "role": "A"}]))
        plain.step(), plain.step()
        for bad in ('x"\n---\napiVersion: v1\nkind: Secret\nmetadata:\n  name: evil\n', "{{ fail }}", "x: y #", "'"):
            w = self.world(app(
                displayName=bad, homepage=bad, redirectURIs=[bad],
                roles=[{"value": "A", "displayName": bad, "description": bad}],
                access=[{"name": "a", "groupId": GROUP, "role": "A"}],
                credential={"item": bad, "clientIdField": bad, "clientSecretField": bad, "rotation": 0},
            ))
            self.assertIsNone(w.step())
            self.assertIsNone(w.step())
            count = lambda world: sorted(o["kind"] for o, _ in world.observed.values())
            self.assertEqual(count(w), count(plain))
            self.assertEqual(w.kinds("Application")["application"]["spec"]["forProvider"]["displayName"], bad)
            self.assertEqual(w.kinds("PushSecret")["push"]["spec"]["data"][0]["match"]["remoteRef"]["remoteKey"], bad)

    def test_missing_settings_change_nothing(self):
        for settings in (None, {}, {"owner-principal-id": OWNER}, SETTINGS | {"graph-principal-id": ""},
                         SETTINGS | {"owner-principal-id": "${IDENTITY_OWNER_PRINCIPAL_ID}"}):
            w = self.world()
            w.step()
            before = set(w.observed)
            w.settings = settings
            self.assertIn("missing in identity-system/identity-guard-params", w.step() or "")
            self.assertEqual(set(w.observed), before)

    # Client secrets over time

    def test_a_year_of_renewals(self):
        w = self.world()
        items = set()
        for _ in range(365 * 4):
            w.run(6 * HOUR, every=6 * HOUR)
            items.add(w.item)
            self.assertLessEqual(len(w.entra), 2)
        self.assertIn(len(items), (12, 13, 14))

    def test_new_secret_waits_an_hour_and_old_one_stays_a_week(self):
        w = self.world()
        w.run(HOUR)
        first = w.item
        boundary = next_period(w.now)
        w.run(boundary - 10 * MINUTE - w.now, every=HOUR)
        w.now = boundary - 10 * MINUTE
        while len(w.entra) == 1:
            w.run(5 * MINUTE, every=5 * MINUTE)
        created = w.now
        self.assertEqual(created, boundary)
        self.assertEqual(w.item, first)
        while w.item == first:
            w.run(5 * MINUTE, every=5 * MINUTE)
        self.assertGreaterEqual(w.now - created, HOUR)
        self.assertLessEqual(w.now - created, HOUR + 10 * MINUTE)
        switched = w.now
        w.run(7 * DAY - HOUR, every=HOUR)
        while first in w.entra:
            w.run(5 * MINUTE, every=5 * MINUTE)
        self.assertGreaterEqual(w.now - switched, 7 * DAY)
        self.assertLessEqual(w.now - switched, 7 * DAY + 10 * MINUTE)

    def test_forced_renewal(self):
        w = self.world()
        w.run(DAY)
        leaked = w.item
        raised = w.now
        w.composite["spec"]["credential"]["rotation"] = 1
        while w.item == leaked:
            w.run(MINUTE, every=MINUTE)
        self.assertLessEqual(w.now - raised, 15 * MINUTE)
        while leaked in w.entra:
            w.run(5 * MINUTE, every=5 * MINUTE)
        self.assertLessEqual(w.now - raised, 2 * HOUR + 20 * MINUTE)
        w.run(60 * DAY, every=HOUR)

    def test_forced_renewal_around_the_end_of_a_period(self):
        """Two renewals at the same time, in every order."""
        for offset in range(-3 * HOUR, 3 * HOUR, 10 * MINUTE):
            w = self.world()
            w.now = next_period(START) - 4 * HOUR
            w.run(4 * HOUR + offset, every=10 * MINUTE)
            w.composite["spec"]["credential"]["rotation"] = 1
            w.run(8 * HOUR, every=10 * MINUTE)
            w.run(8 * DAY, every=HOUR)
            self.assertEqual(len(w.entra), 1)
            self.assertEqual(len(w.kinds("Secret")), 1)

    def test_entra_down_for_a_renewal(self):
        """One missed renewal: the current secret carries on and the next period fixes it."""
        w = self.world()
        w.run(DAY)
        w.entra_up = False
        w.run(50 * DAY, every=6 * HOUR)
        self.assertIn(fnv1.READY_FALSE, w.ready.values())
        w.entra_up = True
        w.run(60 * DAY, every=HOUR)
        self.assertEqual(len(w.entra), 1)

    def test_value_lost_on_the_way(self):
        """Entra made the secret, but the value did not reach the cluster."""
        w = self.world()
        w.run(DAY)
        first = w.item
        w.value_arrives = False
        w.run(31 * DAY, every=HOUR)
        self.assertEqual(w.item, first)
        self.assertIn(fnv1.READY_FALSE, w.ready.values())
        w.value_arrives = True
        w.run(45 * DAY, every=HOUR)
        self.assertNotEqual(w.item, first)
        w.run(20 * DAY, every=HOUR)
        self.assertLessEqual(len(w.entra), 2)

    def test_first_value_lost(self):
        w = self.world()
        w.value_arrives = False
        w.run(HOUR)
        self.assertIsNone(w.item)
        w.value_arrives = True
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(HOUR)
        self.assertIsNotNone(w.item)

    def test_onepassword_down_for_two_months(self):
        """Nothing is deleted in Entra while 1Password has not taken the new one."""
        w = self.world()
        w.run(DAY)
        first = w.item
        w.onepassword_up = False
        w.run(59 * DAY, every=6 * HOUR)
        self.assertEqual(w.item, first)
        self.assertIn(first, w.entra)
        self.assertEqual(w.status["credential"]["deliveredAt"], "")
        w.onepassword_up = True
        w.run(2 * HOUR)
        self.assertNotEqual(w.item, first)
        self.assertIn(first, w.entra)
        w.run(30 * DAY, every=HOUR)
        self.assertLessEqual(len(w.entra), 2)

    def test_all_secrets_expired(self):
        """After a very long failure the first new secret is used at once."""
        w = self.world()
        w.run(DAY)
        w.entra_up = False
        w.check = lambda: None
        w.run(100 * DAY, every=12 * HOUR)
        w.entra_up = True
        w.run(10 * MINUTE, every=5 * MINUTE)
        self.assertGreater(w.entra[w.item]["until"], w.now)

    def test_secret_removed_by_hand(self):
        """Somebody deletes the client secret in Entra; the provider makes a new one."""
        w = self.world()
        w.run(DAY)
        (name,) = w.kinds("Password")
        obj, details = w.observed[name]
        w.entra.pop(w.item)
        w.item = None
        obj["status"] = {}
        details.clear()
        w.run(10 * MINUTE, every=5 * MINUTE)
        self.assertIn(w.item, w.entra)

    def test_item_change_pushes_again(self):
        w = self.world()
        w.run(DAY)
        generation = w.kinds("PushSecret")["push"]["metadata"]["generation"]
        w.run(DAY)
        self.assertEqual(w.kinds("PushSecret")["push"]["metadata"]["generation"], generation)
        w.composite["spec"]["credential"]["item"] = "other"
        w.run(HOUR)
        self.assertEqual(w.kinds("PushSecret")["push"]["metadata"]["generation"], generation + 1)

    def test_secrets_stay_out_of_everything_but_the_secret(self):
        w = self.world()
        w.run(HOUR)
        rsp = w.render()
        value = f"value of {w.item}"
        hidden = base64.b64encode(value.encode()).decode()
        for name, r in rsp.desired.resources.items():
            if not name.startswith("sign-in-"):
                self.assertNotIn(hidden, str(r))
                self.assertNotIn(value, str(r))
        self.assertNotIn(hidden, str(rsp.desired.composite))
        self.assertNotIn(hidden, str(rsp.context))
        self.assertEqual(list(rsp.results), [])


def run_all(names):
    def docker(*args):
        return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()

    def run(name):
        out = subprocess.run([sys.executable, __file__, name], env=env, capture_output=True, text=True)
        print(f"{'ok  ' if out.returncode == 0 else 'FAIL'} {name}", flush=True)
        return "" if out.returncode == 0 else out.stderr

    container = docker("run", "--rm", "-d", "-p", "127.0.0.1::9443", IMAGE, "--insecure")
    try:
        env = os.environ | {"FUNCTION": docker("port", container, "9443").splitlines()[0]}
        with concurrent.futures.ThreadPoolExecutor(min(8, os.cpu_count())) as pool:
            errors = list(pool.map(run, names))
    finally:
        docker("rm", "-f", container)
    print("".join(errors), end="")
    sys.exit(any(errors))


if __name__ == "__main__":
    if "FUNCTION" in os.environ:
        unittest.main(defaultTest=[f"TemplateTest.{n}" for n in sys.argv[1:]], argv=sys.argv[:1])
    run_all(sys.argv[1:] or unittest.TestLoader().getTestCaseNames(TemplateTest))
