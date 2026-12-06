"""Compare two Qwen4 packs on the same GPU and Strata build."""

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path


API = "http://127.0.0.1:8080/v1"
MODELS = "/data/Strata-data/models/qwen4-35b-a3b"
BUILD = ("balanced", "ultra")[int(os.environ["JOB_COMPLETION_INDEX"])]


def request(path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    http_request = urllib.request.Request(
        API + path, data=data, headers={"Content-Type": "application/json"}
    )
    return urllib.request.urlopen(http_request, timeout=180)


def gpu_memory():
    values = {}
    for card in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
        try:
            if (card / "device/vendor").read_text().strip() != "0x1002":
                continue
            for name in ("used", "total"):
                value = int((card / f"device/mem_info_vram_{name}").read_text())
                values[f"vram_{name}_mib"] = value // 2**20
            return values
        except (OSError, ValueError):
            continue
    return values


def measure(model, prompt, label):
    started = time.monotonic()
    first_token = None
    final_usage = None
    with request("/chat/completions", {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 128,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
        "chat_template_kwargs": {"enable_thinking": False},
    }) as response:
        for line in response:
            if not line.startswith(b"data: "):
                continue
            data = line[6:].strip()
            if data == b"[DONE]":
                break
            chunk = json.loads(data)
            if chunk.get("usage"):
                final_usage = chunk["usage"]
            for choice in chunk.get("choices", []):
                delta = choice.get("delta", {})
                if first_token is None and (delta.get("content") or delta.get("reasoning_content")):
                    first_token = time.monotonic()
    elapsed = time.monotonic() - started
    if first_token is None or not final_usage or not final_usage["completion_tokens"]:
        raise RuntimeError(f"{BUILD} did not finish the streamed {label} test")
    print(json.dumps({
        "build": BUILD,
        "test": label,
        "first_token_seconds": round(first_token - started, 2),
        "elapsed_seconds": round(elapsed, 2),
        "prompt_tokens": final_usage["prompt_tokens"],
        "completion_tokens": final_usage["completion_tokens"],
        "completion_tokens_per_second_including_prefill": round(
            final_usage["completion_tokens"] / elapsed, 2
        ),
        **gpu_memory(),
    }), flush=True)


def main():
    Path(os.environ["HOME"]).mkdir(parents=True, exist_ok=True)
    model_file = f"{MODELS}/Qwen4-35B-A3B-{BUILD.capitalize()}.strata"
    if not Path(model_file).is_file():
        raise RuntimeError(f"{BUILD} model pack is missing")

    start = time.monotonic()
    command = [
        "strata", "launch", "--no-tui", "--access", "local", "--port", "8080",
        "--family", "qwen4-35b-a3b", "--model", BUILD,
        "--context", "32k", "--parallel", "1", "--kv", "int8", "--ple", "q4",
        "--vision", "off", "--drafting", "off", "--tune", "skip",
        "--data-dir", "/data/Strata-data", "--save-preset", f"benchmark-{BUILD}",
    ]
    try:
        subprocess.run(command, check=True, timeout=480)
        with request("/models") as response:
            model = json.load(response)["data"][0]["id"]
        print(json.dumps({"build": BUILD, "ready_seconds": round(time.monotonic() - start, 2),
                          **gpu_memory()}), flush=True)
        measure(model, "Write a numbered list of 100 ideas for improving a workshop.", "short")
        background = " ".join(
            f"Project {i} uses a dedicated queue for build and validation jobs."
            for i in range(512)
        )
        measure(model, background + "\nList 100 ways to improve this system, one per line.",
                "long")
    finally:
        subprocess.run(["strata", "launch", "--stop"], timeout=45, check=False)


if __name__ == "__main__":
    main()
