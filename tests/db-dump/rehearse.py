"""Offline PostgreSQL upgrade rehearsal. All data and all database names are fixtures."""

import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import yaml

KUBE = Path(__file__).resolve().parents[2] / "kubernetes"
DUMP = KUBE / "components/db-dump"
VERIFY = KUBE / "apps/flux-system/authentik-restore/app/restore"
DOCKER_TIMEOUT = 90
FIXTURE_BUDGET = 3600


def images(manifest):
    spec = yaml.safe_load(manifest.read_text())["spec"]
    if "jobTemplate" in spec:
        spec = spec["jobTemplate"]["spec"]
    pod = spec["template"]["spec"]
    return {c["name"]: c["image"] for c in pod.get("initContainers", []) + pod["containers"]}


IMAGES = images(DUMP / "cronjob.yaml") | images(VERIFY / "job.yaml")
SCRIPTS = yaml.safe_load((DUMP / "configmap.yaml").read_text())["data"]
CHECK = (VERIFY / "verify.sh").read_text()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def docker(*args, data=b"", expect_error=None):
    result = subprocess.run(
        ["docker", *args], check=False, input=data, capture_output=True, timeout=DOCKER_TIMEOUT
    )
    if expect_error is not None:
        require(
            result.returncode != 0 and expect_error in result.stderr,
            f"expected {expect_error!r}, got {result.returncode}: {result.stderr!r}",
        )
    elif result.returncode:
        raise RuntimeError((result.stderr or result.stdout)[-1500:].decode(errors="replace"))
    return result.stdout


def container(name):
    # No published ports, host mounts, cluster credentials or production endpoints.
    return [
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        "1000:1000" if name == "backup" else "postgres",
        "--tmpfs=/dump:size=64m,mode=1777",
        "--tmpfs=/work:size=256m,mode=1777",
        "--tmpfs=/tmp:size=64m,mode=1777",
        "-w",
        "/work",
        "--entrypoint=/bin/sh",
    ]


@contextmanager
def running(*args):
    cid = docker("run", "--rm", "-d", *args).decode().strip()
    try:
        yield cid
    finally:
        docker("rm", "-f", cid)


@contextmanager
def fixture_shell(*args):
    # Budget from before startup. Leave time for a final command and cleanup,
    # while still expiring an orphan if the test runner dies.
    deadline = time.monotonic() + FIXTURE_BUDGET
    lifetime = FIXTURE_BUDGET + 2 * DOCKER_TIMEOUT
    with running(*args, "-c", f"exec sleep {lifetime}") as cid:

        def execute(*command, **kwargs):
            if time.monotonic() >= deadline:
                raise TimeoutError("fixture runtime budget exhausted")
            return docker("exec", "-i", cid, *command, **kwargs)

        yield execute


@contextmanager
def database():
    with fixture_shell(
        *container("dump")[2:],
        "-e",
        "PGHOST=/work",
        "-e",
        "PGDATA=/work/data",
        "-e",
        "PGUSER=postgres",
        IMAGES["dump"],
    ) as execute:

        def run(script, **kwargs):
            return execute("sh", "-euc", script, **kwargs)

        run("""
            initdb -U postgres --locale=C -E UTF8 --auth-local=trust --auth-host=reject >/dev/null
            pg_ctl -w -l /work/server.log -o "-c listen_addresses='' -c unix_socket_directories=/work" start
            createuser authentik
            createuser writer
            createdb -O authentik authentik
        """)
        yield run


def sql(run, query, db="authentik", role="postgres", **kwargs):
    return run(
        f"psql -XqAt -v ON_ERROR_STOP=1 -U {role} -d {db}", data=query.encode(), **kwargs
    ).strip()


# The real Authentik verifier requires these seven relations. Only names are shared.
TABLES = (
    "authentik_core_user",
    "authentik_core_group",
    "authentik_core_application",
    "authentik_core_provider",
    "authentik_flows_flow",
    "authentik_crypto_certificatekeypair",
    "django_migrations",
)


def seed(run):
    for table in TABLES:
        sql(
            run,
            f"""
            CREATE TABLE {table} (id int PRIMARY KEY, value text NOT NULL);
            INSERT INTO {table} SELECT i, 'fixture-' || i FROM generate_series(1,128) i;
        """,
            role="authentik",
        )
    sql(run, "GRANT SELECT, UPDATE ON authentik_core_user TO writer; ALTER ROLE writer NOLOGIN;")
    run("psql -X -U writer -d authentik -c 'SELECT 1'", expect_error=b"is not permitted to log in")


def contents(run, db, tables=TABLES, role="authentik"):
    return sql(
        run,
        " UNION ALL ".join(f"SELECT '{table}', id, value FROM {table}" for table in tables)
        + " ORDER BY 1, 2",
        db,
        role,
    )


