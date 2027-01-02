"""Synthetic PostgreSQL service, single writer and upgrade adapter for a disposable Kind cluster."""

import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path("/guard")
DB = "demo"
GENERATIONS = {letter * 64: i for i, letter in enumerate("abcdef", 1)}


def execute(*args, stdin=None, user="postgres", timeout=40):
    env = dict(
        os.environ,
        PGUSER=user,
        PGPASSWORD=os.environ[
            "OWNER_PASSWORD" if user == "appowner" else user.upper() + "_PASSWORD"
        ],
    )
    return subprocess.run(
        args, input=stdin, env=env, check=True, capture_output=True, timeout=timeout
    ).stdout


def sql(query, db="postgres", user="postgres"):
    return (
        execute("psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", db, user=user, stdin=query.encode())
        .decode()
        .strip()
    )


def server():
    # Only the disposable database pod gets an empty data directory.
    os.environ.update(PGHOST="/tmp", PGDATA="/data/pg")
    passwd = Path("/tmp/init.pass")
    passwd.write_text(os.environ["POSTGRES_PASSWORD"])
    execute(
        "initdb",
        "--locale=C",
        "-E",
        "UTF8",
        "--auth-local=trust",
        "--auth-host=scram-sha-256",
        f"--pwfile={passwd}",
    )
    passwd.unlink()
    with (Path(os.environ["PGDATA"]) / "pg_hba.conf").open("a") as rules:
        rules.write("host all all all scram-sha-256\n")
    execute("pg_ctl", "-l", "/tmp/pg.log", "-o", "-k /tmp -h ''", "-w", "start")
    sql((ROOT / "journal.sql").read_text())
    sql((ROOT / "traffic.sql").read_text())
    sql(r"""\getenv owner_password OWNER_PASSWORD
            \getenv writer_password WRITER_PASSWORD
            CREATE ROLE appowner LOGIN PASSWORD :'owner_password';
            CREATE ROLE writer LOGIN PASSWORD :'writer_password';
            CREATE DATABASE demo OWNER appowner;
            GRANT USAGE ON SCHEMA upgrade_guard TO writer;
            GRANT SELECT, UPDATE (acknowledged) ON upgrade_guard.traffic TO writer;
            INSERT INTO upgrade_guard.targets
              SELECT datname,oid,datdba,'writer'::regrole,repeat('a',64)
              FROM pg_database WHERE datname='demo';
            INSERT INTO upgrade_guard.traffic(db,max_copies) VALUES ('demo',4);
            CREATE VIEW upgrade_guard.monitor AS
              SELECT t.release, g.pause_id, g.request, g.acknowledged,
               COALESCE(extract(epoch from now()-g.requested_at)::int,0) AS age,
               (SELECT count(*) FROM upgrade_guard.attempts WHERE phase='quarantined') AS failures,
               (SELECT count(*) FROM upgrade_guard.attempts WHERE phase='hold') AS holds,
               (SELECT count(*) FROM upgrade_guard.attempts WHERE candidate_oid IS NOT NULL) AS copies,
               g.max_copies
              FROM upgrade_guard.targets t JOIN upgrade_guard.traffic g USING(db);
            GRANT SELECT ON upgrade_guard.monitor TO writer;""")
    sql(
        """CREATE TABLE counters (id int primary key, ticks int NOT NULL);
           INSERT INTO counters VALUES (1,0);
           GRANT SELECT, UPDATE ON counters TO writer;""",
        DB,
        "appowner",
    )
    execute("pg_ctl", "-m", "fast", "-w", "stop")
    os.execvp("postgres", ["postgres", "-k", "/tmp", "-h", "*"])


