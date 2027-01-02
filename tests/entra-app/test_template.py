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
import json
import os
import pathlib
import subprocess
import sys
import time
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
VERSION = yaml.safe_load((APP / "xrd.yaml").read_text())["spec"]["versions"][0]
STATUS = VERSION["schema"]["openAPIV3Schema"]["properties"]["status"]
CLOCK = "{{- $now := now | unixEpoch | int64 }}"
NAME = "gotemplating.fn.crossplane.io/composition-resource-name"

OWNER = "11111111-1111-1111-1111-111111111111"
GRAPH = "22222222-2222-2222-2222-222222222222"
GROUP = "33333333-3333-3333-3333-333333333333"
OTHER_GROUP = "44444444-4444-4444-4444-444444444444"
SETTINGS = {
    "owner-principal-id": OWNER,
    "graph-principal-id": GRAPH,
    "access-groups": f"/groups/{GROUP}, /groups/{OTHER_GROUP}",
}

MINUTE, HOUR, DAY = 60, 3600, 86400
START = 1_800_000_000
LIFETIME = 90 * DAY
# The longest an app may hold on to an old value: the hourly refresh that brings
# secrets to the apps, and a little for the restart.
SLOW_APP = HOUR + 5 * MINUTE


# Sets of managementPolicies that the provider accepts without LateInitialize. With any
# other set it does nothing at all (crossplane-runtime, defaultSupportedManagementPolicies).
SUPPORTED = [
    {"Observe"}, {"Observe", "Create"}, {"Observe", "Update"}, {"Observe", "Delete"},
    {"Observe", "Create", "Update"}, {"Observe", "Create", "Delete"},
    {"Observe", "Create", "Update", "Delete"},
]
PENDING = "crossplane.io/external-create-pending"
RETIRE = {"annotations": {"identity.homelab0.org/retire": "true"}}
FINALIZER = "pushsecret.externalsecrets.io/finalizer"
STORE = "ClusterSecretStore/onepassword-app-credentials"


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
        self.client_id = None  # the same, in the other field
        self.seen = []  # (when it was replaced, key ID) of earlier values
        self.entra_up = self.onepassword_up = self.value_arrives = True
        self.external_secrets_up = self.provider_up = True
        self.makes_again = True  # a client secret that somebody deleted in Entra
        self.broken = set()  # what the provider gets an error for
        self.refused = set()  # fields that 1Password does not take
        self.gave_up = {}  # PushSecret -> the generation that External Secrets is done with
        self.may_empty = False  # is External Secrets meant to empty the fields?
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
        self.status = self.composite["status"] = xr.struct_to_dict(rsp.desired.composite.resource)["status"]
        fits(self.status, STATUS)
        desired = {n: xr.struct_to_dict(r.resource) for n, r in rsp.desired.resources.items()}
        self.ready = {n: r.ready for n, r in rsp.desired.resources.items()}
        self.ready[""] = rsp.desired.composite.ready or fnv1.READY_TRUE  # the app itself
        assert "null" not in json.dumps(list(desired.values())), "an object with an empty field"
        for gone in self.observed.keys() - desired.keys():
            obj, _ = self.observed.pop(gone)
            if obj["kind"] == "Password" and "Delete" in obj["spec"]["managementPolicies"]:
                self.entra.pop(obj.get("status", {}).get("atProvider", {}).get("keyId"), None)
            if obj["kind"] == "PushSecret" and FINALIZER in obj["metadata"].get("finalizers", []):
                self.empty(obj)
        # Crossplane takes away first, then writes the objects in any order, and the status at
        # the end. External Secrets may look at any moment. So the worst case is a PushSecret
        # that is there without its Secret, and a deletion just before that.
        self.external_secrets()
        for name, new in sorted(desired.items(), key=lambda o: (o[1]["kind"] != "PushSecret", o[0])):
            if "managementPolicies" in new.get("spec", {}):
                assert set(new["spec"]["managementPolicies"]) in SUPPORTED, name
            old, details = self.observed.get(name, ({"metadata": {"generation": 0}}, {}))
            if self.status["retire"] and old.get("spec", {}).get("deletionPolicy") == "Delete":
                assert old["spec"] == new["spec"], f"{name} changes while the app can be deleted"
            generation = old["metadata"]["generation"] + (old.get("spec") != new.get("spec"))
            new["metadata"]["generation"] = generation
            # Written by others, so they stay when the template prints the object again.
            if "finalizers" in old["metadata"]:
                new["metadata"]["finalizers"] = old["metadata"]["finalizers"]
            if PENDING in old["metadata"].get("annotations", {}):
                new["metadata"]["annotations"].setdefault(PENDING, old["metadata"]["annotations"][PENDING])
            new["metadata"].setdefault("name", name)
            if "status" in old:
                new["status"] = old["status"]
            self.observed[name] = (new, details)
            if new["kind"] == "PushSecret":
                self.external_secrets()
        if self.provider_up:
            self.provider()
        self.external_secrets()
        self.check()
        return None

    def provider(self):
        # The app first: its parts wait until it has an ID.
        for name, (obj, details) in sorted(self.observed.items(), key=lambda o: o[1][0]["kind"] != "Application"):
            kind = obj["kind"]
            if kind in ("Secret", "PushSecret"):
                continue
            at = obj.get("status", {}).get("atProvider")
            if at and kind == "Password" and self.entra_up and self.makes_again and at["keyId"] not in self.entra:
                obj["status"], at = {}, None
                details.clear()
            if at:
                # It looks again now and then, and after a change. It says so when that fails.
                up = "True" if self.entra_up and name not in self.broken else "False"
                obj["status"]["conditions"] = [condition("True"), condition(up, "Synced", obj)]
                continue
            if "Create" not in obj["spec"]["managementPolicies"]:
                obj["status"] = {"conditions": [condition("False"), condition("True", "Synced", obj)]}
                continue
            obj["metadata"]["annotations"][PENDING] = stamp(self.now)
            end = obj["spec"]["forProvider"].get("endDate")
            until = int(dt.datetime.fromisoformat(end).timestamp()) if end else None
            # Without the app there is no reference to fill in.
            app_ = self.application()
            app_id = app_["metadata"]["annotations"].get("crossplane.io/external-name")
            app_id = app_id or app_.get("status", {}).get("atProvider", {}).get("id")
            parts_wait = kind != "Application" and not app_id
            # Entra makes no secret that has expired already.
            if not self.entra_up or parts_wait or (until and until <= self.now):
                obj["status"] = {"conditions": [condition("False"), condition("False", "Synced", obj)]}
                continue
            at = {"id": str(uuid.uuid4())}
            if kind == "Application":
                at |= {"clientId": "55555555-5555-5555-5555-555555555555"}
            if kind == "Principal":
                at |= {"objectId": "66666666-6666-6666-6666-666666666666"}
            if kind == "Password":
                key = str(uuid.uuid4())
                assert until <= self.now + LIFETIME, end  # V12
                # Entra adds fractions of a second to the start.
                at |= {"keyId": key, "startDate": stamp(self.now).replace("Z", ".2512546Z"), "endDate": end}
                at["applicationId"] = self.application()["status"]["atProvider"]["id"]
                self.entra[key] = {"from": self.now, "until": until}
                if self.value_arrives:
                    details["attribute.value"] = f"value of {key}".encode()
            seen = "False" if name in self.broken else "True"
            obj["status"] = {"atProvider": at, "conditions": [condition("True"), condition(seen, "Synced", obj)]}

    def application(self):
        return self.observed["application"][0]

    def push(self, key="clientSecret"):
        """The PushSecret for one of the two fields."""
        (push,) = (o for o in self.kinds("PushSecret").values() if o["spec"]["data"][0]["match"]["secretKey"] == key)
        return push

    def copies(self):
        """The Secrets with a client secret."""
        return self.kinds("Secret")

    def lose(self, *kinds):
        """Loses all Secrets, both PushSecrets, or the one for the field that is named."""
        for kind in kinds:
            lost = [self.push(kind)["metadata"]["name"]] if kind.startswith("client") else self.kinds(kind)
            for name in list(lost):
                del self.observed[name]

    def external_secrets(self):
        if self.external_secrets_up:
            for push in self.kinds("PushSecret").values():
                if push["spec"]["deletionPolicy"] == "Delete":
                    push["metadata"]["finalizers"] = [FINALIZER]
                else:
                    push["metadata"].pop("finalizers", None)
                self.deliver(push)

    def deliver(self, push):
        status = push.setdefault("status", {"conditions": [condition("False")]})
        name, generation = push["metadata"]["name"], push["metadata"]["generation"]
        version = f"{generation}-hash"
        if status.get("syncedResourceVersion") == version or self.gave_up.get(name) == generation:
            return
        source = push["spec"]["selector"]["secret"]["name"]
        secrets = [o for o, _ in self.observed.values() if o["kind"] == "Secret" and o["metadata"]["name"] == source]
        # One field each: with two of them a deletion never ends (see composition.yaml).
        (entry,) = push["spec"]["data"]
        key, remote = entry["match"]["secretKey"], entry["match"]["remoteRef"]
        status["conditions"] = [condition("False")]
        if not self.onepassword_up or key in self.refused:
            return
        if not secrets:
            if push["spec"]["deletionPolicy"] == "Delete" and status.get("syncedPushSecrets"):
                self.empty(push)
                status["syncedPushSecrets"] = {}
                status["conditions"] = [condition("False") | {"reason": "SourceDeleted"}]
                self.gave_up[name] = generation  # it only looks again after a change
            return
        value = base64.b64decode(secrets[0]["data"][key]).decode()
        if key == "clientId":
            self.client_id = value
        else:
            value = value.removeprefix("value of ")
            if self.item and self.item != value:
                self.seen.append((self.now, self.item))
            self.item = value
        push["status"] = {
            "syncedResourceVersion": version,
            "refreshTime": stamp(self.now),
            "conditions": [condition("True")],
            "syncedPushSecrets": {STORE: {f"{remote['remoteKey']}/{remote['property']}": entry}},
        }

    def empty(self, push):
        """External Secrets deletes what it remembers to have written."""
        for entry in push.get("status", {}).get("syncedPushSecrets", {}).get(STORE, {}).values():
            remote = entry["match"]["remoteRef"]
            assert self.may_empty, f"{stamp(self.now)}: {remote} is deleted in 1Password, and the app is in use"
            if remote == {"remoteKey": "demo", "property": "clientId"}:
                self.client_id = None
            if remote == {"remoteKey": "demo", "property": "clientSecret"}:
                self.item = None

    def delete(self):
        """The EntraApp is deleted. The template does not run any more."""
        self.may_empty = True
        for push in self.kinds("PushSecret").values():
            if FINALIZER in push["metadata"].get("finalizers", []):
                self.empty(push)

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

    def until(self, done, every=5 * MINUTE, limit=3 * HOUR):
        end = self.now + limit
        while not done():
            assert self.now < end, "this took too long"
            self.run(every, every)

    def kinds(self, kind):
        return {n: o for n, (o, _) in self.observed.items() if o["kind"] == kind}