def snapshot(run, label="fixture"):
    # Stream only a tar of the component's scratch directory, including globals.sql.
    bundle = run(
        "export DB_NAMES=authentik\n(\n" + SCRIPTS["dump.sh"] + "\n) >&2\ntar -C /dump -cf - ."
    )
    setup = """
        umask 077
        tar -C /dump -xf -
        export HOME=/work RESTIC_REPOSITORY=/work/repo
        export RESTIC_PASSWORD_FILE=/work/password
        head -c 32 /dev/urandom | base64 > /work/password
    """
    args = [*container("backup"), "-i", "-e", f"APP={label}", IMAGES["backup"], "-euc"]
    backup = "\n(\n" + SCRIPTS["backup.sh"] + "\n) >&2\n"
    docker(*args, setup + backup, data=bundle, expect_error=b"repository missing or wrong password")
    print("PASS  absent backup repository rejected")
    # The disposable repository must contain exactly one ID. Never select by recency.
    script = (
        setup
        + "export RESTIC_INIT=true"
        + backup
        + r"""
        id=$(restic --no-cache snapshots --json | grep -o '"id":"[0-9a-f]*"' | cut -d '"' -f4)
        test "${#id}" = 64
        echo "$id"
        restic --no-cache dump "$id" /authentik.dump
    """
    )
    result = docker(*args, script, data=bundle)
    snapshot_id, archive = result.split(b"\n", 1)
    require(archive == run("cat /dump/authentik.dump"), "Restic round trip changed the archive")
    return snapshot_id.decode("ascii"), archive


def verify(archive):
    return docker(
        *container("verify"),
        "-i",
        IMAGES["verify"],
        "-euc",
        "cat > /dump/authentik.dump\n" + CHECK,
        data=archive,
    )


def restore(run, archive, db, *, create=True, **kwargs):
    if create:
        run(f"createdb -O authentik {db}")
    run(
        "pg_restore --single-transaction --exit-on-error --no-owner --no-privileges "
        f"-U authentik -d {db}",
        data=archive,
        **kwargs,
    )


def rehearse(run):
    seed(run)
    before = contents(run, "authentik")
    business = TABLES[:-1]
    baseline = contents(run, "authentik", business)
    _, archive = snapshot(run)
    print("PASS  PostgreSQL dump and encrypted Restic round trip")
    verification = verify(archive)
    require(b"integrity passed" in verification, "incomplete Authentik verification")
    print(verification.decode().strip())
    restore(run, archive, "preflight")
    require(contents(run, "preflight") == before, "preflight data differs")
    print("PASS  all 896 synthetic rows matched on the source PostgreSQL major")

    # Corrupt the data section while preserving the archive header and table of contents.
    broken = archive[:-256]
    run("pg_restore --list >/dev/null", data=broken)
    restore(run, broken, "broken", expect_error=b"pg_restore: error:")
    require(
        sql(run, "SELECT count(*) FROM pg_tables WHERE schemaname='public'", "broken") == b"0",
        "partial restore committed",
    )
    require(contents(run, "authentik") == before, "backup validation changed the source")
    print("PASS  truncated archive passed listing but failed atomic restore before upgrade")

    # Simulate an already committed schema migration followed by a failing second step.
    sql(
        run,
        "ALTER TABLE django_migrations ADD COLUMN v2 boolean DEFAULT true;"
        "INSERT INTO django_migrations VALUES (129, 'v2', true);",
        role="authentik",
    )
    sql(
        run,
        "BEGIN; DELETE FROM authentik_core_user; SELECT 1/0; COMMIT;",
        role="authentik",
        expect_error=b"division by zero",
    )
    failed = contents(run, "authentik")
    require(failed != before and b"django_migrations|129|v2" in failed, "migration did not commit")

    def safe_to_recover():
        # This fixture has one application writer and immutable business schema.
        fenced = sql(
            run,
            """SELECT NOT rolcanlogin AND NOT EXISTS
            (SELECT FROM pg_stat_activity WHERE usename='writer')
            FROM pg_roles WHERE rolname='writer'""",
        )
        return fenced == b"t" and contents(run, "authentik", business) == baseline

    require(safe_to_recover(), "cannot establish write fence")
    restore(run, archive, "recovered")
    require(contents(run, "recovered") == before, "recovered rows differ")
    run("pg_ctl -w -m fast -l /work/server.log restart")
    run("pg_amcheck --install-missing --heapallindexed --parent-check recovered")
    require(contents(run, "recovered") == before, "recovered rows changed on restart")
    require(
        sql(
            run,
            "SELECT count(*) FROM information_schema.columns WHERE "
            "table_name='django_migrations' AND column_name='v2'",
            "recovered",
        )
        == b"0",
        "new schema survived recovery",
    )
    # Restore intentionally skips grants. Check the application contract separately.
    permission = "SELECT has_table_privilege('writer','authentik_core_user','UPDATE')"
    require(sql(run, permission, "recovered") == b"f", "unexpected inherited grant")
    sql(run, "GRANT SELECT, UPDATE ON authentik_core_user TO writer", "recovered", "authentik")
    require(
        sql(
            run,
            """BEGIN; SET LOCAL ROLE writer;
        UPDATE authentik_core_user SET value='probe' WHERE id=1 RETURNING value;
        ROLLBACK;""",
            "recovered",
        )
        == b"probe",
        "writer probe failed",
    )
    require(contents(run, "recovered") == before, "probe changed recovered data")
    require(safe_to_recover(), "lost write fence during restore")
    require(contents(run, "authentik") == failed, "failed source was overwritten")
    print("PASS  failed migration recovered separately, rows and old schema verified after restart")

    print("PASS  missing grant detected, reapplied and tested with a rolled-back write")

    sql(run, "ALTER ROLE writer LOGIN")
    require(not safe_to_recover(), "lost write fence went unnoticed")
    sql(run, "UPDATE authentik_core_user SET value='late-write' WHERE id=1", role="writer")
    sql(run, "ALTER ROLE writer NOLOGIN")
    require(not safe_to_recover(), "late write went unnoticed after refencing")
    require(b"late-write" in contents(run, "authentik"), "late write lost")
    print("PASS  recovery blocked on lost fence and same-row-count late write")


if __name__ == "__main__":
    with database() as execute:
        rehearse(execute)
