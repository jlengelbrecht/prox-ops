"""Opt-in PostgreSQL upgrade coordinator. No connections or work at import time."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4


class Hold(RuntimeError):
    """Safety evidence is missing. Leave the database fenced for investigation."""


class Rejected(RuntimeError):
    """A completed operation failed a check. Fallback is allowed only after revalidation."""


@dataclass(frozen=True)
class Attempt:
    db: str
    owner: str
    writer: str
    previous: str
    target: str
    token: str

    @property
    def candidate(self):
        return "upgrade_" + self.token

    @property
    def retained(self):
        return "previous_" + self.token


class Application(Protocol):
    """Each operation must finish synchronously. Ambiguous failures must raise."""

    def backup(self, attempt: Attempt) -> str:
        """Save a dedicated backup. Return its immutable 64-character snapshot ID."""

    def restore(self, attempt: Attempt, snapshot: str) -> bool:
        """Restore only this attempt's snapshot into its empty candidate as the owner."""

    def verify_copy(self, attempt: Attempt) -> bool:
        """Check the full restore, expected contents, keys and grants before migration."""

    def migrate(self, attempt: Attempt) -> bool:
        """Run the requested release's migration on the candidate alone."""

    def healthy(self, attempt: Attempt) -> bool:
        """Check the candidate's new schema and run an application permissions probe."""

    def source_unchanged(self, attempt: Attempt) -> bool:
        """Verify the original's identity and data against the pre-upgrade baseline."""


def _passed(result):
    if result is False:
        raise Rejected("application check failed")
    if result is not True:
        raise Hold("ambiguous application check")


def _assert(predicate):
    return f"""DO $guard$ BEGIN
        IF ({predicate}) IS NOT TRUE THEN RAISE EXCEPTION 'guard condition failed'; END IF;
    END $guard$;"""


def _idle(db):
    return f"""NOT EXISTS (SELECT FROM pg_stat_activity WHERE datname='{db}')
            AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database='{db}')"""


def _roles(a):
    return f"""t.owner_oid=d.datdba AND pg_get_userbyid(t.owner_oid)='{a.owner}'
        AND pg_get_userbyid(t.writer_oid)='{a.writer}'
        AND (SELECT count(*) FROM pg_roles WHERE oid IN (t.owner_oid,t.writer_oid)
             AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication
             AND rolcanlogin)=2
        AND NOT pg_has_role(t.writer_oid, t.owner_oid, 'MEMBER')"""


def _source(a):
    return _assert(f"""EXISTS (
        SELECT FROM pg_database d JOIN upgrade_guard.targets t ON t.active_oid=d.oid
        JOIN upgrade_guard.attempts j ON j.db=t.db AND j.source_oid=d.oid
        WHERE d.datname='{a.db}' AND t.db=d.datname AND j.id='{a.token}'
        AND t.release=j.previous AND d.datconnlimit=0 AND d.datallowconn AND {_roles(a)}
    ) AND {_idle(a.db)}""")


def _step(a, old, new, extra=""):
    return f"""DO $step$ BEGIN
        UPDATE upgrade_guard.attempts SET phase='{new}', updated_at=clock_timestamp() {extra}
        WHERE id='{a.token}' AND phase='{old}';
        IF NOT FOUND THEN RAISE EXCEPTION 'stale transition'; END IF;
    END $step$;"""


def _begin(a):
    # Normal writers cannot reconnect once this transaction commits. Existing sessions
    # are checked separately after commit, before any dump or migration.
    eligible = f"""EXISTS (SELECT FROM pg_database d JOIN upgrade_guard.targets t
        ON d.oid=t.active_oid AND t.db=d.datname
        WHERE t.db='{a.db}' AND t.release='{a.previous}' AND d.datallowconn
        AND d.datconnlimit=-1 AND NOT d.datistemplate AND d.datname<>current_database()
        AND {_roles(a)} AND has_database_privilege(t.writer_oid, d.oid, 'CONNECT'))
        AND {_idle(a.db)}"""
    return f'''BEGIN;
    SELECT db FROM upgrade_guard.targets WHERE db='{a.db}' FOR UPDATE;
    DO $check$ BEGIN
        IF EXISTS (SELECT FROM upgrade_guard.attempts WHERE db='{a.db}'
                   AND phase NOT IN ('promoted','quarantined'))
        THEN RAISE EXCEPTION 'unresolved upgrade'; END IF;
        IF EXISTS (SELECT FROM upgrade_guard.attempts WHERE db='{a.db}' AND target='{a.target}')
        THEN RAISE EXCEPTION 'release already attempted'; END IF;
    END $check$;
    {_assert(eligible)}
    INSERT INTO upgrade_guard.attempts (id,db,source_oid,previous,target,phase)
        SELECT '{a.token}',db,active_oid,release,'{a.target}','frozen'
        FROM upgrade_guard.targets WHERE db='{a.db}';
    ALTER DATABASE "{a.db}" CONNECTION LIMIT 0;
    COMMIT;'''


