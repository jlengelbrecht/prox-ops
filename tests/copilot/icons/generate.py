"""Subset locked Iconify data using the pinned stock frontend, without running it."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET

import yaml

HERE = Path(__file__).resolve().parent
PILOT = HERE.parents[2] / "kubernetes/apps/siem/copilot"
ASSET = PILOT / "access/copilot-icons.js"
DATA = HERE / "node_modules/@iconify/json"
# CoPilot remaps the first four legacy names. Use the Carbon prohibition
# symbol for the remaining missing name on the unavailable status screen.
CARBON = {"bug": "debug", "compliance": "rule", "dry-weather": "play-outline",
          "virus-scan": "scan-alt", "unavailable": "misuse"}


def frontend(runtime, dest):
    spec = yaml.safe_load((PILOT / "app/statefulset.yaml").read_text())
    containers = spec["spec"]["template"]["spec"]["containers"]
    image, = (c["image"] for c in containers if c["name"] == "frontend")
    if not re.fullmatch(r"ghcr.io/socfortress/copilot-frontend:[\w.-]+@sha256:[0-9a-f]{64}", image):
        raise ValueError("Expected a digest-pinned upstream CoPilot frontend")
    cid = subprocess.check_output([runtime, "create", "--network=none", image], text=True).strip()
    try:
        subprocess.run([runtime, "cp", f"{cid}:/var/www/copilot/.", str(dest)], check=True)
    finally:
        subprocess.run([runtime, "rm", cid], check=True, stdout=subprocess.DEVNULL)


def check_icon(icon):
    # Iconify inserts the SVG fragment into the DOM. Review new SVG features
    # explicitly when updating the icon data dependency.
    tags = {"path", "g", "circle", "animateTransform", "animate", "defs", "linearGradient", "stop"}
    attrs = set(("fill d fill-rule clip-rule stroke stroke-linecap stroke-width cx cy r "
                 "stroke-linejoin opacity attributeName dur from repeatCount to type transform "
                 "id begin calcMode keySplines values additive stroke-miterlimit x1 x2 y1 y2 "
                 "offset stop-color stop-opacity").split())
    if set(icon) - {"body", "width", "height", "left", "top", "rotate", "hFlip", "vFlip", "hidden"}:
        raise ValueError("Unexpected icon properties")
    root = ET.fromstring("<svg>" + icon["body"] + "</svg>")
    for node in root.iter():
        if node is root:
            continue
        if node.tag not in tags or node.attrib.keys() - attrs:
            raise ValueError("Unexpected SVG element or attribute")
        if node.get("attributeName") not in {None, "opacity", "transform", "r", "stroke-width"}:
            raise ValueError("Unexpected animation target")
        for value in node.attrib.values():
            if "url" in value.lower() and not re.fullmatch(r"url\(#[\w-]+\)", value):
                raise ValueError("Only local SVG references are allowed")


def generate(web):
    collections = json.loads((DATA / "collections.json").read_text())
    notices = (HERE / "NOTICES.txt").read_text()
    names = defaultdict(set)
    preload = False
    for asset in (web / "assets").rglob("*.js"):
        code = asset.read_text()
        preload |= "IconifyPreload" in code
        for prefix, name in re.findall(r"""["'`]([a-z0-9-]+):([a-z0-9-]+)["'`]""", code):
            if prefix in collections:
                names[prefix].add(name)
    if not preload or "<head>" not in (web / "index.html").read_text():
        raise ValueError("Review upstream HTML and Iconify preload support")
    if not {"trash-can", "add", "rule-locked"} <= names["carbon"]:
        raise ValueError("Review upstream SSO controls")
    sets = []
    for prefix in sorted(names):
        source = json.loads((DATA / "json" / f"{prefix}.json").read_text())
        info = collections[prefix]
        credit = f"{prefix} {info['license']['spdx']} {info['author']['name']} {info['author']['url']}"
        if credit not in notices.splitlines():
            raise ValueError(f"Review icon credits and license for {prefix}")
        icons = {}
        for name in sorted(names[prefix]):
            key = CARBON.get(name, name) if prefix == "carbon" else name
            icons[name] = source["icons"][key]
            check_icon(icons[name])
        sets.append({"prefix": prefix, "width": source.get("width", 16),
                     "height": source.get("height", 16), "icons": icons})
    if "*/" in notices:
        raise ValueError("Unexpected comment terminator in notices")
    return "/*\n" + notices + "*/\nwindow.IconifyPreload = " + json.dumps(sets, indent=2, sort_keys=True) + ";\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", choices=("docker", "podman"), default="podman")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        frontend(args.runtime, Path(tmp))
        expected = generate(Path(tmp))
    if args.write:
        ASSET.write_text(expected)
    elif ASSET.read_text() != expected:
        raise SystemExit("CoPilot icons changed. Run tests/copilot/icons/generate.py --write and review the SVG diff.")
    print("CoPilot offline icon data matches the pinned frontend and locked icon sets.")
