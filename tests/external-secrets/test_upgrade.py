# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml==6.0.3"]
# ///
"""Upgrades External Secrets on a throwaway kind cluster, with every ExternalSecret that Flux
applies from this repository and made-up values from a stand-in for 1Password Connect.

    uv run tests/external-secrets/test_upgrade.py <old version> [<new version>]

It fails when an ExternalSecret or store is not ready on one of the two versions, when the
upgrade changes a Secret, when the new version cannot generate one afresh, or when a PushSecret
does not deliver a renewal, or leaves its field behind once it is deleted, or takes another one
along. It also fails when the new version drops an API version that the live cluster may still have
objects stored in. Needs docker, kind, helm and kubectl. The new version is the one in the
HelmRelease. Files count as they are in the Git index.
"""
import collections, concurrent.futures, hashlib, json, os, pathlib, re, subprocess, sys, tempfile, time
import yaml

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RELEASE = ROOT / "kubernetes/apps/external-secrets/external-secrets-operator/app/helmrelease.yaml"
CLUSTER = "external-secrets-upgrade"
VAULTS = {"onepassword-connect": "Automation", "onepassword-identity": "Identity-Automation",
          "onepassword-openbao": "OpenBao-Automation", "onepassword-app-credentials": "Automation"}
SERVERS = [("external-secrets", "onepassword-connect"), ("identity-system", "onepassword-connect"), ("fake", "fake")]
FAKE = "http://fake.fake.svc:8080"
# API versions that may go, like "externalsecrets.external-secrets.io v1beta1", because nothing in the
# live cluster needs them any more. That takes two things, and this fresh cluster shows neither:
# 1. Every object is stored in another version, and status.storedVersions of the CRD says so.
#    Otherwise Kubernetes refuses the new CRD. A StorageVersionMigration does this.
# 2. metadata.managedFields of no object names them. Otherwise Kubernetes refuses what Flux applies
#    to that object. The first step does not change that, MigrateAPIVersion of Flux does.
MIGRATED = set()
TMP = pathlib.Path(tempfile.mkdtemp())


def run(*cmd, stdin=None, check=True):
    done = subprocess.run([str(c) for c in cmd], input=stdin, capture_output=True, text=True)
    if check and done.returncode:
        sys.exit(f"{' '.join(map(str, cmd))[:200]}\n{done.stdout[-2000:]}{done.stderr[-3000:]}")
    return done.stdout


def kubectl(*args, **kw):
    return run("kubectl", "--kubeconfig", TMP / "kubeconfig", *args, **kw)


def refused(objects):
    """Applies the objects. Returns what went wrong, or nothing."""
    done = subprocess.run(["kubectl", "--kubeconfig", TMP / "kubeconfig", "apply", "--server-side", "--force-conflicts", "-f", "-"],
                          input=yaml.safe_dump_all(objects), capture_output=True, text=True)
    return done.stderr.splitlines() if done.returncode else []


def apply(objects):
    if wrong := refused(objects):
        sys.exit("\n".join(wrong))


def get(kinds):
    return json.loads(kubectl("get", kinds, "-A", "-o", "json"))["items"]


def name(obj):
    return f"{obj['metadata'].get('namespace', '')}/{obj['metadata']['name']}"


def until(what, check, seconds=90):
    """Waits until check() finds nothing wrong any more."""
    end = time.monotonic() + seconds
    while wrong := check():
        if time.monotonic() > end:
            sys.exit(f"{what}, not after {seconds} seconds:\n" + "\n".join(wrong))
        time.sleep(3)
    print("ok  ", what, flush=True)


def render():
    """Everything Flux applies, rendered as in the Flux Local workflow."""
    version = re.search(r'FLATE_VERSION: "(.+)"', (ROOT / ".github/workflows/flux-local.yaml").read_text())[1]
    run("git", "-C", ROOT, "checkout-index", "--all", f"--prefix={TMP}/repo/")
    run("git", "init", "-q", TMP / "repo")  # flate looks for the top of a repository
    return json.loads(run(
        "docker", "run", "--rm", "-u", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--pids-limit", "512", "--memory", "6g", "--tmpfs", "/tmp:exec,mode=1777",
        "-v", f"{TMP}/repo:/github/workspace:ro", "-w", "/github/workspace", f"ghcr.io/home-operations/flate:{version}",
        "build", "all", "-o", "json", "--path", "kubernetes/flux/cluster", "--no-progress", "--supply", "tests/flate/supply.yaml",
        "--allow-missing-kinds", "Secret,CustomResourceDefinition", "--skip-kinds", "Secret"))


