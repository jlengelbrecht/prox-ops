#!/usr/bin/env python3
"""Check or renew the shared LiteLLM subscription logins."""

import argparse
import base64
from datetime import datetime, timezone
import importlib.metadata
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid

NAMESPACE = "ai"
STAGE_JOB = "litellm-subscription-renewal"
ANNOTATION = "subscription-auth.litellm/activate"
TOKEN_ROOT = "/var/lib/litellm/chatgpt"
TOKEN_DIRS = {"CHATGPT_TOKEN_DIR": TOKEN_ROOT + "/chatgpt-gen-20261110-01",
              "XAI_OAUTH_TOKEN_DIR": TOKEN_ROOT + "/xai"}
HELPER = "/opt/subscription-auth/subscription_auth.py"
# An unapproved Warpgate session holds the first request until someone approves it.
APPROVAL_TIMEOUT = 300
SIGN_IN_TIMEOUT = 1000
# Outlasts a token refresh, which LiteLLM limits to 30 seconds.
REFRESH_SETTLE = 35
GROK_LOGIN = """
import sys
from litellm._logging import verbose_logger

verbose_logger.disabled = True
try:
    from litellm.llms.xai.oauth import XAIOAuthAuthenticator
    XAIOAuthAuthenticator().login(no_browser=True)
except Exception:
    sys.exit('Provider sign-in failed or timed out.')
"""
# Runs in the proxy container, which rereads auth.json on every request. The
# tokens stay on its volume. Output is the device code and fixed messages.
CODEX_LOGIN = """
import json, os, sys, tempfile, time

target, operation, settle = sys.argv[1:]
# Library errors can include the provider's response.
os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
step = 'start'
try:
    with tempfile.TemporaryDirectory(prefix='.reconnect-', dir=target) as work:
        from litellm._logging import verbose_logger
        verbose_logger.disabled = True
        from litellm.llms.chatgpt.authenticator import Authenticator
        step = 'sign-in'
        login = Authenticator(auth_file=work + '/auth.json')
        login.get_access_token()
        login.get_account_id()
        step = 'validation'
        with open(work + '/auth.json') as stream:
            record = json.load(stream)
        fields = ('access_token', 'refresh_token', 'id_token', 'account_id')
        clean = {field: record[field] for field in fields}
        if not all(isinstance(value, str) and value for value in clean.values()):
            raise ValueError()
        clean['expires_at'] = record['expires_at']
        if clean['expires_at'] <= time.time() + 120:
            raise ValueError()
        step = 'activation'
        active = target + '/auth.json'

        def activate():
            fresh = work + '/fresh.json'
            with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
                json.dump(clean, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(fresh, active)
            folder = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
            os.fsync(folder)
            os.close(folder)

        activate()
        print('Signed in. Checking that the new login stays in place.', flush=True)
        # A refresh of the old login that was already running can overwrite the
        # new one. Later refreshes start from the new login.
        time.sleep(float(settle))
        with open(active) as stream:
            kept = stream.read() == json.dumps(clean)
        if not kept:
            activate()
    print('codex activated ' + operation, flush=True)
except Exception:
    print('Codex reconnect failed during ' + step + '.', flush=True)
    sys.exit(1)
"""


class WorkflowError(Exception):
    pass