def fits(value, schema, path="status"):
    """The cluster refuses a status that does not fit the definition, and drops unknown fields."""
    types = {"object": dict, "array": list, "string": str}
    assert isinstance(value, types[schema["type"]]), f"{path} is {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            fits(v, schema["properties"][k], f"{path}.{k}")
    if isinstance(value, list):
        for v in value:
            fits(v, schema["items"], f"{path}[]")


def condition(status, kind="Ready", obj=None):
    c = {"type": kind, "status": status, "reason": "Test", "lastTransitionTime": stamp(START)}
    return c | ({"observedGeneration": obj["metadata"]["generation"]} if obj else {})


class TemplateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        channel = grpc.insecure_channel(os.environ["FUNCTION"])
        cls.addClassCleanup(channel.close)
        grpc.channel_ready_future(channel).result(timeout=30)
        cls.stub = grpcv1.FunctionRunnerServiceStub(channel)

    def world(self, *args, **kwargs):
        return World(self.stub, *args, **kwargs)

    def assertNotReady(self, w, prefix):
        """Something with this prefix is not ready, and no other object is."""
        names = [n for n, r in w.ready.items() if r != fnv1.READY_TRUE and n]
        self.assertTrue(names)
        self.assertTrue(all(n.startswith(prefix) for n in names), names)

    def assertAllReady(self, w):
        self.assertEqual([n for n, r in w.ready.items() if r != fnv1.READY_TRUE], [])

    # The objects

    def test_new_app(self):
        w = self.world(app(
            roles=[{"value": "Admin", "displayName": "Admin", "description": "Everything"}],
            access=[{"name": "friends", "groupId": GROUP, "role": "Admin"}],
            idTokenClaims=["auth_time"],
        ))
        self.assertIsNone(w.step())
        self.assertIsNone(w.step())
        self.assertEqual(w.ready[""], fnv1.READY_FALSE)  # 1Password has nothing yet
        self.assertIsNone(w.step())
        application = w.kinds("Application")["application"]["spec"]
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

    def test_fixed_settings(self):
        """Each of these closes a gap, and nothing else would notice if it changed."""
        self.assertEqual(STEP["input"]["ttl"], "5m0s")  # time alone moves the renewals
        w = self.world()
        w.run(HOUR)
        app_ = w.application()["spec"]["forProvider"]
        self.assertIs(app_["preventDuplicateNames"], True)  # no second app after a crash
        self.assertEqual(app_["signInAudience"], "AzureADMyOrg")
        self.assertEqual(
            app_["web"]["implicitGrant"], {"accessTokenIssuanceEnabled": False, "idTokenIssuanceEnabled": False}
        )
        self.assertEqual(app_["web"]["homepageUrl"], w.composite["spec"]["homepage"])
        self.assertIs(w.observed["principal"][0]["spec"]["forProvider"]["appRoleAssignmentRequired"], True)
        for key in ("clientId", "clientSecret"):
            push = w.push(key)["spec"]
            self.assertEqual(push["refreshInterval"], "0s")  # a push writes the whole item
            self.assertEqual((push["updatePolicy"], push["deletionPolicy"]), ("Replace", "None"))
            self.assertEqual(
                push["secretStoreRefs"], [{"kind": "ClusterSecretStore", "name": "onepassword-app-credentials"}]
            )

    def test_provider_has_rights_to_every_active_kind(self):
        """Without the rights to one of them, the provider stops two minutes after every start."""
        folder = APP.parents[1] / "provider-azuread/app"
        active = yaml.safe_load((folder / "managedresourceactivationpolicy.yaml").read_text())["spec"]["activate"]
        allowed = {
            f"{resource}.{group}"
            for role in yaml.safe_load_all((folder / "rbac.yaml").read_text())
            if role["kind"] == "ClusterRole"
            for rule in role["rules"]
            if {"get", "list", "watch", "update", "patch"} <= set(rule["verbs"])
            for group in rule["apiGroups"]
            for resource in rule["resources"]
        }
        self.assertIn("approles.applications.azuread.m.upbound.io", active)
        for kind in active:
            name, group = kind.split(".", 1)
            self.assertLessEqual({kind, f"{name}/status.{group}"}, allowed)

    def test_only_passwords_and_access_may_be_deleted(self):
        w = self.world(app(roles=[{"value": "A", "displayName": "A", "description": "A"}],
                           access=[{"name": "a", "groupId": GROUP, "role": "A"}]))
        w.step(), w.step()
        for obj, _ in w.observed.values():
            deletes = "Delete" in obj["spec"].get("managementPolicies", []) if "spec" in obj else False
            self.assertEqual(deletes, obj["kind"] in ("Password", "RoleAssignment"), obj["kind"])

    def test_retired_app(self):
        """Only the app itself and its fields in 1Password join what may be deleted."""
        w = self.world(app(roles=[{"value": "A", "displayName": "A", "description": "A"}],
                           access=[{"name": "a", "groupId": GROUP, "role": "A"}]))
        w.run(HOUR)
        self.assertAllReady(w)
        specs = lambda: json.loads(json.dumps({n: o.get("spec") for n, (o, _) in w.observed.items()}))
        before, item, entra = specs(), w.item, dict(w.entra)
        pushes = list(w.kinds("PushSecret"))
        self.assertEqual(len(pushes), 2)
        for value in ("false", "True", ""):  # only "true" counts, like in V18 and V21
            w.composite["metadata"]["annotations"] = {"identity.homelab0.org/retire": value}
            w.step()
            self.assertEqual(specs(), before)
            self.assertEqual(w.status["retire"], "")
        w.composite["metadata"] |= RETIRE
        w.step()
        self.assertEqual(w.status["retire"], "waiting")  # the parts only hear about it now
        w.step()
        self.assertEqual(w.status["retire"], "ready")
        w.run(HOUR)
        after = specs()
        self.assertEqual(after["application"].pop("managementPolicies"), ["Observe", "Delete"])
        expected = json.loads(json.dumps(before))
        del expected["application"]["managementPolicies"]
        for push in pushes:
            self.assertEqual(after[push].pop("deletionPolicy"), "Delete")
            del expected[push]["deletionPolicy"]
        self.assertEqual(after, expected)
        # People can still sign in until the EntraApp is deleted. Nothing is renewed meanwhile.
        self.assertEqual((w.item, w.entra), (item, entra))
        self.assertAllReady(w)
        specs_ = {n: o["spec"] for n, o in w.kinds("PushSecret").items()}
        w.run(40 * DAY, every=3 * HOUR)
        self.assertEqual((w.item, w.status["retire"], w.status["problem"]), (item, "ready", ""))
        self.assertEqual(w.entra, entra)  # none that nobody uses either
        while not w.status["problem"]:
            w.run(DAY, every=DAY)
        self.assertIn("gets no new client secret", w.status["problem"])
        self.assertGreater(w.entra[item]["until"] - w.now, 12 * DAY)  # in time to do something
        self.assertEqual(w.status["retire"], "ready")
        self.assertEqual({n: o["spec"] for n, o in w.kinds("PushSecret").items()}, specs_)
        # Changed your mind? Then it is an app like any other again.
        del w.composite["metadata"]["annotations"]
        w.step()
        self.assertEqual(w.status["retire"], "")
        w.run(2 * HOUR)
        self.assertNotEqual(w.item, item)
        self.assertEqual(w.application()["spec"]["managementPolicies"], ["Observe", "Update"])
        self.assertEqual({o["spec"]["deletionPolicy"] for o in w.kinds("PushSecret").values()}, {"None"})
        self.assertAllReady(w)

    def assertCanBeRepaired(self, w):
        """It waits and says what to do. That helps, and the fields can be deleted afterwards."""
        self.assertEqual(w.status["retire"], "waiting")
        self.assertIn("raise credential.rotation by one", w.status["problem"])
        self.assertNotEqual(w.ready[""], fnv1.READY_TRUE)
        del w.composite["metadata"]["annotations"]
        w.composite["spec"]["credential"]["rotation"] += 1
        w.run(30 * MINUTE, every=5 * MINUTE)
        w.composite["metadata"] |= RETIRE
        w.run(5 * MINUTE, every=MINUTE)
        self.assertEqual((w.status["retire"], w.status["problem"]), ("ready", ""))
        self.assertTrue(w.item in w.entra and w.client_id)
        w.delete()
        self.assertEqual((w.item, w.client_id), (None, None))

    def retired(self, **down):
        """A running app that is marked while something else is down."""
        w = self.world()
        w.run(HOUR)
        for name, value in down.items():
            setattr(w, name, value)
        w.composite["metadata"] |= RETIRE
        w.run(HOUR)
        return w

    def test_retired_app_waits_for_1password(self):
        """Otherwise the two fields would stay there, and nobody would notice."""
        for down in ("onepassword_up", "external_secrets_up"):
            with self.subTest(down):
                w = self.retired(**{down: False})
                self.assertEqual(w.status["retire"], "waiting")
                setattr(w, down, True)
                w.step(), w.step()
                self.assertEqual(w.status["retire"], "ready")
        # External Secrets took the value, but has not put its finalizer there.
        for key in ("clientId", "clientSecret"):
            w = self.retired()
            self.assertEqual(w.status["retire"], "ready")
            w.push(key)["metadata"].pop("finalizers")
            w.external_secrets_up = False
            w.step()
            self.assertEqual(w.status["retire"], "waiting")

    def test_retired_app_waits_for_every_order_to_delete(self):
        """Crossplane may have been refused one of them, or not got to it yet."""
        for change in (
            lambda w: w.application()["spec"].update(managementPolicies=["Observe", "Update"]),
            lambda w: w.push()["spec"].update(deletionPolicy="None"),
            lambda w: w.push("clientId")["spec"].update(deletionPolicy="None"),
        ):
            w = self.retired()
            self.assertEqual(w.status["retire"], "ready")
            change(w)
            w.step()
            self.assertEqual(w.status["retire"], "waiting")

    def test_retired_app_that_lost_its_pushsecret(self):
        """Without one, nobody would empty its field in 1Password."""
        for lost in (["PushSecret", "Secret"], ["PushSecret"], ["clientSecret"], ["clientId"]):
            with self.subTest("+".join(lost)):
                w = self.retired()
                w.lose(*lost)
                w.external_secrets_up = False
                w.step()
                self.assertEqual(w.status["retire"], "waiting")
                w.external_secrets_up = True
                w.run(HOUR)
                if lost == ["clientId"]:  # the other one says what it has to be
                    self.assertEqual((w.status["retire"], w.status["problem"]), ("ready", ""))
                    continue
                self.assertCanBeRepaired(w)

    def test_retired_app_that_lost_its_first_pushsecret(self):
        """1Password took the first value, and the PushSecret is lost before we saw that."""
        for copies in (True, False):
            w = self.world()
            w.until(lambda: w.item, every=MINUTE)
            self.assertEqual(w.status["credential"]["current"], "")
            w.lose("PushSecret", *(() if copies else ("Secret",)))
            w.composite["metadata"] |= RETIRE
            for _ in range(30):
                w.run(MINUTE, every=MINUTE)
                self.assertEqual(w.status["retire"], "waiting")
            self.assertCanBeRepaired(w)

    def test_retired_app_with_only_a_copy_left(self):
        """It says that something went to 1Password once, so the fields may still be there."""
        for rotation in (0, 1):
            for marked_before in (False, True):
                w = self.retired() if marked_before else self.world()
                w.run(HOUR)
                w.lose("PushSecret")
                w.composite.pop("status")
                w.composite["spec"]["credential"]["rotation"] = rotation
                w.composite["metadata"] |= RETIRE
                for _ in range(30):
                    w.run(MINUTE, every=MINUTE)
                    self.assertEqual(w.status["retire"], "waiting")
                self.assertCanBeRepaired(w)

    def test_marked_at_any_moment(self):
        """No field is ever empty while the app is in use (World checks that). Whenever it says
        that it can be deleted, a deletion empties both."""
        for rotation in (0, 1):
            for down in (False, True):
                for minutes in range(0, 20, 2):
                    with self.subTest(rotation=rotation, down=down, minutes=minutes):
                        w = self.world()
                        w.run(DAY)
                        w.now = next_period(w.now)
                        w.run(50 * MINUTE, every=5 * MINUTE)
                        w.composite["spec"]["credential"]["rotation"] = rotation
                        w.onepassword_up = not down
                        w.run(minutes * MINUTE, every=MINUTE)
                        asked = w.push()["spec"]["selector"]["secret"]["name"]
                        w.composite["metadata"] |= RETIRE
                        w.run(3 * MINUTE, every=MINUTE)
                        w.onepassword_up = True
                        for _ in range(20):
                            w.run(MINUTE, every=MINUTE)
                            if w.status["retire"] == "ready":
                                copy = self.world()
                                copy.observed = json.loads(json.dumps({n: [o, {}] for n, (o, _) in w.observed.items()}))
                                copy.item, copy.client_id = w.item, w.client_id
                                copy.delete()
                                self.assertEqual((copy.item, copy.client_id), (None, None))
                        self.assertEqual(w.status["retire"], "ready")
                        self.assertEqual(w.push()["spec"]["selector"]["secret"]["name"], asked)
                        self.assertIn(w.status["problem"][:30], ("", "An app that is marked to be re"))
                        self.assertTrue(w.item in w.entra and w.client_id)

    def test_marked_app_gets_no_new_client_secret(self):
        """Also after a leak: deleting the app ends it, and so does a new one without the mark."""
        w = self.world()
        w.run(DAY)
        leaked = w.item
        w.composite["spec"]["credential"]["rotation"] = 1
        w.composite["metadata"] |= RETIRE
        w.run(DAY)
        self.assertEqual((w.item, w.status["retire"]), (leaked, "ready"))
        self.assertIn("gets no new client secret", w.status["problem"])
        del w.composite["metadata"]["annotations"]
        w.run(3 * HOUR)
        self.assertNotIn(leaked, w.entra)
        self.assertEqual(w.status["problem"], "")
        self.assertAllReady(w)

    def test_marked_before_anything_went_to_1password(self):
        """There is nothing to delete, and it must stay like that."""
        w = self.world()
        w.value_arrives = False
        w.run(HOUR)
        w.composite["metadata"] |= RETIRE
        w.run(HOUR)
        self.assertEqual(w.status["retire"], "ready")
        w.value_arrives = True
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(DAY)
        self.assertFalse(w.kinds("PushSecret"))
        self.assertEqual((w.status["retire"], w.item), ("ready", None))

    def test_source_lost_and_marked(self):
        """External Secrets would empty the fields if it got the order to delete without it."""
        for value in (True, False):
            w = self.world()
            w.run(DAY)
            if not value:
                w.observed[next(iter(w.kinds("Password")))][1].clear()
            w.lose("Secret")
            w.composite["metadata"] |= RETIRE
            w.step()
            self.assertEqual({o["spec"]["deletionPolicy"] for o in w.kinds("PushSecret").values()}, {"None"})
            w.run(HOUR)
            if value:
                self.assertEqual((w.status["retire"], w.status["problem"]), ("ready", ""))
            else:
                self.assertCanBeRepaired(w)

    def test_source_lost_while_marked(self):
        """It is made again from the value, and not needed any more once External Secrets is done."""
        w = self.world()
        w.run(DAY)
        w.onepassword_up = False
        w.composite["metadata"] |= RETIRE
        w.step()
        w.lose("Secret")
        w.step()
        w.onepassword_up = True
        w.run(HOUR)
        self.assertEqual((w.status["retire"], w.status["problem"]), ("ready", ""))
        w.observed[next(iter(w.kinds("Password")))][1].clear()
        w.lose("Secret")
        w.run(HOUR)
        self.assertEqual((w.status["retire"], w.status["problem"]), ("ready", ""))

    def test_mark_taken_off_while_a_renewal_waits(self):
        """Crossplane takes the old Secret away before it changes the order to delete."""
        for minutes in range(5):
            w = self.world()
            w.run(DAY)
            w.now = next_period(w.now)
            w.run(30 * MINUTE, every=5 * MINUTE)
            self.assertEqual(len(w.entra), 2)  # the new one is there, and waits its hour
            w.composite["metadata"] |= RETIRE
            w.run(DAY)
            old, w.onepassword_up = w.item, False
            for push in w.kinds("PushSecret").values():
                push["status"]["syncedResourceVersion"] = ""  # External Secrets tries something
            del w.composite["metadata"]["annotations"]
            w.run(minutes * MINUTE, every=MINUTE)
            w.onepassword_up = True
            w.run(HOUR)
            self.assertNotEqual(w.item, old)
            self.assertAllReady(w)

    def test_mark_taken_off_while_external_secrets_is_at_work(self):
        """It has read one order to delete, and looks for the Secret some time later."""
        for key, other in (("clientId", "clientSecret"), ("clientSecret", "clientId")):
            w = self.world()
            w.run(DAY)
            old, w.onepassword_up = w.item, False
            w.composite["metadata"] |= RETIRE
            w.step()
            read = json.dumps(w.push(key))
            self.assertIn(FINALIZER, read)
            del w.composite["metadata"]["annotations"]
            w.composite["spec"]["credential"]["rotation"] = 1
            w.external_secrets_up, w.onepassword_up = False, True
            w.step()
            del w.push(other)["metadata"]["finalizers"]  # it is done with the other field
            w.deliver(w.push(other))
            for _ in range(30):
                w.run(MINUTE, every=MINUTE)
                before = w.item, w.client_id, list(w.seen)
                w.deliver(json.loads(read))  # World checks that the field is not emptied
                w.item, w.client_id, w.seen = before
            w.external_secrets_up = True
            w.run(HOUR, every=5 * MINUTE)
            self.assertNotEqual(w.item, old)
            self.assertEqual(len(w.copies()), 1)
            self.assertAllReady(w)

    def test_mark_taken_off_before_external_secrets_saw_it(self):
        """It reads one order to delete just when Crossplane takes the old Secret away."""
        for key, other in (("clientId", "clientSecret"), ("clientSecret", "clientId")):
            w = self.world()
            w.run(DAY)
            w.now = next_period(w.now)
            w.run(30 * MINUTE, every=5 * MINUTE)
            self.assertEqual(len(w.entra), 2)  # the new one can go as soon as the mark is off
            old, w.external_secrets_up = w.item, False
            w.composite["metadata"] |= RETIRE
            w.run(2 * HOUR)
            w.push(other)["spec"]["deletionPolicy"] = "None"  # Crossplane could not write this one
            self.assertEqual(w.push(key)["spec"]["deletionPolicy"], "Delete")
            self.assertNotIn(FINALIZER, json.dumps(w.kinds("PushSecret")))
            del w.composite["metadata"]["annotations"]
            w.external_secrets_up = True
            w.step()  # World checks that the field is not emptied
            w.run(HOUR, every=5 * MINUTE)
            self.assertNotEqual(w.item, old)
            self.assertEqual(len(w.copies()), 1)
            self.assertAllReady(w)

    def test_field_emptied_by_external_secrets(self):
        """Somebody deleted the Secret just before External Secrets was done."""
        for key in ("clientId", "clientSecret"):
            w = self.retired()
            w.lose("Secret")
            w.push(key)["status"]["syncedResourceVersion"] = ""
            w.may_empty = True
            w.external_secrets()
            w.may_empty = False
            self.assertEqual((w.item is None, w.client_id is None), (key == "clientSecret", key == "clientId"))
            w.run(HOUR)
            self.assertCanBeRepaired(w)

    def test_retired_app_waits_when_external_secrets_forgot_what_it_wrote(self):
        """It would leave the field behind without a word."""
        for key in ("clientId", "clientSecret"):
            entry = lambda **ref: {STORE: {f"demo/{key}": {"match": {"remoteRef": ref}}}}
            for known in ({}, {STORE: {}}, entry(remoteKey="demo"), entry(remoteKey="other", property=key),
                          {"ClusterSecretStore/other": entry(remoteKey="demo", property=key)[STORE]}):
                w = self.retired()
                w.push(key)["status"]["syncedPushSecrets"] = known
                w.run(HOUR)
                self.assertCanBeRepaired(w)

    def test_retired_app_that_is_gone_in_entra_already(self):
        w = self.retired(broken={"application", "principal"})
        self.assertEqual(w.status["retire"], "ready")

    def test_retired_app_that_was_never_made(self):
        w = self.world()
        w.entra_up = False
        w.run(HOUR)
        w.composite["metadata"] |= RETIRE
        # The last attempt may still be running: the provider gives up after an hour.
        w.run(HOUR)
        self.assertEqual(w.application()["spec"]["managementPolicies"], ["Observe", "Delete"])
        self.assertFalse(w.kinds("PushSecret"))
        self.assertEqual(w.status["retire"], "waiting")
        self.assertIn("never got an ID", w.status["problem"])
        w.run(HOUR)
        self.assertEqual(w.status["retire"], "ready")
        w.application()["metadata"]["annotations"][PENDING] = "no time"
        w.step()
        self.assertEqual(w.status["retire"], "waiting")
        # What if it did work out in the end? Then its ID must be recorded first.
        w.application()["status"]["atProvider"] = {"id": str(uuid.uuid4())}
        w.step()
        self.assertEqual(w.status["retire"], "waiting")
        w.step()
        self.assertEqual(w.status["retire"], "ready")

    def test_app_that_is_marked_from_the_start(self):
        """Nothing is made for it, also when its group would stop a new app."""
        for settings in (SETTINGS, SETTINGS | {"access-groups": ""}):
            w = self.world(app() | {"metadata": app()["metadata"] | RETIRE}, settings=settings)
            w.run(HOUR)
            self.assertNotIn("atProvider", w.application()["status"])
            self.assertEqual((w.status["retire"], "ID" in w.status["problem"]), ("ready", False))
        # Without the mark it is a new app like any other: first its group must be listed.
        del w.composite["metadata"]["annotations"]
        w.run(HOUR)
        self.assertNotIn("atProvider", w.application()["status"])
        self.assertEqual((w.status["retire"], w.item), ("", None))
        self.assertIn("not listed", w.status["problem"])
        w.settings = SETTINGS
        w.run(HOUR)
        self.assertAllReady(w)

    def test_app_is_made_only_once(self):
        w = self.world()
        w.step()
        policies = lambda: [
            o["spec"]["managementPolicies"]
            for o in (w.observed["application"][0], w.observed["principal"][0])
        ]
        self.assertEqual(policies(), [["Observe", "Create", "Update"]] * 2)
        w.step()
        self.assertEqual(policies(), [["Observe", "Update"]] * 2)
        # Also when Entra no longer knows them and the provider drops the ID.
        for name in ("application", "principal"):
            w.observed[name][0]["status"] = {"atProvider": {"clientId": "gone"}}
        w.step()
        self.assertEqual(policies(), [["Observe", "Update"]] * 2)
        self.assertIn("restore both", w.status["problem"])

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
        plain.step(), plain.step(), plain.step()
        for bad in ('x"\n---\napiVersion: v1\nkind: Secret\nmetadata:\n  name: evil\n', "{{ fail }}", "x: y #", "'"):
            w = self.world(app(
                displayName=bad, homepage=bad, redirectURIs=[bad],
                roles=[{"value": "A", "displayName": bad, "description": bad}],
                access=[{"name": "a", "groupId": GROUP, "role": "A"}],
                credential={"item": bad, "clientIdField": bad, "clientSecretField": bad, "rotation": 0},
            ))
            self.assertIsNone(w.step())
            self.assertIsNone(w.step())
            self.assertIsNone(w.step())
            count = lambda world: sorted(o["kind"] for o, _ in world.observed.values())
            self.assertEqual(count(w), count(plain))
            self.assertEqual(w.kinds("Application")["application"]["spec"]["forProvider"]["displayName"], bad)
            self.assertEqual(w.push()["spec"]["data"][0]["match"]["remoteRef"]["remoteKey"], bad)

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
        for _ in range(365 * 2):
            w.run(12 * HOUR, every=12 * HOUR)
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
        w.until(lambda: len(w.entra) > 1)
        created = w.now
        self.assertEqual(created, boundary)
        self.assertEqual(w.item, first)
        w.until(lambda: w.item != first)
        self.assertGreaterEqual(w.now - created, HOUR)
        self.assertLessEqual(w.now - created, HOUR + 10 * MINUTE)
        switched = w.now
        w.run(7 * DAY - HOUR, every=HOUR)
        w.until(lambda: first not in w.entra)
        self.assertGreaterEqual(w.now - switched, 7 * DAY)
        self.assertLessEqual(w.now - switched, 7 * DAY + 10 * MINUTE)

    def test_forced_renewal(self):
        w = self.world()
        w.run(DAY)
        leaked = w.item
        raised = w.now
        w.composite["spec"]["credential"]["rotation"] = 1
        w.until(lambda: w.item != leaked, every=MINUTE)
        self.assertGreaterEqual(w.now - raised, 10 * MINUTE)
        self.assertLessEqual(w.now - raised, 15 * MINUTE)
        w.until(lambda: leaked not in w.entra)
        self.assertLessEqual(w.now - raised, 2 * HOUR + 20 * MINUTE)
        w.run(60 * DAY, every=6 * HOUR)

    def forced_renewal_around_the_end_of_a_period(self, hour):
        """Two renewals at the same time, in every order."""
        for offset in range(hour * HOUR, (hour + 1) * HOUR, 10 * MINUTE):
            w = self.world()
            w.now = next_period(START) - 4 * HOUR
            w.run(4 * HOUR + offset, every=10 * MINUTE)
            w.composite["spec"]["credential"]["rotation"] = 1
            w.run(8 * HOUR, every=10 * MINUTE)
            w.run(8 * DAY, every=HOUR)
            self.assertEqual(len(w.entra), 1)
            self.assertEqual(len(w.copies()), 1)

    def test_entra_down_for_a_renewal(self):
        """One missed renewal: the current secret carries on and the next period fixes it."""
        w = self.world()
        w.run(DAY)
        w.entra_up = False
        w.run(50 * DAY, every=6 * HOUR)
        self.assertIn(fnv1.READY_FALSE, w.ready.values())
        w.entra_up = True
        w.run(60 * DAY, every=6 * HOUR)
        self.assertEqual(len(w.entra), 1)

    def test_value_lost_on_the_way(self):
        """Entra made the secret, but the value did not reach the cluster."""
        w = self.world()
        w.run(DAY)
        first = w.item
        w.value_arrives = False
        w.run(31 * DAY, every=6 * HOUR)
        self.assertEqual(w.item, first)
        self.assertNotReady(w, "password-")
        w.value_arrives = True
        w.run(45 * DAY, every=6 * HOUR)
        self.assertNotEqual(w.item, first)
        w.run(20 * DAY, every=6 * HOUR)
        self.assertLessEqual(len(w.entra), 2)

    def test_first_value_lost(self):
        w = self.world()
        w.value_arrives = False
        w.run(HOUR)
        self.assertIsNone(w.item)
        self.assertIn("Raise credential.rotation", w.status["problem"])
        w.value_arrives = True
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(HOUR)
        self.assertEqual(w.status["problem"], "")
        self.assertIsNotNone(w.item)

    def test_onepassword_down_for_two_months(self):
        """Nothing is deleted in Entra while 1Password has not taken the new one."""
        w = self.world()
        w.run(DAY)
        first, current = w.item, w.status["credential"]["current"]
        w.onepassword_up = False
        w.run(59 * DAY, every=6 * HOUR)
        self.assertEqual(w.item, first)
        self.assertIn(first, w.entra)
        self.assertEqual(w.status["credential"]["current"], current)
        self.assertGreater(w.status["credential"]["pending"]["name"], current)
        self.assertNotReady(w, "item-")
        w.onepassword_up = True
        w.run(2 * HOUR)
        self.assertNotEqual(w.item, first)
        self.assertIn(first, w.entra)
        w.run(30 * DAY, every=6 * HOUR)
        self.assertLessEqual(len(w.entra), 2)
        self.assertAllReady(w)

    def test_all_secrets_expired(self):
        """After a very long failure the first new secret is used at once."""
        w = self.world()
        w.run(DAY)
        w.entra_up = False
        w.check = lambda: None
        w.run(100 * DAY, every=12 * HOUR)
        w.entra_up = True
        w.run(10 * MINUTE, every=MINUTE)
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
        w.run(10 * MINUTE, every=MINUTE)
        self.assertIn(w.item, w.entra)

    def test_pushes_only_when_something_changed(self):
        """A push writes the whole item, so not more often than needed."""
        w = self.world()
        w.run(DAY)
        generations = lambda: [w.push(key)["metadata"]["generation"] for key in ("clientId", "clientSecret")]
        before = generations()
        w.run(7 * DAY, every=HOUR)
        self.assertEqual(generations(), before)
        w.run(31 * DAY)
        self.assertEqual(generations(), [n + 1 for n in before])

    def test_client_id_goes_with_the_client_secret(self):
        """The item may belong to another app registration until then, and both must fit."""
        w = self.world()
        while not w.item:
            self.assertIsNone(w.client_id)
            w.run(MINUTE, every=MINUTE)
        self.assertEqual(w.client_id, w.application()["status"]["atProvider"]["clientId"])
        w.run(HOUR)
        self.assertAllReady(w)

    def test_client_id_stays_when_the_rest_is_lost(self):
        w = self.world()
        w.run(DAY)
        before, (name,) = w.push("clientId")["spec"], w.kinds("Password")
        w.composite["spec"]["credential"]["rotation"] = 1
        w.lose("clientSecret", "Secret")
        w.observed[name][1].clear()
        w.application()["status"]["atProvider"].pop("clientId")
        w.step()
        self.assertEqual(w.push("clientId")["spec"], before)

    def test_not_ready_without_the_client_id(self):
        w = self.world()
        w.until(lambda: w.item, every=MINUTE)
        w.push("clientId")["status"] = {"conditions": [condition("False")]}
        w.external_secrets_up = False
        w.step(), w.step()
        self.assertNotReady(w, w.push("clientId")["metadata"]["name"])

    def test_a_new_rotation_fills_both_fields_again(self):
        """Somebody emptied or deleted the item. This is the way out that the files promise."""
        w = self.world()
        w.run(DAY)
        w.item = w.client_id = None
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(HOUR)
        self.assertTrue(w.item and w.client_id)
        self.assertAllReady(w)

    def test_one_of_the_two_fields_is_not_enough(self):
        for key in ("clientId", "clientSecret"):
            w = self.world()
            w.refused = {key}
            w.run(HOUR)
            self.assertEqual((w.item is None, w.client_id is None), (key == "clientSecret", key == "clientId"))
            self.assertEqual(w.status["credential"]["deliveries"], [])
            self.assertNotReady(w, w.push(key)["metadata"]["name"])
            w.composite["metadata"] |= RETIRE
            w.run(HOUR)
            self.assertEqual(w.status["retire"], "waiting")
            del w.composite["metadata"]["annotations"]
            w.refused = set()
            w.run(HOUR)
            self.assertAllReady(w)
            # And in a renewal the old client secret stays in Entra until both are there.
            w.now = next_period(w.now)
            old, w.refused = set(w.entra), {key}
            w.run(20 * DAY, every=HOUR)
            self.assertLessEqual(old, set(w.entra))
            w.refused = set()
            w.run(8 * DAY, every=HOUR)
            self.assertFalse(old & set(w.entra))
            self.assertAllReady(w)

    def test_old_secret_stays_when_nobody_knows_when_the_new_one_was_taken(self):
        """Its seven days or two hours count from the moment that both fields are there."""
        for key in ("clientId", "clientSecret"):
            w = self.world()
            w.run(DAY)
            leaked, w.refused = w.item, {key}
            w.composite["spec"]["credential"]["rotation"] = 1
            w.run(4 * HOUR)
            w.refused = set()
            w.external_secrets()
            times = {k: w.push(k)["status"].pop("refreshTime") for k in ("clientId", "clientSecret")}
            w.push("clientId" if key == "clientSecret" else "clientSecret")["status"]["refreshTime"] = times[
                "clientId" if key == "clientSecret" else "clientSecret"]
            w.run(3 * HOUR)
            self.assertIn(leaked, w.entra)
            self.assertNotReady(w, w.push(key)["metadata"]["name"])
            w.push(key)["status"]["refreshTime"] = times[key]
            w.run(HOUR)
            self.assertNotIn(leaked, w.entra)
            self.assertAllReady(w)

    def test_client_id_and_its_source_lost(self):
        """Nobody can tell which client ID is there, so only a new rotation helps."""
        w = self.world()
        w.run(DAY)
        w.lose("clientId", "Secret")
        w.observed[next(iter(w.kinds("Password")))][1].clear()
        w.run(HOUR)
        self.assertNotEqual(w.ready[""], fnv1.READY_TRUE)
        self.assertIn("Raise credential.rotation", w.status["problem"])
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(HOUR)
        self.assertEqual(w.status["problem"], "")
        self.assertAllReady(w)

    def test_an_item_belongs_to_one_app(self):
        """Two apps with one item ask for the same object, and only one can own it."""
        names = []
        for name, item in (("demo", "Shared item"), ("second", "shared item"), ("third", "another")):
            composite = app(credential=app()["spec"]["credential"] | {"item": item})
            composite["metadata"]["name"] = name
            w = self.world(composite)
            w.run(HOUR)
            names.append(set(w.kinds("PushSecret")))
        self.assertEqual(names[0], names[1])
        self.assertFalse(names[0] & names[2])

    # When something is not right: never back to an older secret, never drop the
    # last one that works, and say so.

    def replaced_after_a_leak(self):
        """An app whose leaked secret was replaced half an hour ago."""
        w = self.world()
        w.run(DAY)
        leaked = w.item
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(30 * MINUTE, every=5 * MINUTE)
        self.assertNotEqual(w.item, leaked)
        self.assertEqual(len(w.entra), 2)
        return w, leaked

    def test_leaked_secret_does_not_come_back(self):
        def no_push(w):
            w.lose("PushSecret")

        def no_push_for_the_id(w):
            w.lose("clientId")

        def no_push_for_the_secret(w):
            w.lose("clientSecret")

        def no_value(w):
            w.observed[max(w.kinds("Password"))][1].clear()

        def no_client_id(w):
            w.application()["status"]["atProvider"].pop("clientId")

        def no_status(w):
            w.composite.pop("status")

        for lose in (no_push, no_push_for_the_id, no_push_for_the_secret, no_value, no_client_id, no_status):
            with self.subTest(lose.__name__):
                w, leaked = self.replaced_after_a_leak()
                new = w.item
                lose(w)
                w.run(DAY, every=5 * MINUTE)
                self.assertEqual(w.item, new)
                self.assertNotIn(leaked, [key for _, key in w.seen[1:]])
                self.assertIn(new, w.push()["spec"]["selector"]["secret"]["name"])
                self.assertEqual(len(w.copies()), 1)

    def test_leaked_secret_does_not_come_back_before_the_status_knows(self):
        """1Password took the new one a moment ago; the app's status does not say so yet."""

        def lose(w, *kinds):
            new = max(w.kinds("Password"))
            if "push" in kinds:
                w.lose("PushSecret")
            if "value" in kinds:
                w.observed[new][1].clear()
            if "copy" in kinds:
                w.lose("Secret")

        for kinds in (["push"], ["push", "value"], ["value", "copy"], ["push", "value", "copy"]):
            with self.subTest("+".join(kinds)):
                w = self.world()
                w.run(DAY)
                leaked = w.item
                w.composite["spec"]["credential"]["rotation"] = 1
                w.until(lambda: w.item != leaked, every=MINUTE)
                new = w.item
                self.assertNotEqual(w.status["credential"]["current"], w.status["credential"]["pending"]["name"])
                lose(w, *kinds)
                w.run(DAY, every=5 * MINUTE)
                self.assertEqual(w.item, new)
                self.assertEqual([key for _, key in w.seen], [leaked])
                if len(kinds) < 3:
                    self.assertEqual(w.ready[""], fnv1.READY_TRUE)
                    continue
                # Nothing is left of the new one here. Only a person can help.
                self.assertNotEqual(w.ready[""], fnv1.READY_TRUE)
                self.assertIn("Raise credential.rotation", w.status["problem"])
                w.composite["spec"]["credential"]["rotation"] = 2
                w.run(3 * HOUR)
                self.assertNotIn(leaked, w.entra)
                self.assertAllReady(w)

    def test_secret_made_again_without_its_value(self):
        """1Password has one that Entra no longer knows. The name is the same, the key ID is not."""
        w = self.world()
        w.run(DAY)
        (name,) = w.kinds("Password")
        dead = w.entra.pop(w.item) and w.item
        w.item = None
        w.observed[name][0]["status"] = {}
        w.observed[name][1].clear()
        w.value_arrives = False
        w.run(HOUR)
        self.assertNotEqual(w.ready[""], fnv1.READY_TRUE)
        self.assertIn("Raise credential.rotation", w.status["problem"])
        w.value_arrives = True
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(HOUR)
        self.assertIn(w.item, w.entra)
        self.assertNotEqual(w.item, dead)
        self.assertEqual(w.status["problem"], "")
        self.assertAllReady(w)

    def test_secret_made_again_is_used_once_entra_has_it(self):
        w = self.world()
        w.run(DAY)
        (name,) = w.kinds("Password")
        w.entra.pop(w.item)
        w.item = None
        w.observed[name][0]["status"] = {}
        w.observed[name][1].clear()
        w.broken.add(name)
        w.run(HOUR)
        self.assertIsNone(w.item)
        w.broken.clear()
        w.run(10 * MINUTE, every=MINUTE)
        self.assertIn(w.item, w.entra)

    def made_again(self, copy):
        """An app whose client secret was deleted in Entra. The provider has just made a new one."""
        w = self.world()
        w.onepassword_up = not copy.startswith("not in 1Password yet")
        w.run(DAY)
        w.makes_again = False
        if copy.endswith("lost"):
            w.lose("Secret")
        if copy == "there, but not the status":
            w.composite.pop("status")
        (name,) = w.kinds("Password")
        w.entra.clear()
        w.item, w.onepassword_up = None, True
        new = str(uuid.uuid4())
        w.entra[new] = {"from": w.now, "until": w.now + 60 * DAY}
        identity = {"id": str(uuid.uuid4()), "keyId": new, "startDate": stamp(w.now)}
        return w, new, w.observed[name][0]["status"]["atProvider"], identity, w.observed[name][1]

    def assertUsesTheNewOne(self, w, new):
        w.run(HOUR, every=5 * MINUTE)
        self.assertEqual(w.item, new)
        self.assertEqual(w.status["problem"], "")
        self.assertAllReady(w)
        w.run(40 * DAY, every=6 * HOUR)

    def new_key_id_arrives_before_the_new_value(self, copy):
        """Key ID and value are in two objects, so they may not reach the template together."""
        w, new, at, identity, details = self.made_again(copy)
        at |= identity
        w.onepassword_up = not copy.startswith("not in 1Password yet")
        w.run(10 * MINUTE, every=MINUTE)
        self.assertIsNone(w.item)  # the old value under the new key ID would be wrong
        self.assertNotIn(new, w.push()["spec"]["selector"]["secret"]["name"])
        details["attribute.value"] = f"value of {new}".encode()
        w.onepassword_up = True
        self.assertUsesTheNewOne(w, new)

    def test_new_key_id_arrives_before_the_new_value(self):
        self.new_key_id_arrives_before_the_new_value(copy="there")

    def test_new_key_id_arrives_before_the_new_value_and_the_copy_is_lost(self):
        self.new_key_id_arrives_before_the_new_value(copy="lost")

    def test_new_key_id_arrives_before_the_new_value_and_1password_is_down(self):
        self.new_key_id_arrives_before_the_new_value(copy="not in 1Password yet")

    def test_new_key_id_arrives_before_the_new_value_with_1password_down_and_the_copy_lost(self):
        self.new_key_id_arrives_before_the_new_value(copy="not in 1Password yet, and lost")

    def test_copy_gone_when_1password_takes_it(self):
        """What was asked of 1Password still says which value belongs to the old key ID."""
        w = self.world()
        w.onepassword_up = False
        w.run(DAY)
        old = w.status["credential"]["pending"]
        self.assertNotEqual(old["fingerprint"], "")
        w.onepassword_up = True
        w.external_secrets()
        w.lose("Secret")
        w.run(5 * MINUTE)
        (delivery,) = w.status["credential"]["deliveries"]
        self.assertEqual({k: delivery[k] for k in old}, old)
        self.assertEqual(w.status["credential"]["pending"], dict.fromkeys(old, ""))

    def test_new_key_id_arrives_before_the_new_value_and_the_status_is_lost(self):
        self.new_key_id_arrives_before_the_new_value(copy="there, but not the status")

    def new_value_arrives_before_the_new_key_id(self, copy):
        w, new, at, identity, details = self.made_again(copy)
        before = [(o["immutable"], o["data"]) for o in w.copies().values()]
        self.assertEqual([fixed for fixed, _ in before], [True] * len(before))
        details["attribute.value"] = f"value of {new}".encode()
        w.run(10 * MINUTE, every=MINUTE)
        self.assertEqual([(o["immutable"], o["data"]) for o in w.copies().values()], before)
        at |= identity
        self.assertUsesTheNewOne(w, new)

    def test_new_value_arrives_before_the_new_key_id(self):
        self.new_value_arrives_before_the_new_key_id(copy="there")

    def test_new_value_arrives_before_the_new_key_id_and_the_copy_is_lost(self):
        self.new_value_arrives_before_the_new_key_id(copy="lost")

    def test_new_secret_deleted_while_the_provider_is_down(self):
        """What the provider said before it stopped is no reason to use the new one."""
        for rotation in (0, 1):
            with self.subTest(rotation=rotation):
                w = self.world()
                w.run(DAY)
                first = w.item
                if rotation:
                    w.composite["spec"]["credential"]["rotation"] = 1
                else:
                    w.now = next_period(w.now)
                w.run(5 * MINUTE, every=MINUTE)
                (new,) = w.entra.keys() - {first}
                w.provider_up = False
                w.entra.pop(new)
                w.run(20 * DAY, every=HOUR)
                self.assertEqual(w.item, first)
                w.provider_up = True
                w.run(2 * HOUR, every=5 * MINUTE)
                self.assertNotIn(w.item, (first, new))
                self.assertAllReady(w)

    def test_renewal_just_before_the_old_one_expires(self):
        """Entra was away for weeks. Apps still need their time to read the new one."""
        w = self.world()
        w.run(DAY)
        first = w.item
        w.entra_up = False
        w.run(w.entra[first]["until"] - DAY - w.now, every=6 * HOUR)
        w.run(w.entra[first]["until"] - 90 * MINUTE - w.now, every=5 * MINUTE)
        self.assertEqual(w.item, first)
        w.entra_up = True
        w.run(3 * HOUR, every=5 * MINUTE)
        self.assertNotEqual(w.item, first)

    def test_bookkeeping_lost_after_a_normal_renewal(self):
        """Both have the same rotation. What is left is the copy of the newer one."""
        w = self.world()
        w.run(DAY)
        first = w.item
        w.now = next_period(w.now)
        w.until(lambda: w.item != first)
        new = w.item
        w.run(HOUR)
        w.composite.pop("status")
        w.lose("PushSecret")
        w.observed[max(w.kinds("Password"))][1].clear()
        w.run(DAY, every=5 * MINUTE)
        self.assertEqual(w.item, new)
        self.assertEqual([key for _, key in w.seen], [first])

    def test_new_secret_lost_in_a_normal_renewal(self):
        """1Password took it a moment ago, and nothing is left of it here. The one before is still good."""
        w = self.world()
        w.run(DAY)
        old = w.item
        w.now = next_period(w.now)
        w.until(lambda: w.item != old, every=MINUTE)
        w.observed[max(w.kinds("Password"))][1].clear()
        w.lose("PushSecret", "Secret")
        w.run(DAY, every=5 * MINUTE)
        self.assertEqual((w.item, w.status["problem"]), (old, ""))
        w.now = next_period(w.now)
        w.run(DAY)
        self.assertNotEqual(w.item, old)
        self.assertAllReady(w)

    def old_status_restored_after_a_leak(self, lost):
        """From a backup, for example. Other things are gone too."""
        w = self.world()
        w.run(DAY)
        leaked, status = w.item, w.composite["status"]
        w.composite["spec"]["credential"]["rotation"] = 1
        w.until(lambda: w.item != leaked, every=MINUTE)
        new = w.item
        w.composite["status"] = status
        if "value" in lost:
            w.observed[max(w.kinds("Password"))][1].clear()
        w.lose(*(kind for kind in lost if kind != "value"))
        w.run(DAY, every=5 * MINUTE)
        self.assertEqual(w.item, new)
        self.assertEqual([key for _, key in w.seen], [leaked])

    def test_old_status_restored_after_a_leak(self):
        self.old_status_restored_after_a_leak(["PushSecret", "value"])

    def test_old_status_restored_after_a_leak_without_the_copy(self):
        self.old_status_restored_after_a_leak(["PushSecret", "value", "Secret"])

    def test_pushsecret_lost_just_after_the_rotation_was_raised(self):
        """1Password keeps the old one until the new one is ready. Nobody writes the old one again."""
        for lost in (["PushSecret"], ["PushSecret", "Secret"], ["clientSecret"], ["clientSecret", "Secret"]):
            with self.subTest("+".join(lost)):
                w = self.world()
                w.run(DAY)
                leaked = w.item
                w.composite["spec"]["credential"]["rotation"] = 1
                w.run(2 * MINUTE, every=MINUTE)
                w.lose(*lost)
                w.run(MINUTE, every=MINUTE)
                self.assertEqual(len(w.kinds("PushSecret")), "clientSecret" in lost)
                self.assertEqual((w.item, w.status["problem"]), (leaked, ""))
                w.run(20 * MINUTE, every=MINUTE)
                self.assertNotEqual(w.item, leaked)
                self.assertEqual([key for _, key in w.seen], [leaked])
                self.assertAllReady(w)

    def test_new_period_while_1password_still_has_to_take_the_replacement(self):
        """1Password still holds the leaked one, so the newest waits no longer than after a leak."""
        w = self.world()
        w.run(DAY)
        w.now = next_period(w.now) - 30 * MINUTE
        w.onepassword_up = False
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(25 * MINUTE, every=MINUTE)
        first = w.status["credential"]["pending"]["name"]
        self.assertIn("-0001", first)
        w.run(20 * MINUTE, every=MINUTE)
        self.assertGreater(w.status["credential"]["pending"]["name"], first)

    def test_replacement_lost_while_1password_still_has_to_take_it(self):
        """The PushSecret asks for something that nobody can make again. Only a person can help."""
        w = self.world()
        w.run(DAY)
        leaked = w.item
        w.onepassword_up = False
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(HOUR, every=5 * MINUTE)
        w.lose("Secret")
        w.observed[max(w.kinds("Password"))][1].clear()
        w.onepassword_up = True
        w.run(HOUR, every=5 * MINUTE)
        self.assertEqual(w.item, leaked)
        self.assertIn("Raise credential.rotation", w.status["problem"])
        self.assertNotEqual(w.ready[""], fnv1.READY_TRUE)
        w.composite["spec"]["credential"]["rotation"] = 2
        w.run(3 * HOUR, every=5 * MINUTE)
        self.assertNotIn(leaked, w.entra)
        self.assertAllReady(w)

    def test_leaked_secret_does_not_come_back_when_everything_is_lost(self):
        """The status, the PushSecret and the value are gone. Only the file says that one leaked."""
        w, leaked = self.replaced_after_a_leak()
        new = w.item
        w.composite.pop("status")
        w.observed[max(w.kinds("Password"))][1].clear()
        w.lose("PushSecret", "Secret")
        w.run(DAY, every=5 * MINUTE)
        self.assertEqual(w.item, new)
        self.assertEqual([key for _, key in w.seen], [leaked])
        self.assertIn("Raise credential.rotation", w.status["problem"])
        w.composite["spec"]["credential"]["rotation"] = 2
        w.run(3 * HOUR)
        self.assertNotIn(leaked, w.entra)
        self.assertAllReady(w)

    def replacement_lost_before_1password_took_it(self, value):
        """It is just as urgent as before, and nobody has to act while it waits its ten minutes."""
        w = self.world()
        w.run(DAY)
        leaked = w.item
        w.run(next_period(w.now) - 6 * HOUR - w.now, every=5 * HOUR)
        w.run(next_period(w.now) - 40 * MINUTE - w.now, every=5 * MINUTE)
        w.onepassword_up = False
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(15 * MINUTE, every=MINUTE)
        self.assertIn("-0001", w.status["credential"]["pending"]["name"])
        made, last = w.now, max(w.kinds("Password"))
        w.lose("PushSecret", "Secret")
        w.onepassword_up = True
        if value == "lost":
            w.observed[last][1].clear()
            w.until(lambda: max(w.kinds("Password")) != last, every=MINUTE)
            made = w.now
        problems = set()
        while w.item == leaked:
            w.run(MINUTE, every=MINUTE)
            problems.add(w.status["problem"])
            self.assertLessEqual(w.now - made, 15 * MINUTE)
        self.assertEqual(problems, {""})
        return w, w.now - made

    def test_replacement_lost_before_1password_took_it(self):
        """The next period brings another one."""
        _, waited = self.replacement_lost_before_1password_took_it("lost")
        self.assertGreaterEqual(waited, 10 * MINUTE)

    def test_replacement_still_there_when_its_copies_are_lost(self):
        w, waited = self.replacement_lost_before_1password_took_it("still there")
        self.assertLessEqual(waited, 2 * MINUTE)  # it had waited its ten minutes already
        self.assertIn("-0001", w.status["credential"]["pending"]["name"] or w.status["credential"]["current"])

    def test_new_secret_waits_while_the_old_one_works(self):
        """Also when the value of the old one is not here any more: 1Password has it."""
        w = self.world()
        w.run(DAY)
        old, raised = w.item, w.now
        (name,) = w.kinds("Password")
        w.observed[name][1].clear()
        w.composite["spec"]["credential"]["rotation"] = 1
        w.until(lambda: w.item != old, every=MINUTE)
        self.assertGreaterEqual(w.now - raised, 10 * MINUTE)

    def test_sign_in_secret_is_a_copy(self):
        """The value and the PushSecret are lost; the sign-in Secret still has it."""
        w = self.world()
        w.run(DAY)
        held, copy = w.item, set(w.copies())
        (name,) = w.kinds("Password")
        w.observed[name][1].clear()
        w.lose("PushSecret")
        w.run(HOUR)
        self.assertEqual(w.item, held)
        self.assertEqual(set(w.copies()), copy)
        self.assertAllReady(w)

    def test_old_secret_stays_while_the_new_one_is_in_doubt(self):
        w, leaked = self.replaced_after_a_leak()
        w.broken.add(max(w.kinds("Password")))
        w.run(DAY)
        self.assertIn(leaked, w.entra)
        self.assertNotReady(w, "password-")
        w.broken.clear()
        w.run(30 * MINUTE)
        self.assertNotIn(leaked, w.entra)
        self.assertAllReady(w)

    def test_leaked_secret_goes_on_time_when_a_period_starts(self):
        w = self.world()
        w.run(DAY)
        w.run(next_period(w.now) - 6 * HOUR - w.now, every=5 * HOUR)
        w.run(next_period(w.now) - 15 * MINUTE - w.now, every=5 * MINUTE)
        leaked, raised = w.item, w.now
        w.composite["spec"]["credential"]["rotation"] = 1
        w.until(lambda: leaked not in w.entra)
        self.assertLessEqual(w.now - raised, 2 * HOUR + 25 * MINUTE)

    def test_external_secrets_stopped(self):
        w = self.world()
        w.run(DAY)
        first, current = w.item, w.status["credential"]["current"]
        w.external_secrets_up = False
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(DAY)
        self.assertEqual(w.item, first)
        self.assertIn(first, w.entra)
        self.assertEqual(w.status["credential"]["current"], current)
        self.assertGreater(w.status["credential"]["pending"]["name"], current)
        self.assertNotReady(w, "item-")
        w.external_secrets_up = True
        w.run(30 * MINUTE)
        self.assertEqual(w.status["credential"]["pending"]["name"], "")
        self.assertAllReady(w)

    def test_app_deleted_in_entra(self):
        """A person must restore it. A new client secret would not help, so do not ask for one."""
        for gone in ("application", "principal"):
            with self.subTest(gone):
                w = self.world()
                w.run(DAY)
                before = set(w.observed)
                w.broken |= {gone, *w.kinds("Password")}
                w.observed[next(iter(w.kinds("Password")))][1].clear()
                w.composite["spec"]["enabled"] = False
                w.run(HOUR)
                self.assertIn("restore both within 30 days", w.status["problem"])
                self.assertEqual(set(w.observed), before)
                self.assertNotEqual(w.ready[""], fnv1.READY_TRUE)
                w.broken.clear()
                w.run(HOUR)
                self.assertNotIn("restore", w.status["problem"])

    def test_deleted_app_without_its_id(self):
        """Its client secrets count for nothing then, but a new one would not help."""
        w = self.world()
        w.run(DAY)
        id_ = w.application()["status"]["atProvider"].pop("id")
        w.run(HOUR)
        self.assertIn("restore both", w.status["problem"])
        self.assertNotIn("credential.rotation", w.status["problem"])
        w.application()["status"]["atProvider"]["id"] = id_
        w.run(HOUR)
        self.assertEqual(w.status["problem"], "")
        self.assertAllReady(w)

    def test_one_problem_does_not_hide_another(self):
        w = self.world()
        w.run(DAY)
        w.settings = SETTINGS | {"access-groups": "/groups/other"}
        w.broken.add("application")
        w.run(HOUR)
        self.assertIn("restore both", w.status["problem"])
        self.assertIn("access entry friends", w.status["problem"])

    def test_app_not_made_yet_is_not_called_deleted(self):
        w = self.world()
        w.entra_up = False
        w.run(HOUR)
        self.assertEqual(w.status["problem"], "")

    def test_failed_change_is_not_ready(self):
        """The provider keeps saying Ready for an object it can no longer change."""
        w = self.world()
        w.run(DAY)
        w.composite["spec"]["enabled"] = False
        w.broken.add("principal")
        w.run(30 * MINUTE)
        self.assertNotReady(w, "principal")

    def test_change_that_nobody_carried_out_is_not_ready(self):
        """The provider is not running: what it said about the version before still stands there."""
        w = self.world()
        w.run(DAY)
        w.provider_up = False
        w.composite["spec"]["enabled"] = False
        w.run(30 * MINUTE)
        self.assertNotReady(w, "principal")

    def test_app_made_again_in_entra(self):
        """Its old client secrets do not belong to the new client ID."""
        w = self.world()
        w.run(DAY)
        first, client_id = w.copies(), w.client_id
        w.application()["status"]["atProvider"] |= {
            "id": str(uuid.uuid4()),
            "clientId": "77777777-7777-7777-7777-777777777777",
        }
        w.run(HOUR)
        self.assertEqual([o["data"] for o in w.copies().values()], [o["data"] for o in first.values()])
        self.assertEqual(w.client_id, client_id)
        self.assertNotReady(w, "password-")

    def test_new_app_with_an_unlisted_group(self):
        w = self.world(settings=SETTINGS | {"access-groups": "/groups/other"})
        self.assertIn("access entry friends", w.step())
        self.assertEqual(w.observed, {})

    def test_unlisted_group_leaves_access_alone(self):
        w = self.world()
        w.run(HOUR)
        before = {n: o["spec"] for n, o in w.kinds("RoleAssignment").items()}
        self.assertTrue(before)
        w.composite["spec"]["access"][0]["groupId"] = "88888888-8888-8888-8888-888888888888"
        w.run(HOUR)
        self.assertEqual({n: o["spec"] for n, o in w.kinds("RoleAssignment").items()}, before)
        self.assertIn("access entry friends", w.status["problem"])
        self.assertIs(w.observed["principal"][0]["spec"]["forProvider"]["accountEnabled"], True)
        self.assertEqual([n for n, r in w.ready.items() if r != fnv1.READY_TRUE], [""])

    def test_group_taken_off_the_list(self):
        """Switching the app off and replacing a leaked secret still work."""
        w = self.world()
        w.run(DAY)
        before, leaked = set(w.kinds("RoleAssignment")), w.item
        w.settings = SETTINGS | {"access-groups": "/groups/other"}
        w.composite["spec"]["enabled"] = False
        w.composite["spec"]["credential"]["rotation"] = 1
        w.run(3 * HOUR)
        self.assertEqual(set(w.kinds("RoleAssignment")), before)
        self.assertIs(w.observed["principal"][0]["spec"]["forProvider"]["accountEnabled"], False)
        self.assertNotIn(leaked, w.entra)
        self.assertEqual([n for n, r in w.ready.items() if r != fnv1.READY_TRUE], [""])
        # Switching it on again has to wait: the old access is still there.
        w.composite["spec"]["enabled"] = True
        w.run(HOUR)
        self.assertIs(w.observed["principal"][0]["spec"]["forProvider"]["accountEnabled"], False)
        w.settings = SETTINGS
        w.run(HOUR)
        self.assertIs(w.observed["principal"][0]["spec"]["forProvider"]["accountEnabled"], True)
        self.assertEqual(w.status["problem"], "")
        self.assertAllReady(w)

    def test_other_name_for_the_same_access(self):
        w = self.world()
        w.run(HOUR)
        before = set(w.kinds("RoleAssignment"))
        w.composite["spec"]["access"][0]["name"] = "relatives"
        w.run(HOUR)
        self.assertEqual(set(w.kinds("RoleAssignment")), before)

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


# One test per hour, so they run next to each other.
for hour in range(-3, 3):
    name = f"test_forced_renewal_{abs(hour)}h_{'before' if hour < 0 else 'after'}_a_period_starts"
    setattr(TemplateTest, name, lambda self, hour=hour: self.forced_renewal_around_the_end_of_a_period(hour))


def run_all(names):
    def docker(*args):
        return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()

    def run(name):
        start = time.monotonic()
        out = subprocess.run([sys.executable, __file__, name], env=env, capture_output=True, text=True)
        print(f"{'ok  ' if out.returncode == 0 else 'FAIL'} {name} ({time.monotonic() - start:.0f} s)", flush=True)
        return "" if out.returncode == 0 else out.stderr or f"{name} stopped with {out.returncode}\n"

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
