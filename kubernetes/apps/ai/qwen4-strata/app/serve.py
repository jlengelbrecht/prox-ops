"""Serve a staged Strata pack and check its authenticated model metadata."""

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


CONTEXT = 1_048_576
PACK = os.environ["QWEN4_PACK"]
MODEL_ID = f"qwen4-35b-a3b-{PACK}"
STRATA = "/opt/strata/terminal/bin/strata"


def ready():
    request = urllib.request.Request(
        "http://127.0.0.1:8080/v1/models",
        headers={"Authorization": "Bearer " + os.environ["STRATA_LAUNCH_KEY"]},
    )
    try:
        with urllib.request.urlopen(request, timeout=4) as response:
            models = json.load(response)["data"]
        return any(
            model["id"] == MODEL_ID and model["context_length"] == CONTEXT
            for model in models
        )
    except (OSError, KeyError, TypeError, ValueError):
        return False


def launch_is_running(output):
    # Strata prints a JSON object first, then human-readable launch summaries.
    status, _ = json.JSONDecoder().raw_decode(output.lstrip())
    return any(
        launch["profile"] == f"launch-{MODEL_ID}" and launch["state"] in {"ready", "starting"}
        for launch in status["running"]
    )


def backend_is_alive():
    try:
        status = subprocess.run(
            [STRATA, "launch", "--status", "--output", "json"],
            capture_output=True, text=True, timeout=15, check=True,
        )
        if launch_is_running(status.stdout):
            return True
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        pass

    # Strata can omit a running profile when its status query fails.
    return ready()


def serve():
    if PACK not in ("balanced", "ultra"):
        raise SystemExit("Unsupported Qwen4 pack.")
    pack_file = Path(f"/models/Qwen4-35B-A3B-{PACK.capitalize()}.strata")
    if not pack_file.is_file() or not os.environ.get("STRATA_LAUNCH_KEY"):
        raise SystemExit("Qwen4 model file or backend credential is missing.")

    Path(os.environ["HOME"]).mkdir(parents=True, exist_ok=True)
    args = [
        STRATA, "launch", "--no-tui", "--access", "lan", "--port", "8080",
        "--api-key-env", "STRATA_LAUNCH_KEY", "--save-preset", MODEL_ID,
        "--family", "qwen4-35b-a3b", "--model", PACK, "--model-path", str(pack_file),
        "--data-dir", "/data/Strata-data", "--context", str(CONTEXT),
        "--parallel", "1", "--kv", "int8", "--ple", "q4", "--vision", "off",
        "--mtp", "off", "--drafting", "off", "--tune", "skip",
    ]
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    launch = subprocess.Popen(args)
    try:
        while not stopping:
            try:
                if launch.wait(timeout=1):
                    raise SystemExit("Strata launch failed.")
                break
            except subprocess.TimeoutExpired:
                continue

        # The launcher returns after starting its background server.
        missed_checks = 0
        while not stopping:
            if backend_is_alive():
                missed_checks = 0
            elif not stopping:
                missed_checks += 1
                if missed_checks >= 3:
                    raise SystemExit("Strata failed three consecutive health checks.")
            for _ in range(10):
                if stopping:
                    break
                time.sleep(1)
    finally:
        if launch.poll() is None:
            launch.send_signal(signal.SIGINT)
            try:
                launch.wait(timeout=25)
            except subprocess.TimeoutExpired:
                launch.terminate()
        subprocess.run(
            [STRATA, "launch", "--stop", "--preset", MODEL_ID],
            timeout=30, check=False,
        )


if __name__ == "__main__":
    if sys.argv[1:] == ["--ready"]:
        sys.exit(0 if ready() else 1)
    serve()
