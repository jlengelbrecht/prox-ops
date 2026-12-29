"""Advisory scanner for one synthetic media stream. Never authorizes a release."""
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

MAX_BYTES = 3 * 1024**3


def inspect(stream, expected):
    # A missing or skipped scan can exit zero. Require an independent rule
    # matching the sealed input's length and whole-file digest in the same scan.
    with tempfile.TemporaryDirectory(dir="/tmp") as work:
        target = Path(work) / "input"
        sha = hashlib.sha256()
        size = 0
        with target.open("xb") as out:
            while data := stream.read(1024**2):
                size += len(data)
                if size > MAX_BYTES:
                    raise ValueError("limit")
                sha.update(data)
                out.write(data)
        if not size or sha.hexdigest() != expected:
            raise ValueError("receipt")
        target.chmod(0o400)
        control = Path(work) / "receipt.yar"
        control.write_text(
            'import "hash"\nrule WholeInput { condition: '
            f'filesize == {size} and hash.sha256(0, filesize) == "{expected}" }}\n'
        )
        run = subprocess.run(
            ["/engine/yr", "scan", "--threads", "1", "--timeout", "150",
             "--disable-console-logs", "--output-format=ndjson",
             "/engine/pilot.yar", str(control), str(target)],
            capture_output=True, timeout=180, check=True,
        )
        record = json.loads(run.stdout)
        names = [rule["identifier"] for rule in record["rules"]]
        if (run.stderr or record["path"] != str(target) or "WholeInput" not in names
                or len(set(names)) != len(names)):
            raise ValueError("incomplete")
        return sorted(set(names) - {"WholeInput"})


def self_test():
    named = io.BytesIO()
    with gzip.GzipFile(filename="control.txt", fileobj=named, mode="wb", mtime=0) as gz:
        gz.write(b"synthetic")
    trailer = io.BytesIO()
    trailer.write(b"synthetic prefix")
    with zipfile.ZipFile(trailer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("control.txt"), b"synthetic")
    for data, expected in [
        (b"synthetic media control" * 4, []),
        (b"%PDF-" + bytes(64), ["Media_Unexpected_Document"]),
        (named.getvalue(), ["Media_Unexpected_Archive"]),
        (trailer.getvalue(), ["Media_Unexpected_Zip_Trailer"]),
    ]:
        if inspect(io.BytesIO(data), hashlib.sha256(data).hexdigest()) != expected:
            raise RuntimeError("control")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--self-test"]:
            self_test()
        else:
            digest, = sys.argv[1:]
            hits = inspect(sys.stdin.buffer, digest)
            print(json.dumps({"result": "review" if hits else "no-hit", "rules": hits}))
            sys.exit(1 if hits else 0)
    except Exception:
        print('{"result":"incomplete"}')
        sys.exit(2)
