"""Generate and exercise the synthetic release against a temporary local cluster only."""

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
COMPONENT = HERE.parents[2] / "kubernetes/components/pg-upgrade-guard"
NAME = os.environ["KIND_CLUSTER_NAME"]
LAB = Path(os.environ["LAB"])
IMAGE = NAME + ":v1"
NAMESPACE = "pg-proof"


def call(*args, data=None, timeout=45):
    return subprocess.run(
        args, input=data, check=True, stdout=subprocess.PIPE, text=True, timeout=timeout
    ).stdout.strip()


def kube(*args, data=None, timeout=45):
    return call("kubectl", "-n", NAMESPACE, *args, data=data, timeout=timeout)


def resource(kind, name, spec, version="v1"):
    return {"apiVersion": version, "kind": kind, "metadata": {"name": name}, "spec": spec}


def service(name, port):
    return resource("Service", name, {"selector": {"app": name}, "ports": [{"port": port}]})


def pod(role, passwords, volumes, **env):
    variables = dict(PGHOST="database", PGCONNECT_TIMEOUT="4", PYTHONPATH="/guard", **env)
    keys = [
        {"name": k, "valueFrom": {"secretKeyRef": {"name": "fixture", "key": k}}} for k in passwords
    ]
    mounts, sources = [], []
    for path, source in volumes.items():
        mounts.append({"name": path, "mountPath": "/" + path, "readOnly": "configMap" in source})
        sources.append(dict(name=path, **source))
    c = {
        "name": role,
        "image": IMAGE,
        "imagePullPolicy": "Never",
        "command": ["python3", "/code/fixture.py", role],
        "env": keys + [{"name": k, "value": v} for k, v in variables.items()],
        "volumeMounts": mounts,
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
    }
    if role == "web":
        c["readinessProbe"] = {
            "httpGet": {"path": "/", "port": 8080},
            "periodSeconds": 1,
            "failureThreshold": 1,
        }
    if role == "database":
        c["readinessProbe"] = {"tcpSocket": {"port": 5432}, "periodSeconds": 1}
    return {
        "automountServiceAccountToken": False,
        "containers": [c],
        "volumes": sources,
        "securityContext": {
            "runAsUser": 26,
            "runAsGroup": 102,
            "fsGroup": 102,
            "runAsNonRoot": True,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
    }


def config(name):
    return {"configMap": {"name": name}}


def apply(*docs):
    return kube("apply", "-f", "-", data=yaml.safe_dump_all(docs))


def bootstrap():
    kube("create", "namespace", NAMESPACE)
    # Generate secrets in memory. Do not serialize a last-applied annotation.
    keys = ["POSTGRES_PASSWORD", "OWNER_PASSWORD", "WRITER_PASSWORD", "RESTIC_PASSWORD"]
    kube(
        "create",
        "-f",
        "-",
        data=json.dumps(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "fixture"},
                "stringData": {k: secrets.token_hex(24) for k in keys},
            }
        ),
    )
    kube("create", "configmap", "code", "--from-file=" + str(HERE / "fixture.py"))
    kube(
        "create",
        "configmap",
        "schema",
        "--from-file=" + str(COMPONENT / "journal.sql"),
        "--from-file=" + str(COMPONENT / "traffic.sql"),
    )
    claim = resource(
        "PersistentVolumeClaim",
        "repository",
        {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}},
    )
    apply(claim)
    init = pod(
        "init",
        ["RESTIC_PASSWORD"],
        {
            "tmp": {"emptyDir": {}},
            "repository": {"persistentVolumeClaim": {"claimName": "repository"}},
        },
        RESTIC_REPOSITORY="/repository",
    )
    init["containers"][0]["command"] = ["restic", "--no-cache", "init"]
    init["restartPolicy"] = "Never"
    db = pod(
        "database",
        keys[:3],
        {
            "code": config("code"),
            "guard": config("schema"),
            "data": {"emptyDir": {}},
            "tmp": {"emptyDir": {}},
        },
    )
    web = pod("web", ["WRITER_PASSWORD"], {"code": config("code"), "tmp": {"emptyDir": {}}})
    registry = {
        "automountServiceAccountToken": False,
        "containers": [{"name": "registry", "image": "registry:2.8.3", "imagePullPolicy": "Never"}],
    }
    apply(resource("Pod", "init", init))
    for name, spec, port in [
        ("database", db, 5432),
        ("web", web, 8080),
        ("registry", registry, 5000),
    ]:
        obj = resource("Pod", name, spec)
        obj["metadata"]["labels"] = {"app": name}
        apply(obj, service(name, port))
    kube("wait", "--for=jsonpath={.status.phase}=Succeeded", "pod/init", "--timeout=40s")
    kube(
        "wait", "--for=condition=Ready", "pod/database", "pod/web", "pod/registry", "--timeout=40s"
    )


