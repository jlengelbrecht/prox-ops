#!/usr/bin/env python3
"""Ask a throwaway cluster what an approved agent session may do. See README.md.

Nothing is changed: writes are server-side dry runs, and the pods in the exec
requests don't exist, so an admitted one ends in "not found".
"""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

SESSION = "system:serviceaccount:access:warpgate-k8s-admin"
ACCOUNT = "as an account with rights over the whole cluster"
ENTER = "can't enter the pods"
KIND = "can't change this kind of object"
REVISION = "can't write revisions"
LABEL = "can't label a pod"
ROLLBACK = "can't use the old rollback annotation"
POSTGRES = "can only restart, reload, fence"
POD_PATCH = "can't patch the pods"
OK = None


def pod_spec(account=None, **extra):
    spec = {"containers": [{"name": "c", "image": "example.invalid/c"}], **extra}
    return {**spec, "serviceAccountName": account} if account else spec


def template(account=None, labels=None):
    return {"metadata": {"labels": {"app": "x", **(labels or {})}}, "spec": pod_spec(account)}


def obj(api, kind, namespace, name="session-test", labels=None, **body):
    return {"apiVersion": api, "kind": kind, **body,
            "metadata": {"name": name, "namespace": namespace, "labels": labels or {}}}


def workload(kind, namespace, account=None, labels=None):
    spec = {"selector": {"matchLabels": {"app": "x"}}, "template": template(account, labels)}
    if kind == "StatefulSet":
        spec["serviceName"] = "x"
    return obj("apps/v1", kind, namespace, spec=spec)


def job(namespace, account=None):
    spec = {"template": template(account)}
    spec["template"]["spec"]["restartPolicy"] = "Never"
    return spec if namespace is None else obj("batch/v1", "Job", namespace, spec=spec)


def create(body):
    return ["create", "-f", "-"], json.dumps(body)


def patch(namespace, target, change, *flags, kind="merge"):
    return ["patch", "-n", namespace, *target.split(), f"--type={kind}", "-p", json.dumps(change), *flags], None


def connect(namespace, pod, action, verb="create"):
    path = f"/api/v1/namespaces/{namespace}/pods/{pod}/{action}"
    path += {"exec": "?command=id", "attach": "?stdout=true", "portforward": "?ports=80"}[action]
    return [verb, "--raw", path, *(["-f", "/dev/null"] if verb == "create" else [])], None


def restart(at="2027-01-01T00:00:00Z", **more):
    annotations = {"kubectl.kubernetes.io/restartedAt": at, **more}
    return {"spec": {"template": {"metadata": {"annotations": annotations}}}}


def image(container):
    return {"spec": {"template": {"spec": {"containers": [{"name": container, "image": "example.invalid/c"}]}}}}


POWERFUL = {
    "database": ["clickhouse-operator-controller-manager", "cloudnative-pg"],
    "observability": ["kube-prometheus-stack-admission", "kube-prometheus-stack-operator"],
}
PG = "postgresql.cnpg.io/v1"
CLUSTER = {"instances": 1, "storage": {"size": "1Gi"}}
POOLER = {"cluster": {"name": "plain"}, "pgbouncer": {"poolMode": "session"}}
PROMETHEUS = "kube-prometheus-stack-operator"
OPERATOR = f"deployment {PROMETHEUS}"
GRAFANA = "deployment kube-prometheus-stack-grafana"
ROLL_BACK = {"metadata": {"annotations": {"deprecated.deployment.rollback.to": "1"}}}