def account(obj):
    """(namespace, name) of the service account that a store or generator uses, or None."""
    provider = obj["spec"].get("provider", {})
    auth = (provider.get("vault") or (provider if "auth" in provider else provider.get("kubernetes", {}))).get("auth", {})
    ref = auth.get("serviceAccount") or auth.get("kubernetes", {}).get("serviceAccountRef")
    return ref and (ref.get("namespace", obj["metadata"].get("namespace")), ref["name"])


def from_repository():
    """(stores, generators and ExternalSecrets that ask the stand-in, the rights of their service accounts)"""
    rendered = render()
    found = [obj for obj in rendered if obj["apiVersion"].split("/")[0] in ("external-secrets.io", "generators.external-secrets.io")]
    for obj in found:
        provider = obj["spec"].get("provider", {})
        if obj["kind"] == "Webhook":
            obj["spec"]["url"] = FAKE + "/token"
        elif "webhook" in provider:
            provider["webhook"]["url"] = FAKE + "/metadata"
        elif obj["kind"] == "VaultDynamicSecret":
            provider["server"] = FAKE
            provider.pop("caProvider", None)
    accounts = {account(obj) for obj in found}
    bindings = [obj for obj in rendered if obj["kind"] in ("RoleBinding", "ClusterRoleBinding")
                and any((sub.get("namespace"), sub["name"]) in accounts for sub in obj.get("subjects") or [])]
    roles = {(ref["kind"], ref["name"], obj["metadata"]["namespace"] if ref["kind"] == "Role" else None)
             for obj in bindings for ref in [obj["roleRef"]]}
    return found, bindings + [obj for obj in rendered if (obj["kind"], obj["metadata"]["name"], obj["metadata"].get("namespace")) in roles]


def made_up_vaults(objects):
    fields = collections.defaultdict(set)
    for obj in objects:
        vault = VAULTS.get((obj["spec"].get("secretStoreRef") or {}).get("name")) if obj["kind"] == "ExternalSecret" else None
        if not vault:
            continue
        for ref in (entry["remoteRef"] for entry in obj["spec"].get("data", [])):
            fields[vault, ref["key"]].add(ref.get("property", "password"))
        for entry in obj["spec"].get("dataFrom", []):
            if "extract" in entry:
                fields[vault, entry["extract"]["key"]].add("token")
    special = yaml.safe_load((HERE / "values.yaml").read_text())
    some = lambda *parts: hashlib.sha256("/".join(parts).encode()).hexdigest()[:40]
    uuid = lambda *parts: some(*parts)[:26]  # the length tells Connect's clients that it is not a name
    vaults = {vault: {"id": uuid(vault), "name": vault, "items": []} for vault in VAULTS.values()}
    for (vault, title), labels in fields.items():
        vaults[vault]["items"].append({
            "id": uuid(vault, title), "title": title, "version": 1, "vault": {"id": uuid(vault)}, "category": "LOGIN",
            "fields": [{"id": uuid(title, label), "label": label, "type": "CONCEALED",
                        "value": special.get(f"{title}/{label}", some(title, label))} for label in sorted(labels)]})
    # A PushSecret makes the item when it is not there, or adds its field to one that is.
    vaults["Automation"]["items"].append({
        "id": uuid("after-the-upgrade"), "title": "after-the-upgrade", "version": 1, "vault": {"id": uuid("Automation")}, "category": "LOGIN",
        "fields": [{"id": uuid("other"), "label": "other", "type": "CONCEALED", "value": "stays"}]})
    return list(vaults.values())


