"""Verify a 1M window with a near-capacity request and positional retrieval."""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/strata/terminal/tools")
from strata_tokenizer import Tokenizer


API = "http://127.0.0.1:8080"
CONTEXT = 1_048_576
TARGET = 1_040_000
MIN_PROMPT = 1_030_000
MAX_OUTPUT = 128
PRESET = "benchmark-balanced-1m"
MODEL_DIR = Path("/data/Strata-data/models/qwen4-35b-a3b")
VALUES = ("MARBLE-4729", "COBALT-6813", "WILLOW-3597")
MARKERS = ("ALPHA", "BRAVO", "CHARLIE")
FILLER = (
    "Ordinary build record: the compiler completed and the unit tests were queued.\n",
    "Ordinary review record: the patch updated documentation and preserved the API.\n",
    "Ordinary deployment record: the runner packed the artifacts and sent the summary.\n",
    "Ordinary incident record: the team reproduced a timeout and collected diagnostics.\n",
)


def request(path, payload=None, timeout=30):
    data = None if payload is None else json.dumps(payload).encode()
    query = urllib.request.Request(
        API + path, data=data, headers={"Content-Type": "application/json"}
    )
    return urllib.request.urlopen(query, timeout=timeout)


def build_prompt(tokenizer):
    # The blank line at each section boundary keeps ordinary record lines separate
    # from the lookup values and instructions. The API reports the final count.
    sections = [
        FILLER[i] * (int(TARGET * fraction) // len(tokenizer.encode(FILLER[i])))
        for i, fraction in enumerate((0.05, 0.45, 0.45, 0.05))
    ]
    prompt = ["Read the records and retain the three labeled checkpoint values."]
    for section, name, value in zip(sections, MARKERS, VALUES):
        prompt.extend((section, f"Checkpoint {name} has exact value {value}."))
    prompt.extend((
        sections[-1],
        "Return only the exact checkpoint values for ALPHA, BRAVO, and CHARLIE "
        "in that order, separated by commas.",
    ))
    result = "\n\n".join(prompt)
    count = len(tokenizer.encode(result))
    if not MIN_PROMPT <= count <= CONTEXT - 2048:
        raise RuntimeError(f"Generated prompt is outside the target range: {count} tokens")
    print(json.dumps({"local_prompt_tokens": count, "request_bytes": len(result.encode())}), flush=True)
    return result


def measure(model, prompt):
    started = time.monotonic()
    first_token = None
    usage = None
    output = []
    finished = False
    with request("/v1/chat/completions", {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": MAX_OUTPUT,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
        "chat_template_kwargs": {"enable_thinking": False},
    }, timeout=3000) as response:
        for line in response:
            if not line.startswith(b"data: "):
                continue
            data = line[6:].strip()
            if data == b"[DONE]":
                finished = True
                break
            chunk = json.loads(data)
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices", []):
                content = choice.get("delta", {}).get("content")
                if content:
                    if first_token is None:
                        first_token = time.monotonic()
                    output.append(content)
    if not finished or first_token is None or not usage:
        raise RuntimeError("The 1M request did not complete with token accounting")
    matches = tuple(re.findall(r"\b[A-Z]+-[0-9]{4}\b", "".join(output).upper()))
    print(json.dumps({
        "prompt_tokens": usage["prompt_tokens"],
        "completion_tokens": usage["completion_tokens"],
        "first_token_seconds": round(first_token - started, 2),
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "checkpoints_match": matches == VALUES,
    }), flush=True)
    if not MIN_PROMPT <= usage["prompt_tokens"] <= CONTEXT - MAX_OUTPUT:
        raise RuntimeError("Server did not process the required near-1M prompt")
    if matches != VALUES:
        raise RuntimeError("Model did not return all three checkpoints in order")


def main():
    Path(os.environ["HOME"]).mkdir(parents=True, exist_ok=True)
    if not (MODEL_DIR / "Qwen4-35B-A3B-Balanced.strata").is_file():
        raise RuntimeError("Balanced pack is missing from the local model cache")
    prompt = build_prompt(Tokenizer.from_hf(MODEL_DIR / "tokenizer", pre="qwen4"))
    command = [
        "strata", "launch", "--no-tui", "--access", "local", "--port", "8080",
        "--family", "qwen4-35b-a3b", "--model", "balanced",
        "--context", str(CONTEXT), "--parallel", "1", "--kv", "int8", "--ple", "q4",
        "--vision", "off", "--mtp", "off", "--drafting", "off", "--tune", "skip",
        "--data-dir", "/data/Strata-data", "--save-preset", PRESET,
    ]
    started = time.monotonic()
    try:
        subprocess.run(command, check=True, timeout=480)
        with request("/v1/models") as response:
            model = json.load(response)["data"][0]
        reported = model["context_length"]
        print(json.dumps({
            "reported_context": reported,
            "ready_seconds": round(time.monotonic() - started, 2),
        }), flush=True)
        if reported != CONTEXT:
            raise RuntimeError(f"Expected {CONTEXT} context tokens; server reported {reported}")
        measure(model["id"], prompt)
    finally:
        subprocess.run(["strata", "launch", "--stop", "--preset", PRESET], timeout=45, check=False)


if __name__ == "__main__":
    main()