def until(check, message, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.6)
    raise RuntimeError(message)


def publish(previous, target, run):
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory(dir=LAB) as root:
        root = Path(root)
        shutil.copytree(COMPONENT, root / "guard", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(HERE / "fixture.py", root)
        job = pod(
            "job",
            ["POSTGRES_PASSWORD", "OWNER_PASSWORD", "RESTIC_PASSWORD"],
            {
                "tmp": {"emptyDir": {}},
                "code": config("adapter"),
                "guard": config("pg-upgrade-guard"),
                "repository": {"persistentVolumeClaim": {"claimName": "repository"}},
            },
            RESTIC_REPOSITORY="/repository",
            PREVIOUS=previous * 64,
            TARGET=target * 64,
        )
        job["restartPolicy"] = "Never"
        obj = resource(
            "Job",
            "upgrade",
            {
                "backoffLimit": 0,
                "activeDeadlineSeconds": 120,
                "template": {"metadata": {"labels": {"attempt": run}}, "spec": job},
            },
            "batch/v1",
        )
        obj["metadata"]["annotations"] = {"kustomize.toolkit.fluxcd.io/force": "enabled"}
        (root / "job.yaml").write_text(yaml.safe_dump(obj))
        (root / "kustomization.yaml").write_text("""apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
components: [guard]
resources: [job.yaml]
configMapGenerator:
  - name: adapter
    files: [fixture.py]
""")
        # Only the ephemeral loopback port of this cluster's own registry is addressed.
        with subprocess.Popen(
            [
                "kubectl",
                "-n",
                NAMESPACE,
                "port-forward",
                "--address=127.0.0.1",
                "service/registry",
                ":5000",
            ],
            stdout=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                line = proc.stdout.readline()
                if not line.startswith("Forwarding from 127.0.0.1:"):
                    raise RuntimeError("registry forwarding failed")
                addr = line.split()[2]
                result = json.loads(
                    call(
                        "flux",
                        "push",
                        "artifact",
                        f"oci://{addr}/proof:{run}",
                        "--insecure-registry",
                        "--path",
                        str(root),
                        "--source",
                        "local-fixture",
                        "--revision",
                        run,
                        "--output",
                        "json",
                    )
                )
            finally:
                proc.terminate()
        digest = result["digest"]
    source = resource(
        "OCIRepository",
        "changes",
        {
            "interval": "1m",
            "insecure": True,
            "url": "oci://registry.pg-proof.svc.cluster.local:5000/proof",
            "ref": {"digest": digest},
        },
        "source.toolkit.fluxcd.io/v1",
    )
    release = resource(
        "Kustomization",
        "release",
        {
            "interval": "1m",
            "retryInterval": "20s",
            "timeout": "150s",
            "wait": True,
            "prune": True,
            "path": "./",
            "targetNamespace": NAMESPACE,
            "sourceRef": {"kind": "OCIRepository", "name": "changes"},
        },
        "kustomize.toolkit.fluxcd.io/v1",
    )
    apply(source, release)
    print("Published", run, digest, flush=True)
    return digest


def control(query, db="postgres"):
    return kube(
        "exec",
        "database",
        "--",
        "psql",
        "-h",
        "/tmp",
        "-XqAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        db,
        "-c",
        query,
    )


def request(path=""):
    return kube(
        "exec",
        "web",
        "--",
        "python3",
        "-c",
        f"""import http.client
c=http.client.HTTPConnection('127.0.0.1',8080,timeout=5)
c.request('GET','/{path}')
r=c.getresponse()
print(r.status,r.read().decode())""",
    )


def verify_pending_resume():
    # Simulate a coordinator that disappeared after clearing the drain request.
    # No more releases run after this check, so leave the disposable writer paused.
    token = secrets.token_hex(16)
    control(f"""UPDATE upgrade_guard.traffic SET pause_id='{token}', request='{token}',
                requested_at=clock_timestamp() WHERE db='demo' AND pause_id IS NULL""")
    until(
        lambda: control(f"SELECT acknowledged='{token}' FROM upgrade_guard.traffic") == "t",
        "missing final drain acknowledgement",
    )
    ticks = control("SELECT ticks FROM counters", DB_NAME)
    if (
        control(f"""UPDATE upgrade_guard.traffic SET request=NULL, acknowledged=NULL
                    WHERE db='demo' AND pause_id='{token}' AND acknowledged=request
                    RETURNING 'cleared'""")
        != "cleared"
    ):
        raise RuntimeError("could not simulate an interrupted resume")
    # Each HTTP request forces a fresh pass through the writer's single event loop.
    for _ in range(2):
        if request() != "503 paused" or control("SELECT ticks FROM counters", DB_NAME) != ticks:
            raise RuntimeError("writer resumed on a cleared request without authorization")
    print("Verified HTTP 503 and stable counter after clearing the drain request", flush=True)


def verify_snapshots():
    # Read the repository independently after all Jobs, including both retries.
    # The verifier gets no database credentials or write access to the repository.
    spec = pod(
        "audit",
        ["RESTIC_PASSWORD"],
        {
            "tmp": {"emptyDir": {}},
            "repository": {"persistentVolumeClaim": {"claimName": "repository", "readOnly": True}},
        },
        RESTIC_REPOSITORY="/repository",
    )
    container = spec["containers"][0]
    for mount in container["volumeMounts"]:
        if mount["name"] == "repository":
            mount["readOnly"] = True
    container["command"] = [
        "sh",
        "-ec",
        (
            "restic --no-cache --no-lock check --read-data --quiet >/dev/null && "
            "restic --no-cache --no-lock snapshots --json"
        ),
    ]
    spec["restartPolicy"] = "Never"
    apply(resource("Pod", "audit", spec))
    kube(
        "wait",
        "--for=jsonpath={.status.phase}=Succeeded",
        "pod/audit",
        "--timeout=120s",
        timeout=130,
    )
    snapshots = json.loads(kube("logs", "audit"))
    expected = control(
        """SELECT replace(id::text,'-',''),backup_id FROM upgrade_guard.attempts ORDER BY id"""
    ).splitlines()
    actual = sorted("|".join([*s["tags"], s["id"]]) for s in snapshots)
    if actual != expected:
        raise RuntimeError("repository snapshots do not match attempts")
    print(f"Read and verified all {len(actual)} Restic snapshots against the journal")


def observe(previous, target, run, expected, paused=False):
    digest = publish(previous, target, run)
    if paused:
        until(
            lambda: control("SELECT acknowledged IS NOT NULL FROM upgrade_guard.traffic") == "t",
            "no drain acknowledgement",
        )
        ticks = control("SELECT ticks FROM counters", DB_NAME)
        if request() != "503 paused" or control("SELECT ticks FROM counters", DB_NAME) != ticks:
            raise RuntimeError("traffic or writes escaped drain")
        print("Verified HTTP 503 and stable counter during pause", flush=True)

    def finished():
        pods = json.loads(kube("get", "pods", "-l", "attempt=" + run, "-o", "json"))["items"]
        return next(
            (
                p["metadata"]["name"]
                for p in pods
                if p["status"]["phase"] in ("Succeeded", "Failed")
            ),
            None,
        )

    name = until(finished, "upgrade job did not finish", 150)
    logs = kube("logs", name)
    print(logs, flush=True)
    event = json.loads(logs.splitlines()[-1])
    if event["result"] != expected or event["release"] != target * 64:
        raise RuntimeError("unexpected job result")
    with (LAB / "events.jsonl").open("a") as stream:
        stream.write(json.dumps(event) + "\n")

    def ready():
        status = json.loads(kube("get", "kustomization", "release", "-o", "json")).get("status", {})
        if digest not in status.get("lastAttemptedRevision", ""):
            return False
        wanted = "True" if expected in ("promoted", "current") else "False"
        return any(
            c["type"] == "Ready" and c["status"] == wanted for c in status.get("conditions", [])
        )

    until(ready, "Flux readiness did not reflect the attempted revision", 160)
    active = control("SELECT release FROM upgrade_guard.targets")
    if request() != "200 " + active:
        raise RuntimeError("web service did not resume the enrolled release")
    ticks = control("SELECT ticks FROM counters", DB_NAME)
    until(
        lambda: control("SELECT ticks FROM counters", DB_NAME) != ticks, "writer did not resume", 10
    )
    if active != (target if expected in ("promoted", "current") else previous) * 64:
        raise RuntimeError("wrong release resumed")
    print("Flux state verified, active", active[:8], flush=True)


DB_NAME = "demo"
if __name__ == "__main__":
    if (
        not NAME.startswith("pgflux-")
        or call("kubectl", "config", "current-context") != "kind-" + NAME
    ):
        raise SystemExit("disposable kind cluster required")
    if sys.argv[1] == "bootstrap":
        bootstrap()
    elif sys.argv[1] == "suite":
        bootstrap()
        for previous, target, name, result, paused, total in [
            ("a", "b", "good", "promoted", True, 1),
            ("a", "b", "repeat", "current", False, 1),
            ("b", "c", "broken", "quarantined", True, 2),
            ("b", "c", "retry", "quarantined", False, 2),
            ("b", "f", "stage-failure", "quarantined", True, 3),
            ("b", "f", "stage-retry", "quarantined", False, 3),
            ("b", "d", "repaired", "promoted", True, 4),
            ("d", "e", "full", "capacity", False, 4),
        ]:
            observe(previous, target, name, result, paused)
            counts = control(
                "SELECT count(*), count(DISTINCT backup_id) FROM upgrade_guard.attempts"
            )
            if counts != f"{total}|{total}":
                raise RuntimeError("unexpected number of attempts or backups")
            if target == "f":
                restored = control("""SELECT j.failed_phase, d.datname, d.datconnlimit,c.datallowconn
                    FROM upgrade_guard.attempts j JOIN upgrade_guard.targets t USING(db)
                    JOIN pg_database d ON d.oid=t.active_oid AND d.oid=j.source_oid
                    JOIN pg_database c ON c.oid=j.candidate_oid
                    WHERE j.target=repeat('f',64)""")
                if restored != "staged|demo|-1|f":
                    raise RuntimeError("stable-name failure did not restore the original database")
        metrics = request("metrics")
        for expected in [
            "pg_guard_failures 2",
            "pg_guard_holds 0",
            "pg_guard_copies 4",
            "pg_guard_paused 0",
        ]:
            if expected not in metrics:
                raise RuntimeError("unexpected metrics")
        print(metrics)
        verify_snapshots()
        verify_pending_resume()
    elif sys.argv[1] == "try":
        observe(*sys.argv[2:6], paused="pause" in sys.argv)