def prepare(objects, rights):
    """Everything the ExternalSecrets need: namespaces, stand-in servers, tokens and accounts."""
    spaces = {obj["metadata"].get("namespace") for obj in objects + rights} - {None} | {ns for ns, _ in SERVERS} | {"identity-apps", "database"}
    apply([{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}} for ns in sorted(spaces)])
    source = {"connect.py": (HERE / "connect.py").read_text(), "vaults.json": json.dumps(made_up_vaults(objects))}
    more = []
    for ns, server in SERVERS:
        pod = {"terminationGracePeriodSeconds": 0, "volumes": [{"name": "src", "configMap": {"name": "stand-in"}}],
               "containers": [{"name": "server", "image": "docker.io/library/python:3.14-alpine",
                               "command": ["python", "-I", "/src/connect.py"], "readinessProbe": {"tcpSocket": {"port": 8080}},
                               "volumeMounts": [{"name": "src", "mountPath": "/src"}]}]}
        more += [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "stand-in", "namespace": ns}, "data": source},
                 {"apiVersion": "v1", "kind": "Service", "metadata": {"name": server, "namespace": ns},
                  "spec": {"selector": {"app": server}, "ports": [{"port": 8080}]}},
                 {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": server, "namespace": ns},
                  "spec": {"selector": {"matchLabels": {"app": server}},
                           "template": {"metadata": {"labels": {"app": server}}, "spec": pod}}}]
    for obj in objects:
        provider = obj["spec"].get("provider", {})
        token = provider.get("onepassword", {}).get("auth", {}).get("secretRef", {}).get("connectTokenSecretRef")
        if token and not any(o["kind"] == "ExternalSecret" and o["spec"]["target"]["name"] == token["name"]
                             and o["metadata"]["namespace"] == token["namespace"] for o in objects):
            more.append({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": token["name"], "namespace": token["namespace"]},
                         "stringData": {token["key"]: "token"}})
        if user := account(obj):
            more.append({"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"namespace": user[0], "name": user[1]}})
    more.append({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "postgres-ca", "namespace": "database"},
                 "stringData": {"ca.crt": "made up"}})
    apply(more + rights)


def install(version):
    values = yaml.safe_load(RELEASE.read_text())["spec"]["values"] | {"serviceMonitor": {"enabled": False}}
    run("helm", "upgrade", "--install", "external-secrets", "external-secrets", "--repo", "https://charts.external-secrets.io",
        "--version", version, "--kubeconfig", TMP / "kubeconfig", "-n", "external-secrets", "-f", "-", "--wait", "--timeout", "300s",
        stdin=yaml.safe_dump(values))
    print("ok   installed", version, flush=True)


def not_ready():
    wrong, again = [], []
    for obj in get("clustersecretstore,secretstore,externalsecret,pushsecret"):
        ready = next((c for c in obj.get("status", {}).get("conditions", []) if c["type"] == "Ready"), {})
        if ready.get("status") != "True":
            wrong.append(f"{obj['kind']} {name(obj)}: {ready.get('message', 'no status')}")
            again.append(obj)
    refresh(again)  # one may wait for the Secret of another
    return wrong


def refresh(objects):
    groups = collections.defaultdict(list)
    for obj in objects:
        groups[obj["kind"], obj["metadata"].get("namespace", "default")].append(obj["metadata"]["name"])
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for (kind, ns), names in groups.items():
            pool.submit(kubectl, "annotate", kind, *names, "-n", ns, "--overwrite", f"force-sync={time.time_ns()}", check=False)


def secrets():
    keep = {}
    for obj in get("secret"):
        if obj.get("type") != "helm.sh/release.v1" and obj["metadata"]["name"] != "external-secrets-webhook":
            keep[name(obj)] = [obj["metadata"]["uid"], obj.get("type"), obj.get("data"), obj.get("immutable"),
                               obj["metadata"].get("labels"), obj["metadata"].get("ownerReferences")]
    return keep


def api_versions():
    return {f"{crd['metadata']['name']} {version['name']}" for crd in get("crd") for version in crd["spec"]["versions"]}


def push(item, number, policy="None"):
    """Asks for new values, as entra-app does for a renewal: the same PushSecrets, another Secret.

    One PushSecret for each field. One for both would never finish its deletion. The Secrets go
    the way that is worst: the old one is gone before, and the new one comes after. With the order
    to delete, External Secrets would empty the fields meanwhile, so that only comes later.
    """
    values = {key: f"{item}-{number}-{key}" for key in "ab"}
    if policy == "None":
        kubectl("delete", "secret", "-n", "identity-apps", "-l", f"item={item}")
    apply([{"apiVersion": "external-secrets.io/v1alpha1", "kind": "PushSecret", "metadata": {"name": f"{item}-{key}", "namespace": "identity-apps"},
            "spec": {"refreshInterval": "0s", "updatePolicy": "Replace", "deletionPolicy": policy,
                     "secretStoreRefs": [{"kind": "ClusterSecretStore", "name": "onepassword-app-credentials"}],
                     "selector": {"secret": {"name": f"{item}.{number}"}},
                     "data": [{"match": {"secretKey": key, "remoteRef": {"remoteKey": item, "property": key}}}]}} for key in "ab"])
    apply([{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": f"{item}.{number}", "namespace": "identity-apps", "labels": {"item": item}},
            "stringData": values}])
    return values | ({"other": "stays"} if item == "after-the-upgrade" else {})


def pushed():
    """What the PushSecrets wrote, as the stand-in has it: {item: {field: value}}."""
    items = json.loads(kubectl("get", "--raw", "/api/v1/namespaces/external-secrets/services/onepassword-connect:8080/proxy/items"))
    titles = [title for title, _ in items]
    if twice := {title for title in titles if titles.count(title) > 1}:
        sys.exit(f"two items with the same title: {twice}")
    return {title: fields for title, fields in items if title.endswith("-the-upgrade")}


def not_delivered(wanted):
    """What is missing in 1Password, or in the status that entra-app reads to know that it is there."""
    there = {item: fields for item, fields in pushed().items() if item in wanted}
    wrong = [] if there == wanted else [f"1Password has {there}, not {wanted}"]
    for obj in get("pushsecret"):
        status, (entry,) = obj.get("status", {}), obj["spec"]["data"]
        knows = {"ClusterSecretStore/onepassword-app-credentials": ["{remoteKey}/{property}".format(**entry["match"]["remoteRef"])]}
        finalizers = ["pushsecret.externalsecrets.io/finalizer"] if obj["spec"]["deletionPolicy"] == "Delete" else []
        if (not status.get("syncedResourceVersion", "").startswith(f"{obj['metadata']['generation']}-") or not status.get("refreshTime")
                or {store: list(fields) for store, fields in status.get("syncedPushSecrets", {}).items()} != knows
                or obj["metadata"].get("finalizers", []) != finalizers):
            wrong.append(f"PushSecret {name(obj)}: {obj['metadata']}, status {status}")
    return wrong + not_ready()


def main(old, new):
    if not all(re.fullmatch(r"\d+\.\d+\.\d+\S*", version) for version in (old, new)):
        sys.exit(f"not two versions: {old!r} and {new!r}")  # helm takes an empty one for the latest
    objects, rights = from_repository()
    print("ok  ", dict(collections.Counter(obj["kind"] for obj in objects + rights)), flush=True)
    run("kind", "create", "cluster", "--name", CLUSTER, "--kubeconfig", TMP / "kubeconfig", "--wait", "120s")
    try:
        prepare(objects, rights)
        install(old)
        kubectl("rollout", "status", "deploy/onepassword-connect", "-n", "external-secrets", "--timeout", "120s")
        objects.sort(key=lambda obj: "Store" not in obj["kind"])  # stores first
        apply(objects)
        wanted = {"before-the-upgrade": push("before-the-upgrade", 1)}
        until(f"all ready on {old}", lambda: not_delivered(wanted), 150)
        before, served = secrets(), api_versions()

        install(new)
        if dropped := served - api_versions() - MIGRATED:
            sys.exit(f"{new} drops these API versions:\n" + "\n".join(sorted(dropped)) + "\nThe live cluster may still need them. "
                     "Migrate it first, then add them to MIGRATED, which says how.")
        # The webhook is away for a moment when the old pod stops. Flux tries again, and so does this.
        until(f"{new} takes every object", lambda: refused(objects))
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        def not_refreshed():
            late = [obj for obj in get("externalsecret") if obj["spec"].get("refreshPolicy") != "CreatedOnce"
                    and obj["status"].get("refreshTime", "") < started]
            refresh(late)
            return [name(obj) for obj in late] + not_ready()

        until(f"all refreshed by {new}", not_refreshed, 150)
        after = secrets()
        if changed := [key for key in before.keys() | after.keys() if before.get(key) != after.get(key)]:
            sys.exit("the upgrade changed these Secrets: " + ", ".join(sorted(changed)))
        print("ok  ", len(after), "Secrets, all the same as before", flush=True)

        once = [obj for obj in objects if obj["kind"] == "ExternalSecret" and obj["spec"].get("refreshPolicy") == "CreatedOnce"]
        for obj in once:
            kubectl("delete", "externalsecret,secret", obj["metadata"]["name"], obj["spec"]["target"]["name"],
                    "-n", obj["metadata"]["namespace"], "--ignore-not-found")
        apply(once)

        def not_afresh():
            now, wrong = secrets(), []
            for key in (f"{obj['metadata']['namespace']}/{obj['spec']['target']['name']}" for obj in once):
                old_data, data = after[key][2], now.get(key, [None] * 3)[2] or {}
                if data == old_data or {field for field in data if data[field]} != set(old_data):
                    wrong.append(f"Secret {key}: not there, as before, or without some of its fields")
            return wrong + not_ready()

        until(f"{len(once)} Secrets generated afresh", not_afresh)

        for number in (2, 3):
            wanted = {item: push(item, number) for item in ("before-the-upgrade", "after-the-upgrade")}
            until(f"PushSecrets deliver, {number - 1} of 2", lambda: not_delivered(wanted))
            for item in wanted:
                push(item, number, "Delete")
            until("they have the order to delete, and 1Password still has the values", lambda: not_delivered(wanted))
        kubectl("delete", "pushsecret", "--all", "-n", "identity-apps", "--wait=false")
        rest = {"before-the-upgrade": {}, "after-the-upgrade": {"other": "stays"}}
        until("deleted PushSecrets take their own fields along, and no other", lambda: [name(obj) for obj in get("pushsecret")]
              + ([] if (left := pushed()) == rest else [f"1Password has {left}, not {rest}"]))
    finally:
        run("kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", TMP / "kubeconfig", check=False)


if __name__ == "__main__":
    current = yaml.safe_load(RELEASE.read_text())["spec"]["chart"]["spec"]["version"]
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else current)
