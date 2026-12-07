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

# ---- Pins for docker.io/nousresearch/hermes-agent:v0.23.6 -----------------
# linux/amd64 manifest sha256:1baa7699ef3578af3292b740558f413459adb486b546192367da782877e7d547
IMAGE_TAG = "v0.23.6"
# Suffix added to every renamed chunk; bump it when the correction changes on
# the same base image so caches refresh again.
GENERATION = "hh1"

# Chunk carrying the defect (web/src/pages/PluginsPage.tsx onSaveMemoryProvider
# and currentVisibleMemoryValues, both `memoryConfig?.fields.find(...)`).
TARGET = "assets/PluginsPage-DbQ7TUoH.js"
TARGET_SHA256 = "12838a67f0d6fbbab0f802b48213aa541532967453c0e65c6c9fdfd6c64b6260"
# Minified `const field = memoryConfig?.fields.find(c => c.key === key);
# return field ? fieldIsVisible(field, memoryValues) : true`, present at the
# save site and the setup site.
OLD = "de?.fields.find(t=>t.key===e);return!t||K(t,pe)"
OLD_COUNT = 2
# `const rows = memoryConfig?.fields.filter(c => c.key === key) ?? [];
# return rows.length === 0 || rows.some(row => fieldIsVisible(row, memoryValues))`
NEW = "de?.fields.filter(t=>t.key===e);return!t?.length||t.some(r=>K(r,pe))"
PATCHED_SHA256 = "25e0bf1301d76a9a04f8876a5283a45314c379f41b58de09ae7401ecbf6e56cb"

# Rename cascade for cache safety. Every renamed file is pinned by sha256 and
# every holder must name it exactly the expected number of times.
ENTRY = "assets/index-CGgiTKfq.js"
SESSIONS = "assets/SessionsPage-DxeemZ1G.js"
PAGE_HEADER = "assets/usePageHeader-6mz-IpKe.js"
INDEX_HTML = "index.html"
# Every rewritten chunk gets a new URL, including lazy pages and the shared
# page-header chunk that import the entry or each other.
PINNED_SHA256 = {
    TARGET: TARGET_SHA256,
    ENTRY: "3b8e93cc0a9aa9c6a0bb811bfb47b64300fe15039f99d240971cd54498fad343",
    INDEX_HTML: "a11f1954b1122e132004b121addaa8e1af1f3bddbf988d8fff0fd5a7b6aff083",
    "assets/AnalyticsPage-BBG3cSG7.js": "c64774cd35f3cbbd5b67a26ce294fb814e4493ef0a8dc94de1f49aa3ad0c4404",
    "assets/ChannelsPage-4iQR4at3.js": "d64e55a442f076713d3b782ca02e12e4d0e2ec38bb90488959a3b1bfc4dcf637",
    "assets/ChatPage-Cz7xvBJ_.js": "4099cf779ff9f372a67090b2c6f0ae7f1d851dda9c3493abe52d1c913618d264",
    "assets/ConfigPage-Dch6JhPp.js": "36452069e934f6232a02a5a3d63d33657b547dbb0439ca87d9ea30901846921b",
    "assets/CronPage-DPS-sBgS.js": "00777d400ff6eba32115aaf79297a040611393efc46c426f5ec8458cd208c0c3",
    "assets/DocsPage-Bganwej-.js": "4be4befc171f3309c80e179f37a991bad9920f40a8549558c356693367aaa4cf",
    "assets/EnvPage-B2uWzzr3.js": "46b9d3098e0c09ced2d5e831002a3b8584ad60deaa2b6ccaa9b57402145c9184",
    "assets/FilesPage-BieEbunP.js": "8bda85a488a5825d06515a6a3931d5adb27029787bc364dbb0f303b7427d27fd",
    "assets/LogsPage-DyKdWjGA.js": "e3b580eecc7355ea534da58361b9a0b1f4a4a8c5decc60a6adcb00c6812248cb",
    "assets/McpPage-DhsXucSr.js": "4538adbae59885d7b3bb557b8da59e1116a3a75b63e30a4be7a8c4320730a73c",
    "assets/ModelsPage-qNuKtpGy.js": "7865cf468b5e1e4d896efa71f4250582dffb02986a8f6d2001a6441484309bb6",
    "assets/PairingPage-DX-r_Cid.js": "4796fc95b1366574833d005a3e996a042ddb4734a4440601c189163006271e35",
    "assets/ProfilesPage-DQipX0Ed.js": "9a095c6044c43afd8a92712d0b6f272a25db270492a37ec5d78f186f33fc784e",
    SESSIONS: "bb0a1a188c71a80425550cf195456a836e1e6aa2feb52d95d88d0a3b638a23aa",
    "assets/SkillsPage-BFYcvmTf.js": "1d150a9ae58b45403142c634f7b3d4a0fcfecddad22e49f4e845f23ac96473df",
    "assets/SystemPage-C4uO0OEk.js": "70d035dcdb42156720dab618e9fde009c2eb15a5ec20a0cce2e17fa78a87a8b4",
    "assets/WebhooksPage-DgV-ijNW.js": "400c4d274a909277ea01bb1ad871a2b2861867bb46797f43ce7247f2434a2451",
    PAGE_HEADER: "748f8a5d5947a0895b80864912b89cc76435ec7d40182f8a1a99ed1fb033cf01",
}
# Renamed file -> holder -> exact reference count. Each lazy page appears
# twice in the entry: in the preload map and its dynamic import.
PAGES = tuple(rel for rel in PINNED_SHA256 if rel not in (ENTRY, PAGE_HEADER, INDEX_HTML))
REFS = {
    ENTRY: {
        INDEX_HTML: 1,
        PAGE_HEADER: 1,
        "assets/AnalyticsPage-BBG3cSG7.js": 1,
        "assets/ChatPage-Cz7xvBJ_.js": 1,
        "assets/ConfigPage-Dch6JhPp.js": 1,
        "assets/CronPage-DPS-sBgS.js": 1,
        "assets/DocsPage-Bganwej-.js": 1,
        "assets/EnvPage-B2uWzzr3.js": 1,
        "assets/FilesPage-BieEbunP.js": 1,
        "assets/LogsPage-DyKdWjGA.js": 1,
        "assets/ModelsPage-qNuKtpGy.js": 1,
        TARGET: 1,
        "assets/ProfilesPage-DQipX0Ed.js": 1,
        SESSIONS: 1,
        "assets/SkillsPage-BFYcvmTf.js": 1,
        "assets/SystemPage-C4uO0OEk.js": 1,
    },
    PAGE_HEADER: {
        ENTRY: 1,
        "assets/AnalyticsPage-BBG3cSG7.js": 1,
        "assets/ChannelsPage-4iQR4at3.js": 1,
        "assets/ChatPage-Cz7xvBJ_.js": 1,
        "assets/ConfigPage-Dch6JhPp.js": 1,
        "assets/CronPage-DPS-sBgS.js": 1,
        "assets/DocsPage-Bganwej-.js": 1,
        "assets/EnvPage-B2uWzzr3.js": 1,
        "assets/FilesPage-BieEbunP.js": 1,
        "assets/LogsPage-DyKdWjGA.js": 1,
        "assets/McpPage-DhsXucSr.js": 1,
        "assets/ModelsPage-qNuKtpGy.js": 1,
        "assets/PairingPage-DX-r_Cid.js": 1,
        TARGET: 1,
        "assets/ProfilesPage-DQipX0Ed.js": 1,
        SESSIONS: 1,
        "assets/SkillsPage-BFYcvmTf.js": 1,
        "assets/WebhooksPage-DgV-ijNW.js": 1,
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
