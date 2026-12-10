#!/usr/bin/env python3
"""Checksum-bound overlay of the Hermes dashboard bundle (init container).

The pinned Hermes release drops the Hindsight `api_url`/`api_key` fields
from the Plugins-page save and setup requests in Local External mode: the
schema declares both keys once per mode, the page looks the key up with
`find()`, gets the hidden Cloud row and filters the field out. Upstream
issue #96691; no released image carries a fix. The correction is one
minified token in one chunk: a key stays in the request when ANY schema row
with that key is visible for the current values.

This script runs in an init container from the same image digest as the
dashboard. It copies the image's web_dist to an emptyDir that the dashboard
serves through the image-supported HERMES_WEB_DIST override. Only when every
pin below matches the copied bytes does it apply the correction and rename
the touched chunks, so browsers holding the old copy (assets are served
`Cache-Control: immutable` for a year) fetch the new one on an ordinary
reload: index.html (served no-store) names the entry chunk, the entry chunk
names the lazy page chunks, and several chunks import the entry again.

Any pin mismatch (an image bump, a different bundle) leaves an unmodified
copy in place, logs a WARNING and records the reason in a status file kept
next to - never inside - the served directory. Hermes then runs the upstream
bundle and the Hindsight save defect is simply back until the pins are
refreshed or the overlay is removed. The pins are coupled to the image tag
in hermes.yaml: a bump must re-pin or drop this file.

Stdlib only, no network, no bytecode written. Exit 0 when applied and when
passing through; exit 1 only when no usable dist can be produced at all
(no index.html in the source, an output path that is not this script's own).

Environment:
  HERMES_WEB_DIST_SRC  image dist (default /opt/hermes/hermes_cli/web_dist)
  WEB_DIST_ROOT        emptyDir root (default /opt/web-dist); the served copy
                       is <root>/dist and the status file <root>/status.json
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

# ---- Pins for docker.io/nousresearch/hermes-agent:v1.0.0 -----------------
# linux/amd64 manifest sha256:f990faa486dcc365a8ac2e7751059926aab05c20780c3d13c802895a913a0eb7
IMAGE_TAG = "v1.0.0"
# Suffix added to every renamed chunk; bump it when the correction changes on
# the same base image so caches refresh again.
GENERATION = "hh1"

# Chunk carrying the defect (web/src/pages/PluginsPage.tsx onSaveMemoryProvider
# and currentVisibleMemoryValues, both `memoryConfig?.fields.find(...)`).
TARGET = "assets/PluginsPage-vSg2izze.js"
TARGET_SHA256 = "33f7c3e37535676446aaf580b1b3120387433875fd3d19f09aa42ea3d8b7f75b"
# Minified `const field = memoryConfig?.fields.find(c => c.key === key);
# return field ? fieldIsVisible(field, memoryValues) : true`, present at the
# save site and the setup site.
OLD = "de?.fields.find(t=>t.key===e);return!t||K(t,pe)"
OLD_COUNT = 2
# `const rows = memoryConfig?.fields.filter(c => c.key === key) ?? [];
# return rows.length === 0 || rows.some(row => fieldIsVisible(row, memoryValues))`
NEW = "de?.fields.filter(t=>t.key===e);return!t?.length||t.some(r=>K(r,pe))"
PATCHED_SHA256 = "4a15a0f10bd09f47b14a740a9566a440d54516fd553c40be7c295bf9022bb259"

# Rename cascade for immutable asset URLs. Every rewritten file and
# each reference count is tied to this image's legacy dashboard bundle.
ENTRY = "assets/index-C1bPOmiM.js"
SESSIONS = "assets/SessionsPage-iNuD_Lg8.js"
PAGE_HEADER = "assets/usePageHeader-DetEhhFi.js"
INDEX_HTML = "index.html"
PINNED_SHA256 = {
    TARGET: TARGET_SHA256,
    ENTRY: "4fea18cb5ad1294960942fab3ac1ee76076af8892f6b2f7d62704405a965eac0",
    INDEX_HTML: "009903785533980a5be631c25ef69d54da3df5a92276d5159225ff10dc2ce475",
    "assets/AnalyticsPage-DBdkai5z.js": "ad16562c7f667579629ad0a0c0f5dfc74f6b044a51f2b67d388de361e01e00fe",
    "assets/ChannelsPage-DVfvLv--.js": "0423cdf31088ecc8fd766273cc0d1f2f2ec67cd4762516c0d23072f34ea7e914",
    "assets/ChatPage-COAZNwhB.js": "cc016e065fe96dd58a6a204fd94e3ae90f1ad274a3456c28c6f52210d8c6adf2",
    "assets/ConfigPage-BhO4f0Rx.js": "95817100cf29ec122bd97f603e3bd69d5861acadeb302ca1a13c276d9f662cb9",
    "assets/CronPage-DU3uji3H.js": "5910b63e1d7ee8f1bd9867bd1e2d21963df7ba4c51e6b2a2c56170d74e32f70b",
    "assets/DocsPage-CKY_v3Nz.js": "7c7bcc20dda039740bb4be727cbb98d6c07f465c4aa33ffb684dc71501e4fd7c",
    "assets/EnvPage-B70W_RQS.js": "d7db747f4d00b396f9d9f8ccebad351cb0fbe60e941d8c517cb9623f3634a9fe",
    "assets/FilesPage-DYX099ZY.js": "f4d6f583659e176ce28be0cdd06288c26d048d30aea6fa52096982debf68ba6b",
    "assets/LogsPage-DCAfBRJX.js": "61b8ad3286381e3820fcfcfb8863ae0a9ff5710449e8ae4c80a7198de5070843",
    "assets/McpPage-DbC1mWd7.js": "7bbbcc4109cc6331a2501375e0b1c289597f0ccffe8269d55921ff34d9d49e3f",
    "assets/ModelsPage-gEYrHqMn.js": "dbdfb20945c08f528e6e4aab46092c9c7b055747319de2dc7a026702e2703cbb",
    "assets/PairingPage-BCYESYjN.js": "f88f6b60eadf33fb3c25569820728585aae025c681a86143830b2f7b3ab07fba",
    "assets/ProfilesPage-BGd72-x4.js": "1917d945ca227961712a83d9e0ac1693c95b263fb6851d0ff053b110ec05fa5a",
    SESSIONS: "4b8a5233fb00d3f41c754c8d5b8e05a07c1aba0d015352b394ee1b1469f926d6",
    "assets/SkillsPage-DxrvoXKh.js": "83d0b2aff1b28af50db06c99b9c200a0c7ca9c0eab58b65e078f2d548e81d53f",
    "assets/SystemPage-BS-NbVB6.js": "90193036df9fea47fc6a6815951fa90515e35b70bdc3b3f22ada36920b320d86",
    "assets/WebhooksPage-C5E1hPO_.js": "66737877ac989435270dc4db1f2b9fb50a32f90e91ce8136e42d3418fcf64e24",
    PAGE_HEADER: "ee0a24b865bdff0b11d43018c820a13740f067998d6af3532e493f1f61129f56",
}
# Each lazy page appears in the entry's preload map and dynamic import.
PAGES = tuple(rel for rel in PINNED_SHA256 if rel not in (ENTRY, PAGE_HEADER, INDEX_HTML))
REFS = {
    ENTRY: {
        "assets/AnalyticsPage-DBdkai5z.js": 1,
        "assets/ChatPage-COAZNwhB.js": 1,
        "assets/ConfigPage-BhO4f0Rx.js": 1,
        "assets/CronPage-DU3uji3H.js": 1,
        "assets/DocsPage-CKY_v3Nz.js": 1,
        "assets/EnvPage-B70W_RQS.js": 1,
        "assets/FilesPage-DYX099ZY.js": 1,
        "assets/LogsPage-DCAfBRJX.js": 1,
        "assets/ModelsPage-gEYrHqMn.js": 1,
        TARGET: 1,
        "assets/ProfilesPage-BGd72-x4.js": 1,
        SESSIONS: 1,
        "assets/SkillsPage-DxrvoXKh.js": 1,
        "assets/SystemPage-BS-NbVB6.js": 1,
        PAGE_HEADER: 1,
        INDEX_HTML: 1,
    },
    PAGE_HEADER: {
        "assets/AnalyticsPage-DBdkai5z.js": 1,
        "assets/ChannelsPage-DVfvLv--.js": 1,
        "assets/ChatPage-COAZNwhB.js": 1,
        "assets/ConfigPage-BhO4f0Rx.js": 1,
        "assets/CronPage-DU3uji3H.js": 1,
        "assets/DocsPage-CKY_v3Nz.js": 1,
        "assets/EnvPage-B70W_RQS.js": 1,
        "assets/FilesPage-DYX099ZY.js": 1,
        "assets/LogsPage-DCAfBRJX.js": 1,
        "assets/McpPage-DbC1mWd7.js": 1,
        "assets/ModelsPage-gEYrHqMn.js": 1,
        "assets/PairingPage-BCYESYjN.js": 1,
        TARGET: 1,
        "assets/ProfilesPage-BGd72-x4.js": 1,
        SESSIONS: 1,
        "assets/SkillsPage-DxrvoXKh.js": 1,
        "assets/WebhooksPage-C5E1hPO_.js": 1,
        ENTRY: 1,
    },
    **{page: {ENTRY: 2} for page in PAGES},
}
RENAMED = tuple(REFS)
TEXT_SUFFIXES = {".js", ".css", ".html"}
# How the bundle names its own assets: `./chunk.js` imports inside chunks,
# `assets/chunk.js` in the preload manifest and `/assets/...` in index.html.
ASSET_REF = re.compile(r"(?:\./|/?assets/)([A-Za-z0-9_.-]+\.(?:js|css|woff2))")

DEFAULT_SRC = "/opt/hermes/hermes_cli/web_dist"
DEFAULT_ROOT = "/opt/web-dist"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def renamed(rel: str) -> str:
    p = Path(rel)
    return str(p.with_name(f"{p.stem}.{GENERATION}{p.suffix}"))


class Skip(Exception):
    """The overlay does not apply to this bundle; serve it unchanged."""


def patch(dist: Path) -> dict:
    """Compute the corrected files for an unmodified copy at *dist*.

    Reads only; returns {relative path: text} for every file to (re)write
    plus the list of files to remove. Raises Skip with the reason when any
    pin, count or reference check fails, before anything is written.
    """
    missing = [rel for rel in PINNED_SHA256 if not (dist / rel).is_file()]
    if missing:
        raise Skip("pinned file missing: " + ", ".join(missing))
    raw = {rel: (dist / rel).read_bytes() for rel in PINNED_SHA256}
    for rel, want in PINNED_SHA256.items():
        if sha256(raw[rel]) != want:
            raise Skip(f"{rel} sha256 mismatch (image bump? re-pin or drop the overlay)")
    text = {rel: data.decode("utf-8") for rel, data in raw.items()}

    found = text[TARGET].count(OLD)
    if found != OLD_COUNT:
        raise Skip(f"{TARGET} has {found} save-filter sites, expected {OLD_COUNT}")
    text[TARGET] = text[TARGET].replace(OLD, NEW)

    for old_rel, holders in REFS.items():
        old_name, new_name = Path(old_rel).name, Path(renamed(old_rel)).name
        for holder, count in holders.items():
            have = text[holder].count(old_name)
            if have != count:
                raise Skip(f"{holder} names {old_name} {have}x, expected {count}")
            text[holder] = text[holder].replace(old_name, new_name)

    if sha256(text[TARGET].encode("utf-8")) != PATCHED_SHA256:
        raise Skip("patched chunk sha256 mismatch")

    # The served tree as it will look: every text file, with the renamed ones
    # under their new names and the old names gone.
    served = {}
    for path in dist.rglob("*"):
        if path.is_file() and path.suffix in TEXT_SUFFIXES:
            rel = path.relative_to(dist).as_posix()
            if rel not in text:
                served[rel] = path.read_text(encoding="utf-8", errors="replace")
    served[INDEX_HTML] = text[INDEX_HTML]
    for rel in RENAMED:
        served[renamed(rel)] = text[rel]
    stale = {Path(rel).name for rel in RENAMED}
    assets = {p.name for p in (dist / "assets").iterdir() if p.is_file()} - stale
    assets |= {Path(renamed(rel)).name for rel in RENAMED}
    for rel, body in served.items():
        for name in stale:
            if name in body:
                raise Skip(f"{rel} still references {name}")
        dangling = sorted({m.group(1) for m in ASSET_REF.finditer(body)} - assets)
        if dangling:
            raise Skip(f"{rel} references missing assets: {', '.join(dangling)}")

    return {
        "write": {INDEX_HTML: text[INDEX_HTML], **{renamed(rel): text[rel] for rel in RENAMED}},
        "remove": list(RENAMED),
        "patched_sha256": sha256(text[TARGET].encode("utf-8")),
    }


def main(src: Path, root: Path) -> int:
    dist, staging, status_path = root / "dist", root / "dist.new", root / "status.json"
    status = {"image_tag": IMAGE_TAG, "generation": GENERATION, "applied": False, "reason": ""}

    if not (src / INDEX_HTML).is_file():
        print(f"ERROR: no index.html in source dist {src}", file=sys.stderr)
        return 1
    src, root = src.resolve(), root.resolve()
    # Only this script's own output is ever removed: the root must be a real
    # directory that neither contains nor lives inside the source dist.
    if root == Path("/") or not root.is_dir() or src == root or src in root.parents or root in src.parents:
        print(f"ERROR: refusing to manage {root} (source dist {src})", file=sys.stderr)
        return 1

    # Re-entry (a restarted pod keeps its emptyDir): rebuild from the image
    # copy so the result never depends on a previous run.
    for own in (staging, dist):
        if own.is_dir():
            shutil.rmtree(own)
    shutil.copytree(src, staging)

    try:
        plan = patch(staging)
    except Skip as why:
        status["reason"] = str(why)
        print(f"WARNING: web_dist patch NOT applied ({why}); serving the image bundle unchanged",
              file=sys.stderr)
    else:
        for rel, body in plan["write"].items():
            (staging / rel).write_text(body, encoding="utf-8")
        for rel in plan["remove"]:
            (staging / rel).unlink()
        status.update(applied=True, target=renamed(TARGET), entry=renamed(ENTRY),
                      patched_sha256=plan["patched_sha256"])
        print(f"web_dist patch {GENERATION} applied for {IMAGE_TAG}: {renamed(TARGET)}")

    # Publish the complete tree in one step; the dashboard only ever sees a
    # whole copy, patched or not.
    os.rename(staging, dist)
    status_path.write_text(json.dumps(status, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(os.environ.get("HERMES_WEB_DIST_SRC", DEFAULT_SRC)),
                  Path(os.environ.get("WEB_DIST_ROOT", DEFAULT_ROOT))))