class Kubectl:
    def __init__(self, args):
        self.base = ["kubectl", "-n", NAMESPACE]
        for flag, value in (("--kubeconfig", args.kubeconfig), ("--context", args.context)):
            if value:
                self.base.extend((flag, value))

    def run(self, *args, body=None, timeout=20):
        # kubectl errors can echo rejected Secret input. Emit only the operation.
        result = subprocess.run(
            self.base + list(args), input=json.dumps(body) if body is not None else None,
            text=True, capture_output=True, timeout=timeout,
        )
        if result.returncode:
            raise WorkflowError(f"Kubernetes {args[0]} failed. Check context, cluster access and RBAC.")
        return result.stdout

    def resource(self, *args, timeout=20):
        return json.loads(self.run("get", *args, "-o", "json", timeout=timeout))

    def stream(self, *args, timeout):
        """Relay output as it arrives, then return its lines."""
        process = subprocess.Popen(self.base + list(args), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, text=True)
        timer = threading.Timer(timeout, process.kill)
        timer.start()
        lines = []
        try:
            for line in process.stdout:
                print(line, end="", flush=True)
                lines.append(line.rstrip("\r\n"))
        finally:
            timer.cancel()
            process.kill()
            process.stdout.close()
            process.wait()
        return lines

    def create(self, body):
        return json.loads(self.run("create", "-f", "-", "-o", "json", body=body))

    def delete_job(self, name):
        try:
            self.run("delete", "job", name, "--cascade=foreground", "--ignore-not-found",
                     "--wait=true", "--timeout=30s", timeout=35)
        except (WorkflowError, OSError, subprocess.TimeoutExpired):
            print(f"Cleanup could not confirm deletion of Job {name}. It has a TTL.", file=sys.stderr)

    def wait_job(self, name, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for condition in self.resource("job", name).get("status", {}).get("conditions", []):
                if condition["status"] == "True" and condition["type"] in ("Complete", "Failed"):
                    return condition["type"] == "Complete"
            time.sleep(2)
        raise WorkflowError(f"Job {name} did not finish before the deadline.")


def deployment_image(kube, timeout=20):
    deployment = kube.resource("deployment", "litellm", timeout=timeout)
    spec = deployment["spec"]
    template = spec["template"]
    pod = template["spec"]
    container = next(container for container in pod["containers"] if container["name"] == "litellm")
    image = container["image"]
    env = {item["name"]: item.get("value") for item in container.get("env", [])}
    initializer = next((item for item in pod.get("initContainers", [])
                        if item["name"] == "subscription-auth"), {})
    if (spec["replicas"] != 1 or spec["strategy"]["type"] != "Recreate"
            or any(env.get(name) != value for name, value in TOKEN_DIRS.items())
            or env.get("CHATGPT_AUTH_FILE") or env.get("XAI_OAUTH_AUTH_FILE")
            or not re.search(r"@sha256:[0-9a-f]{64}$", image)
            or initializer.get("image") != image
            or initializer.get("command") != ["python3", "-B", HELPER, "activate"]
            or template["metadata"]["labels"].get("subscription-auth.litellm/volume-host") != "true"):
        raise WorkflowError("The deployed LiteLLM does not match the renewal contract. Reconcile GitOps first.")
    return image


def job_from_monitor(kube, provider, name, image):
    monitor = kube.resource("cronjob", f"litellm-subscription-{provider}")
    spec = monitor["spec"]["jobTemplate"]["spec"]
    spec["template"]["spec"]["containers"][0]["image"] = image
    return {"apiVersion": "batch/v1", "kind": "Job",
            "metadata": {"name": name, "namespace": NAMESPACE}, "spec": spec}


def status(kube, provider, image):
    name = f"litellm-subscription-status-{uuid.uuid4().hex[:8]}"
    job = job_from_monitor(kube, provider, name, image)
    kube.create(job)
    try:
        ok = kube.wait_job(name, 145)
        result = json.loads(kube.run("logs", f"job/{name}", "-c", "check", "--tail=1"))
        expires = result["access_expires_at"]
        checked = datetime.fromtimestamp(result["checked_at"], timezone.utc).isoformat()
        expiry = datetime.fromtimestamp(expires, timezone.utc).isoformat() if expires else "unknown"
        state = result["status"]
        if not re.fullmatch(r"[a-z_0-9]+", state):
            raise ValueError()
        advanced = " | expiry advanced during check" if result["expiry_advanced"] is True else ""
        print(f"{provider}: {state} | checked {checked} | access token expires {expiry}{advanced}")
        return ok and state == "connected"
    except (KeyError, ValueError, OSError, OverflowError):
        raise WorkflowError(f"The {provider} check did not return a status. Inspect Job scheduling and logs.") from None
    finally:
        kube.delete_job(name)


def sign_in_grok(directory):
    try:
        version = importlib.metadata.version("litellm")
    except importlib.metadata.PackageNotFoundError:
        version = None
    if version != "1.111.1":
        raise WorkflowError("Run the Grok reconnect with a workstation Python environment containing litellm==1.111.1.")
    env = {name: os.environ[name] for name in (
        "HOME", "PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR",
    ) if name in os.environ}
    env.update(XAI_OAUTH_TOKEN_DIR=str(directory))
    result = subprocess.run([sys.executable, "-c", GROK_LOGIN], env=env, timeout=SIGN_IN_TIMEOUT)
    if result.returncode:
        raise WorkflowError("Browser sign-in did not complete.")
    with (directory / "auth.json").open("rb") as stream:
        credential = stream.read(65537)
    if not credential or len(credential) > 65536:
        raise WorkflowError("Local sign-in produced an invalid credential file.")
    return credential


def stage_job(kube, image, provider, operation, credential):
    secret_name = "litellm-subscription-" + operation
    job = job_from_monitor(kube, provider, STAGE_JOB, image)
    spec = job["spec"]
    spec["ttlSecondsAfterFinished"] = 1200
    spec["template"]["metadata"]["labels"]["subscription-auth.litellm/task"] = "stage"
    pod = spec["template"]["spec"]
    container = pod["containers"][0]
    container.update(name="stage", command=["python3", "-B", HELPER, "stage", provider, operation])
    container.pop("env")
    container["securityContext"].update(
        runAsUser=0, runAsGroup=0,
        capabilities={"drop": ["ALL"], "add": ["CHOWN", "DAC_OVERRIDE", "FOWNER"]},
    )
    next(m for m in container["volumeMounts"] if m["name"] == "credentials")["readOnly"] = False
    next(v for v in pod["volumes"] if v["name"] == "credentials")["persistentVolumeClaim"]["readOnly"] = False
    container["volumeMounts"].append({"name": "input", "mountPath": "/input", "readOnly": True})
    pod["volumes"].append({"name": "input", "secret": {"secretName": secret_name, "defaultMode": 0o400}})
    created = kube.create(job)
    try:
        kube.create({
            "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
            "metadata": {"name": secret_name, "namespace": NAMESPACE, "ownerReferences": [{
                "apiVersion": "batch/v1", "kind": "Job", "name": STAGE_JOB,
                "uid": created["metadata"]["uid"],
            }]},
            "data": {"auth.json": base64.b64encode(credential).decode("ascii")},
        })
        if not kube.wait_job(STAGE_JOB, 145):
            raise WorkflowError("Credential staging failed. Inspect the renewal Job and PVC attachment.")
    except (Exception, KeyboardInterrupt):
        kube.delete_job(STAGE_JOB)
        raise
    finally:
        # Delete the API copy as soon as the worker has read it.
        try:
            kube.run("delete", "secret", secret_name, "--ignore-not-found")
        except (WorkflowError, OSError, subprocess.TimeoutExpired):
            print("Temporary Secret cleanup was not confirmed. The Job owns it.", file=sys.stderr)


def reconnect_codex(kube, image):
    operation = uuid.uuid4().hex
    lines = kube.stream("exec", "deployment/litellm", "-c", "litellm", "--", "python3", "-B", "-c",
                        CODEX_LOGIN, TOKEN_DIRS["CHATGPT_TOKEN_DIR"], operation, str(REFRESH_SETTLE),
                        timeout=SIGN_IN_TIMEOUT)
    if f"codex activated {operation}" not in lines:
        raise WorkflowError("The new Codex login was not confirmed. Check status before retrying.")
    return status(kube, "codex", image)


def reconnect_grok(kube, image):
    provider, operation = "grok", uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="litellm-subscription-") as directory:
        credential = sign_in_grok(Path(directory))
    stage_job(kube, image, provider, operation, credential)
    del credential
    try:
        if deployment_image(kube) != image:
            raise WorkflowError("The proxy image changed while staging. Run reconnect again.")
        patch = {"spec": {"template": {"metadata": {"annotations": {ANNOTATION: operation}}}}}
        kube.run("patch", "deployment", "litellm", "--type=merge", "--patch", json.dumps(patch))
        kube.run("rollout", "status", "deployment/litellm", "--timeout=300s", timeout=315)
        logs = kube.run("logs", "deployment/litellm", "-c", "subscription-auth", "--tail=20")
        if f"{provider} activated {operation}" not in logs.splitlines():
            raise WorkflowError("Activation could not be confirmed. Check the proxy init container and run status.")
        print(f"{provider}: new login activated")
        return status(kube, provider, image)
    finally:
        kube.delete_job(STAGE_JOB)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig")
    parser.add_argument("--context")
    parser.add_argument("command", choices=("status", "reconnect"))
    parser.add_argument("provider", choices=("codex", "grok"))
    args = parser.parse_args()
    kube = Kubectl(args)
    try:
        print("Contacting the cluster. If this goes through Warpgate, approve the session there.", flush=True)
        image = deployment_image(kube, timeout=APPROVAL_TIMEOUT)
        if args.command == "status":
            return 0 if status(kube, args.provider, image) else 1
        if args.provider == "codex":
            return 0 if reconnect_codex(kube, image) else 1
        print("After browser sign-in LiteLLM will restart briefly.", flush=True)
        return 0 if reconnect_grok(kube, image) else 1
    except WorkflowError as error:
        print(error, file=sys.stderr)
    except (OSError, KeyError, ValueError, StopIteration, subprocess.TimeoutExpired, KeyboardInterrupt):
        print("Subscription operation interrupted or unavailable. Run status before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
