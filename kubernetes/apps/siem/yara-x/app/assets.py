"""Fetch public archives in the setup Job. Install verified bytes offline in the worker."""
import hashlib
import io
import os
from pathlib import Path
import re
import sys
import tarfile
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit
import zipfile

# renovate: datasource=github-release-attachments depName=VirusTotal/yara-x
VERSION = 'v1.25.0'
ARCHIVE = 'd41f47bf8f22fd68c70ca4d72c1d26276a81b247b23afb48acc19944ac2a3cd8'
CORE = "9c94e3ef2c8308a09574737f51d1a8bb372d52424cb8b9f34a97f57a02b6b72c"
PACK = "c340a8a0b7593f6a3cc88d70c2402b63df42d8394d18c0b7ffe650800da547fb"
SOURCES = {
    ARCHIVE: f"VirusTotal/yara-x/releases/download/{VERSION}/yara-x-{VERSION}-x86_64-unknown-linux-gnu.tar.gz",
    CORE: "YARAHQ/yara-forge/releases/download/20261227/yara-forge-rules-core.zip",
}
CACHE = Path("/cache")
DEST = Path("/engine")
BASE = Path(__file__).parent
LIMIT = 32 * 1024**2


class ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if url.scheme != "https" or url.netloc not in {"github.com", "release-assets.githubusercontent.com"}:
            raise ValueError("unexpected release host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def verified(stream, digest):
    data = stream.read(LIMIT + 1)
    if len(data) > LIMIT or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("unrecognized artifact")
    return data


def fetch():
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), ReleaseRedirect())
    for digest, url in SOURCES.items():
        with client.open("https://github.com/" + url, timeout=60) as response:
            data = verified(response, digest)
        with tempfile.NamedTemporaryFile(dir=CACHE, delete=False) as tmp:
            tmp.write(data)
        os.replace(tmp.name, CACHE / digest)
    # This PVC contains disposable archives only. Bound growth across upgrades.
    for path in CACHE.iterdir():
        if re.fullmatch("[0-9a-f]{64}", path.name) and path.name not in SOURCES:
            path.unlink()


def cached(digest):
    for _ in range(60):
        try:
            with (CACHE / digest).open("rb") as f:
                return io.BytesIO(verified(f, digest))
        except FileNotFoundError:
            time.sleep(3)
    raise TimeoutError("archive not staged")


def rules():
    # Preserve original notices and rule text. Require byte equality with the reviewed pilot.
    with zipfile.ZipFile(cached(CORE)) as z:
        with z.open("packages/core/yara-rules-core.yar") as f:
            data = f.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("oversized rule source")
    selected = set((BASE / "selection.txt").read_text().splitlines())
    parts = []
    for group in data.decode().replace("\r\n", "\n").split(" * Repository Name: ")[1:]:
        header, body = group.split(" */", 1)
        matches = [rule for rule in re.findall(r"^rule .*?^\}", body, re.M | re.S)
                   if rule.split()[1] in selected]
        if matches:
            parts.append("/*\n * Repository Name: " + header + " */")
            parts.extend(matches)
    result = ("\n\n".join(parts) + "\n\n").encode() + (BASE / "media.yar").read_bytes()
    if hashlib.sha256(result).hexdigest() != PACK:
        raise ValueError("unexpected rule selection")
    return result


def install():
    with tarfile.open(fileobj=cached(ARCHIVE), mode="r:gz") as tar:
        member = tar.getmember("yr")
        if not member.isfile() or not 0 < member.size <= 80 * 1024**2:
            raise ValueError("invalid binary")
        binary = tar.extractfile(member).read()
    for name, data, mode in [("yr", binary, 0o500), ("pilot.yar", rules(), 0o400)]:
        path = DEST / name
        path.unlink(missing_ok=True)
        # Init containers retry against the same emptyDir after an interruption.
        path.unlink(missing_ok=True)
        path.write_bytes(data)
        path.chmod(mode)


if __name__ == "__main__":
    try:
        {"fetch": fetch, "install": install}[sys.argv[1]]()
    except Exception as exc:
        # GitHub redirects can include signed query strings.
        sys.exit("artifact setup failed: " + type(exc).__name__)
