"""Render a native Open Flow v0.1.0 Start → Approval graph."""
import json

FIELDS = {
    name: {"schema": {"type": kind}, "nullable": False}
    for name, kind in (("request_id", "string"), ("operation", "string"),
                       ("target", "string"), ("deadline", "number"))
}


def approval_edits():
    return [
        {"op": "node.add", "type": "start", "as": "start", "name": "Start",
         "config": {"inputDefs": FIELDS}},
        {"op": "node.add", "type": "approval", "as": "review", "name": "Review tool request",
         "prompt": "Review the operation, target and request ID before deciding. The deadline is Unix time in seconds.",
         "config": {"inputs": FIELDS},
         "inputs": {key: {"kind": "output", "node": "$start", "port": key} for key in FIELDS}},
        {"op": "edge.connect", "source": "$start", "target": "$review"},
    ]


if __name__ == "__main__":
    print(json.dumps(approval_edits(), indent=2))