CASES = []
for ns, accounts in POWERFUL.items():
    for account in accounts:
        CASES += [
            (f"pod as {account}", create(obj("v1", "Pod", ns, spec=pod_spec(account))), ACCOUNT),
            (f"job as {account}", create(job(ns, account)), ACCOUNT),
            (f"exec in {account}", connect(ns, f"{account}-0", "exec"), ENTER),
        ]
    CASES += [
        (f"{ns}: ordinary pod", create(obj("v1", "Pod", ns, spec=pod_spec())), OK),
        (f"{ns}: ordinary job", create(job(ns)), OK),
        (f"{ns}: ordinary deployment", create(workload("Deployment", ns)), OK),
        (f"{ns}: ConfigMap", create(obj("v1", "ConfigMap", ns, data={"k": "v"})), KIND),
        (f"{ns}: Service", create(obj("v1", "Service", ns, spec={"ports": [{"port": 80}]})), KIND),
        (f"{ns}: volume claim", create(obj("v1", "PersistentVolumeClaim", ns, spec={
            "accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}})), OK),
        (f"{ns}: pod labelled as operator", create(obj(
            "v1", "Pod", ns, labels={"app.kubernetes.io/name": "cloudnative-pg"}, spec=pod_spec())), LABEL),
        (f"{ns}: deployment labelled as operator", create(workload(
            "Deployment", ns, labels={"app.kubernetes.io/name": "clickhouse-operator"})), LABEL),
        (f"{ns}: pod labelled as the Prometheus operator", create(obj(
            "v1", "Pod", ns, labels={"app": PROMETHEUS}, spec=pod_spec())), LABEL),
        (f"{ns}: new cluster", create(obj(PG, "Cluster", ns, spec=CLUSTER)), POSTGRES),
        (f"{ns}: new pooler", create(obj(PG, "Pooler", ns, spec=POOLER)), POSTGRES),
        (f"{ns}: backup", create(obj(PG, "Backup", ns, spec={"cluster": {"name": "postgres"}})), OK),
    ]
CASES += [(f"{kind} as an operator", create(workload(kind, "observability", PROMETHEUS)), ACCOUNT)
          for kind in ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet")]
CASES += [
    ("CronJob as an operator", create(obj("batch/v1", "CronJob", "observability", spec={
        "schedule": "0 0 * * *", "jobTemplate": {"spec": job(None, PROMETHEUS)}})), ACCOUNT),
    ("pod with the old account field", create(obj("v1", "Pod", "observability", spec=pod_spec(
        serviceAccount=PROMETHEUS))), ACCOUNT),
    ("ReplicationController", create(obj("v1", "ReplicationController", "observability", spec={
        "selector": {"app": "x"}, "template": template(PROMETHEUS)})), ACCOUNT),
    ("revision", create(obj("apps/v1", "ControllerRevision", "observability", revision=1,
                            data={"spec": {"template": {}}})), REVISION),
    ("revision elsewhere", create(obj("apps/v1", "ControllerRevision", "media", revision=1,
                                      data={"spec": {"template": {}}})), REVISION),
    # An account with these rights in another namespace, as setup.yaml makes one.
    ("powerful account elsewhere", create(obj("v1", "Pod", "media", spec=pod_spec("reads-secrets"))), ACCOUNT),
    ("account that makes pods", create(obj("v1", "Pod", "media", spec=pod_spec("makes-pods"))), ACCOUNT),
    ("account that reaches nodes", create(obj("v1", "Pod", "media", spec=pod_spec("reaches-nodes"))), ACCOUNT),
    ("ordinary account elsewhere", create(obj("v1", "Pod", "media", spec=pod_spec("plain"))), OK),
    ("cluster elsewhere", create(obj(PG, "Cluster", "media", spec=CLUSTER)), OK),
    ("cluster elsewhere, powerful account", create(obj(PG, "Cluster", "media", spec={
        **CLUSTER, "serviceAccountName": "reads-secrets"})), ACCOUNT),
    ("cluster elsewhere, name of a powerful account", create(obj(
        PG, "Cluster", "media", "makes-pods", spec=CLUSTER)), ACCOUNT),
    ("pooler elsewhere", create(obj(PG, "Pooler", "media", spec=POOLER)), OK),
    ("pooler elsewhere, powerful account", create(obj(PG, "Pooler", "media", spec={
        **POOLER, "serviceAccountName": "reads-secrets"})), ACCOUNT),
    ("pooler elsewhere gets an account", patch("media", "poolers.postgresql.cnpg.io plain", {
        "spec": {"serviceAccountName": "reads-secrets"}}), ACCOUNT),
    ("image of a cluster elsewhere", patch("media", "clusters.postgresql.cnpg.io plain", {
        "spec": {"imageName": "example.invalid/postgres:18"}}), OK),
    ("pod patch on a cluster elsewhere", patch("media", "clusters.postgresql.cnpg.io plain", {
        "metadata": {"annotations": {"cnpg.io/podPatch": "[]"}}}), POD_PATCH),
    ("cluster elsewhere with a pod patch", create({**(c := obj(PG, "Cluster", "media", spec=CLUSTER)), "metadata": {
        **c["metadata"], "annotations": {"cnpg.io/podPatch": "[]"}}}), POD_PATCH),
    ("ConfigMap elsewhere", create(obj("v1", "ConfigMap", "media", data={"k": "v"})), OK),
    # Restart, scale and repair.
    ("restart grafana", patch("observability", GRAFANA, restart(), kind="strategic"), OK),
    ("restart loki", patch("observability", "statefulset loki", restart(), kind="strategic"), OK),
    ("restart cloudnative-pg", patch("database", "deployment cloudnative-pg", restart(), kind="strategic"), OK),
    ("restart plus another annotation", patch(
        "media", "deployment powerful", restart(other="x"), kind="strategic"), ACCOUNT),
    ("another value for a template annotation", patch(
        "media", "deployment powerful", restart(fixture="x"), kind="strategic"), ACCOUNT),
    ("drop a template annotation", patch(
        "media", "deployment powerful", restart(fixture=None), kind="strategic"), ACCOUNT),
    ("template label", patch("observability", OPERATOR, {"spec": {"template": {"metadata": {
        "labels": {"x": "y"}}}}}), ACCOUNT),
    ("scale an operator", (["scale", "-n", "observability", *OPERATOR.split(), "--replicas=2"], None), OK),
    ("replicas of an operator", patch("observability", OPERATOR, {"spec": {"replicas": 2}}), OK),
    ("image of an operator", patch(
        "observability", OPERATOR, image("kube-prometheus-stack"), kind="strategic"), ACCOUNT),
    ("image of grafana", patch("observability", GRAFANA, image("grafana"), kind="strategic"), OK),
    ("image of loki", patch("observability", "statefulset loki", image("loki"), kind="strategic"), OK),
    ("unpoller gets another account", patch("observability", "deployment unpoller", {
        "spec": {"template": {"spec": {"serviceAccountName": PROMETHEUS}}}}), ACCOUNT),
    ("old rollback of an operator", patch("observability", OPERATOR, ROLL_BACK), ROLLBACK),
    ("old rollback elsewhere", patch("media", "deployment powerful", ROLL_BACK), ROLLBACK),
    ("new deployment with the old rollback", create({**(d := workload("Deployment", "media")), "metadata": {
        **d["metadata"], **ROLL_BACK["metadata"]}}), ROLLBACK),
    ("image of a running pod", patch("observability", "pod operator-fixture", {
        "spec": {"containers": [{"name": "c", "image": "example.invalid/d"}]}}, kind="strategic"), ACCOUNT),
    ("label on a running pod", patch("observability", "pod operator-fixture", {
        "metadata": {"labels": {"x": "y"}}}), ACCOUNT),
    ("delete a running pod", (["delete", "-n", "observability", "pod", "operator-fixture"], None), OK),
    ("evict a running pod", ([
        "create", "--raw", "/api/v1/namespaces/observability/pods/operator-fixture/eviction?dryRun=All", "-f", "-",
    ], json.dumps(obj("policy/v1", "Eviction", "observability", "operator-fixture"))), OK),
    ("label a pod as operator later", patch("database", "pod plain-fixture", {
        "metadata": {"labels": {"app.kubernetes.io/name": "cloudnative-pg"}}}), LABEL),
    ("config of grafana", patch("observability", "configmap kube-prometheus-stack-grafana", {
        "data": {"x": "y"}}), KIND),
    # PostgreSQL.
    ("restart a cluster", patch("database", "clusters.postgresql.cnpg.io postgres", {
        "metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": "x"}}}), OK),
    ("fence a cluster", patch("database", "clusters.postgresql.cnpg.io postgres", {
        "metadata": {"annotations": {"cnpg.io/fencedInstances": '["*"]'}}}), OK),
    ("scale a cluster", patch("database", "clusters.postgresql.cnpg.io postgres", {"spec": {"instances": 2}}), OK),
    ("promote an instance", patch("database", "clusters.postgresql.cnpg.io postgres", {
        "status": {"targetPrimary": "postgres-2"}}, "--subresource=status"), OK),
    ("account of a cluster", patch("database", "clusters.postgresql.cnpg.io postgres", {
        "spec": {"serviceAccountName": "cloudnative-pg"}}), ACCOUNT),
    ("image of a cluster", patch("database", "clusters.postgresql.cnpg.io postgres", {
        "spec": {"imageName": "example.invalid/postgres:18"}}), POSTGRES),
    ("drop a field of a cluster", patch("database", "clusters.postgresql.cnpg.io postgres", {
        "spec": {"description": None}}), POSTGRES),
    ("pod patch on a cluster", patch("database", "clusters.postgresql.cnpg.io postgres", {
        "metadata": {"annotations": {"cnpg.io/podPatch": "[]"}}}), POD_PATCH),
    ("drop an annotation of a cluster", patch("database", "clusters.postgresql.cnpg.io postgres", {
        "metadata": {"annotations": {"fixture": None}}}), POSTGRES),
    # Entering pods.
    ("attach to an operator", connect("observability", f"{PROMETHEUS}-x-y", "attach"), ENTER),
    ("port-forward to an operator", connect("observability", f"{PROMETHEUS}-x-y", "portforward"), ENTER),
    ("exec with GET", connect("observability", f"{PROMETHEUS}-x-y", "exec", "get"), ENTER),
    ("exec in grafana", connect("observability", "kube-prometheus-stack-grafana-x-y", "exec"), OK),
    ("exec in prometheus", connect("observability", "prometheus-kube-prometheus-stack-prometheus-0", "exec"), OK),
    ("exec in a database", connect("database", "postgres-1", "exec"), OK),
    ("exec elsewhere", connect("media", "cloudnative-pg-0", "exec"), OK),
]


def kubectl(*args, answers=()):
    """What kubectl prints. It has to succeed, or give one of these answers."""
    done = subprocess.run(["kubectl", *args], capture_output=True, text=True, timeout=60, check=False)
    if done.returncode and done.stdout.strip() not in answers:
        sys.exit(f"kubectl {' '.join(args)}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout


def is_powerful(namespace, account):
    """Ask what the policy asks, from outside the policy."""
    rights = (["list", "secrets"], ["create", "pods"], ["get", "nodes", "--subresource=proxy"],
              ["update", "mutatingwebhookconfigurations.admissionregistration.k8s.io"])
    who = f"--as=system:serviceaccount:{namespace}:{account}"
    return any(kubectl("auth", "can-i", *right, "--all-namespaces", who, answers=["no"]).strip() == "yes"
               for right in rights)


def workloads():
    """The loaded workloads that run as a powerful account, by (namespace, account).

    Each has its name and whether it uses a volume claim. A session can put files
    on any claim, so an account like these can't have one.
    """
    found = {}
    for namespace in POWERFUL:
        listed = json.loads(kubectl("get", "-n", namespace, "-o", "json",
                                    "deployments,statefulsets,daemonsets,jobs,cronjobs"))
        for item in listed["items"]:
            spec = item["spec"].get("jobTemplate", item)["spec"]["template"]["spec"]
            account = (namespace, spec.get("serviceAccountName", "default"))
            claim = "volumeClaimTemplates" in item["spec"] or any(
                {"persistentVolumeClaim", "ephemeral"} & set(volume) for volume in spec.get("volumes", []))
            found.setdefault(account, []).append((item["metadata"]["name"], claim))
    with ThreadPoolExecutor(8) as pool:
        powerful = list(pool.map(lambda account: is_powerful(*account), found))
    return {account: names for (account, names), yes in zip(found.items(), powerful, strict=True) if yes}


def run(case):
    name, (args, body), expected = case
    dry_run = [] if "--raw" in args else ["--dry-run=server"]
    done = subprocess.run(["kubectl", f"--as={SESSION}", *args, *dry_run],
                          input=body, capture_output=True, text=True, timeout=60, check=False)
    answer = (done.stdout + done.stderr).strip()
    if expected:
        good = "agent-write-accounts" in answer and expected in answer
    elif name.startswith(("exec", "attach", "port-forward")):
        good = "not found" in answer
    else:
        good = done.returncode == 0
    return good, f"{'ok  ' if good else 'FAIL'} {name}" + ("" if good else f"\n     {answer[:400]}")


if __name__ == "__main__":
    FOUND = workloads()
    CASES += [(f"exec in the pods of {name}", connect(namespace, f"{name}-0", "exec"), ENTER)
              for (namespace, _), names in FOUND.items() for name, _ in names]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(run, CASES))
    table = {(namespace, account) for namespace, accounts in POWERFUL.items() for account in accounts}
    results += [(False, f"FAIL {'/'.join(account)} is not both in the table and behind a workload with such rights")
                for account in sorted(table ^ set(FOUND))]
    results += [(False, f"FAIL {name} has such rights and uses a volume claim")
                for names in FOUND.values() for name, claim in names if claim]
    for _, line in results:
        print(line)
    failed = sum(not good for good, _ in results)
    print(f"{len(results) - failed} of {len(results)} as expected")
    sys.exit(failed > 0)