class Web(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        status = self.server.state
        if self.path == "/metrics" and status:
            body = "".join(
                f"pg_guard_{k} {status[k]}\n"
                for k in ("paused", "age", "failures", "holds", "copies", "max_copies")
            )
            code = 200
        elif status and not status["paused"]:
            body, code = status["release"], 200
        else:
            body, code = "paused", 503
        self.send_response(code)
        self.end_headers()
        self.wfile.write(body.encode())


def web():
    # A single event loop drains requests and the background writer before acknowledging.
    http = HTTPServer(("", 8080), Web)
    http.timeout = 0.2
    while True:
        http.state = None
        try:
            state = json.loads(
                sql("SELECT row_to_json(m) FROM upgrade_guard.monitor m", user="writer")
            )
            state["paused"] = int(state["pause_id"] is not None)
            if state["paused"]:
                if state["request"] and state["acknowledged"] != state["request"]:
                    sql(
                        "UPDATE upgrade_guard.traffic SET acknowledged=request "
                        "WHERE db='demo' AND request IS NOT NULL",
                        user="writer",
                    )
            else:
                version = sql(
                    """UPDATE counters SET ticks=ticks+1 WHERE id=1
                    RETURNING coalesce(to_jsonb(counters)->>'generation', '1')""",
                    DB,
                    "writer",
                )
                if str(GENERATIONS.get(state["release"])) != version:
                    raise ValueError("incompatible schema")
            http.state = state
        except (subprocess.SubprocessError, ValueError):
            time.sleep(0.2)
        http.handle_request()


class Synthetic:
    def backup(self, a):
        self.baseline = sql("SELECT ticks FROM counters", DB)
        # Dedicated test repository. Initialization is a separate bootstrap action.
        archive = execute("pg_dump", "-Fc", DB)
        result = execute(
            "restic",
            "--no-cache",
            "backup",
            "--stdin",
            "--stdin-filename",
            "demo.dump",
            "--tag",
            a.token,
            "--json",
            stdin=archive,
        )
        ids = [
            row["snapshot_id"]
            for row in map(json.loads, result.splitlines())
            if row["message_type"] == "summary"
        ]
        (identity,) = ids
        return identity

    def restore(self, a, identity):
        archive = execute("restic", "--no-cache", "dump", identity, "/demo.dump")
        execute(
            "pg_restore",
            "--single-transaction",
            "--exit-on-error",
            "--no-owner",
            "--no-privileges",
            "-d",
            a.candidate,
            user="appowner",
            stdin=archive,
        )
        return True

    def verify_copy(self, a):
        sql("GRANT SELECT, UPDATE ON counters TO writer", a.candidate, "appowner")
        return sql("SELECT ticks FROM counters", a.candidate, "appowner") == self.baseline

    def migrate(self, a):
        sql(
            "ALTER TABLE counters ADD COLUMN IF NOT EXISTS generation int;"
            f"UPDATE counters SET generation={GENERATIONS[a.target]}",
            a.candidate,
            "appowner",
        )
        return True

    def healthy(self, a):
        # The C release deliberately rejects a committed candidate schema.
        probe = sql(
            """BEGIN; SET LOCAL ROLE writer;
            UPDATE counters SET ticks=ticks+1 RETURNING generation; ROLLBACK;""",
            a.candidate,
        )
        return probe == str(GENERATIONS[a.target]) and a.target != "c" * 64

    def source_unchanged(self, a):
        return sql("SELECT ticks FROM counters", DB) == self.baseline

    def verify_release(self, a, release):
        # Probe through the normal name before the permission to serve is restored.
        if sql("SELECT datconnlimit FROM pg_database WHERE datname='demo'") != "0":
            raise RuntimeError("database no longer fenced")
        probe = sql(
            """BEGIN; SET LOCAL ROLE writer;
            UPDATE counters SET ticks=ticks+1 WHERE id=1
            RETURNING ticks-1, coalesce(to_jsonb(counters)->>'generation','1');
            ROLLBACK;""",
            DB,
        )
        if probe != f"{self.baseline}|{GENERATIONS[release]}":
            raise RuntimeError("unexpected version or write during pause")
        # F passes candidate checks, then fails the stable-name release check.
        return release != "f" * 64


def job():
    from reconcile import reconcile

    ok = reconcile(
        sql,
        Synthetic(),
        db=DB,
        owner="appowner",
        writer="writer",
        previous=os.environ["PREVIOUS"],
        target=os.environ["TARGET"],
    )
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    {"database": server, "web": web, "job": job}[sys.argv[1]]()