def _finish(a, phase, promote):
    state = "promoted" if promote else "quarantined"
    extra = "" if promote else f", failed_phase='{phase}'"
    steps = ["BEGIN;", _step(a, phase, state, extra), _source(a)]
    if phase in ("restoring", "migrating", "checking"):
        steps += [
            _assert(f"""EXISTS (SELECT FROM pg_database d JOIN upgrade_guard.attempts j
                ON j.candidate_oid=d.oid WHERE j.id='{a.token}' AND d.datname='{a.candidate}'
                AND pg_get_userbyid(d.datdba)='{a.owner}' AND d.datallowconn
                AND NOT has_database_privilege('{a.writer}', d.oid, 'CONNECT'))
                AND {_idle(a.candidate)}"""),
            f'ALTER DATABASE "{a.candidate}" ALLOW_CONNECTIONS false;',
        ]
    if promote:
        steps += [
            f'ALTER DATABASE "{a.db}" ALLOW_CONNECTIONS false;',
            f'ALTER DATABASE "{a.db}" RENAME TO "{a.retained}";',
            f'ALTER DATABASE "{a.candidate}" RENAME TO "{a.db}";',
            f'GRANT CONNECT ON DATABASE "{a.db}" TO "{a.writer}";',
            f'ALTER DATABASE "{a.db}" ALLOW_CONNECTIONS true;',
            f"""UPDATE upgrade_guard.targets SET active_oid=candidate_oid, release=target
                FROM upgrade_guard.attempts j WHERE j.id='{a.token}' AND targets.db=j.db;""",
        ]
    else:
        steps.append(f'ALTER DATABASE "{a.db}" CONNECTION LIMIT -1;')
    return "\n".join(steps + ["COMMIT;"])


def validate(db, owner, writer, previous, target):
    for name in (db, owner, writer):
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name) or name.startswith("pg_"):
            raise ValueError("unsupported identifier")
    if db in ("postgres", "template0", "template1") or owner == writer:
        raise ValueError("dedicated application database and distinct roles required")
    if previous == target or not all(re.fullmatch("[0-9a-f]{64}", r) for r in (previous, target)):
        raise ValueError("distinct immutable release digests required")


def upgrade(
    control: Callable[[str], None], app: Application, *, db, owner, writer, previous, target
):
    """Return (attempt, status). control runs a fresh fail-fast maintenance session per call."""
    validate(db, owner, writer, previous, target)
    a = Attempt(db, owner, writer, previous, target, uuid4().hex)
    control(_begin(a))
    phase = "frozen"
    try:
        control(_source(a))
        snapshot = app.backup(a)
        if not isinstance(snapshot, str) or not re.fullmatch("[0-9a-f]{64}", snapshot):
            raise Rejected("missing snapshot")
        control(_step(a, phase, "backed_up", f", backup_id='{snapshot}'"))
        phase = "backed_up"
        # A new database must be inaccessible to application writers even before restore.
        control(
            f'CREATE DATABASE "{a.candidate}" OWNER "{owner}" TEMPLATE template0 ALLOW_CONNECTIONS false;'
        )
        control(f"""BEGIN;
            REVOKE CONNECT ON DATABASE "{a.candidate}" FROM PUBLIC;
            ALTER DATABASE "{a.candidate}" ALLOW_CONNECTIONS true;
            {_step(a, phase, "restoring", f", candidate_oid=(SELECT oid FROM pg_database WHERE datname='{a.candidate}')")}
            COMMIT;""")
        phase = "restoring"
        _passed(app.restore(a, snapshot))
        _passed(app.verify_copy(a))
        control("BEGIN;" + _source(a) + _step(a, phase, "migrating") + "COMMIT;")
        phase = "migrating"
        _passed(app.migrate(a))
        control(_step(a, phase, "checking"))
        phase = "checking"
        _passed(app.healthy(a))
        promote = True
    except Rejected:
        promote = False
    except Exception as exc:
        # Neither a timeout nor a lost response is evidence that work finished.
        control(_step(a, phase, "hold", f", failed_phase='{phase}'"))
        raise Hold(a.token) from exc

    # Never retry a commit with unknown outcome. A failed transaction leaves the
    # previous journal phase in place and the partial unique index blocks replay.
    try:
        if app.source_unchanged(a) is not True:
            raise Hold("original database has changed")
    except Exception as exc:
        control(_step(a, phase, "hold", f", failed_phase='{phase}'"))
        raise Hold(a.token) from exc
    control(_finish(a, phase, promote))
    return a, "promoted" if promote else "quarantined"
