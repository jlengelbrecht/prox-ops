"""Ask Qwen4 to fix a reproducible Flux diff-comment bug using source reads."""

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path


API = "http://127.0.0.1:8080/v1"
CONTEXT = 1_048_576
PRESET = "benchmark-balanced-coding"
FILES = {
    "scripts/flate/render_comment.py": "coding-render-comment.txt",
    ".github/workflows/flux-local.yaml": "coding-flux-workflow.txt",
}
TASK = """Fix the UTF-8 truncation in the Flux Local PR diff comment. The workflow's
55,000-byte cutoff can split a multibyte character and emit invalid UTF-8.
Read both relevant files. Add a standard-library-only mode to render_comment.py
with the interface: python3 -I SCRIPT --truncate-utf8 MAX_BYTES < input > output.
This mode must emit the longest valid prefix of a valid UTF-8 input within the
byte budget, preserving all content including newlines when it fits. Accept a
zero budget and reject a negative budget. Keep the normal two-render comparison
behavior. Use the new mode for the workflow's comment truncation and preserve
the existing truncation note, error reporting, and full comparison artifact.
Submit only the two file edits using submit_edits. Every old string must match
exactly once, and multiple edits to a file are applied in order."""
TOOLS = [
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read the renderer or the relevant workflow excerpt verbatim.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "enum": list(FILES)},
        }, "required": ["path"]},
    }},
    {"type": "function", "function": {
        "name": "submit_edits",
        "description": "Submit the patch for independent scoring using exact text replacements.",
        "parameters": {"type": "object", "properties": {
            "edits": {"type": "array", "items": {"type": "object", "properties": {
                "path": {"type": "string", "enum": list(FILES)},
                "old": {"type": "string"},
                "new": {"type": "string"},
            }, "required": ["path", "old", "new"]}},
        }, "required": ["edits"]},
    }},
]


def request(path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(API + path, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=240) as response:
        return json.load(response)


def validate_edits(edits, sources):
    if not isinstance(edits, list) or not 2 <= len(edits) <= 12:
        raise ValueError("Submit 2–12 edits across both files.")
    changed = dict(sources)
    for edit in edits:
        path, old, new = edit["path"], edit["old"], edit["new"]
        if len(old) > 8000 or len(new) > 8000 or not old or changed[path].count(old) != 1:
            raise ValueError("Each edit needs a unique, nonempty old string and at most 8,000 characters.")
        changed[path] = changed[path].replace(old, new, 1)
    if any(changed[path] == sources[path] for path in sources):
        raise ValueError("Submit an effective change to each file.")


def run_task(model, sources):
    messages = [{"role": "user", "content": TASK}]
    for turn in range(1, 9):
        started = time.monotonic()
        reply = request("/chat/completions", {
            "model": model,
            "messages": messages,
            "tools": TOOLS,
            "tool_choice": "auto",
            "temperature": 0,
            "max_tokens": 4096,
            "chat_template_kwargs": {"enable_thinking": False},
        })
        choice = reply["choices"][0]
        message = choice["message"]
        calls = message.get("tool_calls") or []
        print(json.dumps({
            "turn": turn,
            "seconds": round(time.monotonic() - started, 2),
            "prompt_tokens": reply["usage"]["prompt_tokens"],
            "completion_tokens": reply["usage"]["completion_tokens"],
            "tool_calls": [call["function"]["name"] for call in calls],
        }), flush=True)
        if not calls:
            messages.extend((message, {"role": "user", "content": "Continue using the provided tools."}))
            continue
        messages.append(message)
        for call in calls:
            function = call["function"]
            try:
                params = json.loads(function["arguments"])
                if function["name"] == "read_file":
                    output = sources[params["path"]]
                elif function["name"] == "submit_edits":
                    edits = params["edits"]
                    validate_edits(edits, sources)
                    print(json.dumps({"candidate_edits": edits}), flush=True)
                    return
                else:
                    output = "Unknown tool."
            except (KeyError, ValueError, TypeError) as error:
                output = f"Invalid tool input: {error}"
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})
    raise RuntimeError("The model did not submit an applicable two-file patch within eight turns.")


def main():
    Path(os.environ["HOME"]).mkdir(parents=True, exist_ok=True)
    directory = Path(__file__).parent
    sources = {path: (directory / name).read_text() for path, name in FILES.items()}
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
        model = request("/models")["data"][0]
        reported = model["context_length"]
        print(json.dumps({
            "reported_context": reported, "ready_seconds": round(time.monotonic() - started, 2),
        }), flush=True)
        if reported != CONTEXT:
            raise RuntimeError(f"Expected {CONTEXT} context tokens, got {reported}")
        run_task(model["id"], sources)
    finally:
        subprocess.run(["strata", "launch", "--stop", "--preset", PRESET], timeout=45, check=False)


if __name__ == "__main__":
    main()
