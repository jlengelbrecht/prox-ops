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
    pause: str = ""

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

    def verify_release(self, attempt: Attempt, release: str) -> bool:
        """Check the matching release at the stable name while ordinary writers are blocked.

        False means safely rejected with no traffic or outstanding work. An uncertain
        probe or any possibility of external writes must raise Hold.
        """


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
        AND has_database_privilege(t.writer_oid,d.oid,'CONNECT')
    ) AND {_idle(a.db)}""")


def _locked(a):
    # Recheck the same acknowledgement under a row lock in each switch transaction.
    if not a.pause:
        return "BEGIN;"
    return f"""BEGIN;
        DO $pause$ BEGIN
            PERFORM db FROM upgrade_guard.traffic WHERE db='{a.db}'
                AND request='{a.pause}' AND acknowledged=request FOR UPDATE;
            IF NOT FOUND THEN RAISE EXCEPTION 'lost drain acknowledgement'; END IF;
        END $pause$;"""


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
    return f'''{_locked(a)}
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


def _candidate(a):
    return _assert(f"""EXISTS (SELECT FROM pg_database d JOIN upgrade_guard.attempts j
        ON j.candidate_oid=d.oid WHERE j.id='{a.token}' AND d.datname='{a.candidate}'
        AND pg_get_userbyid(d.datdba)='{a.owner}' AND d.datallowconn AND d.datconnlimit=-1
        AND NOT has_database_privilege('{a.writer}', d.oid, 'CONNECT'))
        AND {_idle(a.candidate)}""")


def _stage(a):
    # Publish the stable name for verification only. The enrolled OID still points
    # to the closed original, and the candidate cannot accept ordinary sessions.
    return f"""{_locked(a)}
        {_source(a)}
        {_candidate(a)}
        ALTER DATABASE "{a.db}" ALLOW_CONNECTIONS false;
        ALTER DATABASE "{a.db}" RENAME TO "{a.retained}";
        ALTER DATABASE "{a.candidate}" CONNECTION LIMIT 0;
        ALTER DATABASE "{a.candidate}" RENAME TO "{a.db}";
        GRANT CONNECT ON DATABASE "{a.db}" TO "{a.writer}";
        {_step(a, "checking", "staged")}
        COMMIT;"""


def _staged(a):
    return _assert(f"""EXISTS (
        SELECT FROM upgrade_guard.targets t JOIN upgrade_guard.attempts j USING(db)
        JOIN pg_database s ON s.oid=j.source_oid JOIN pg_database d ON d.oid=j.candidate_oid
        WHERE j.id='{a.token}' AND t.db='{a.db}' AND t.active_oid=s.oid AND t.release=j.previous
        AND s.datname='{a.retained}' AND NOT s.datallowconn AND s.datconnlimit=0
        AND s.datdba=t.owner_oid AND d.datname=t.db AND d.datallowconn AND d.datconnlimit=0
        AND {_roles(a)} AND has_database_privilege(t.writer_oid,d.oid,'CONNECT')
    ) AND {_idle(a.db)} AND {_idle(a.retained)}""")


def _fallback(a, phase):
    steps = [_locked(a)]
    if phase == "staged":
        steps += [
            _staged(a),
            f'ALTER DATABASE "{a.db}" ALLOW_CONNECTIONS false;',
            f'ALTER DATABASE "{a.db}" RENAME TO "{a.candidate}";',
            f'REVOKE CONNECT ON DATABASE "{a.candidate}" FROM "{a.writer}";',
            f'ALTER DATABASE "{a.retained}" RENAME TO "{a.db}";',
            f'ALTER DATABASE "{a.db}" ALLOW_CONNECTIONS true;',
        ]
    elif phase in ("restoring", "migrating", "checking"):
        steps += [
            _candidate(a),
            f'ALTER DATABASE "{a.candidate}" ALLOW_CONNECTIONS false;',
        ]
    steps += [
        _source(a),
        _step(a, phase, "fallback", f", failed_phase='{phase}'"),
        "COMMIT;",
    ]
    return "\n".join(steps)


def _finish(a, promote):
    steps = [_locked(a)]
    if promote:
        steps += [
            _staged(a),
            _step(a, "staged", "promoted"),
            f"""UPDATE upgrade_guard.targets SET active_oid=candidate_oid, release=target
                FROM upgrade_guard.attempts j WHERE j.id='{a.token}' AND targets.db=j.db;""",
        ]
    else:
        steps += [_source(a), _step(a, "fallback", "quarantined")]
    return "\n".join(steps + [f'ALTER DATABASE "{a.db}" CONNECTION LIMIT -1;', "COMMIT;"])


def validate(db, owner, writer, previous, target):
    for name in (db, owner, writer):
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name) or name.startswith("pg_"):
            raise ValueError("unsupported identifier")
    if db in ("postgres", "template0", "template1") or owner == writer:
        raise ValueError("dedicated application database and distinct roles required")
    if previous == target or not all(re.fullmatch("[0-9a-f]{64}", r) for r in (previous, target)):
        raise ValueError("distinct immutable release digests required")


def upgrade(
    control: Callable[[str], None],
    app: Application,
    *,
    db,
    owner,
    writer,
    previous,
    target,
    pause="",
):
    """Return (attempt, status). control runs a fresh fail-fast maintenance session per call."""
    validate(db, owner, writer, previous, target)
    if pause != "" and not re.fullmatch("[0-9a-f]{32}", pause):
        raise ValueError("invalid pause request")
    a = Attempt(db, owner, writer, previous, target, uuid4().hex, pause)

    def record_hold():
        control(_step(a, phase, "hold", f", failed_phase='{phase}'"))
        return Hold(a.token)

    def check_source():
        try:
            if app.source_unchanged(a) is not True:
                raise Hold("original database has changed")
        except Exception as exc:
            raise record_hold() from exc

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
        raise record_hold() from exc

    if promote:
        check_source()
        control(_stage(a))
        phase = "staged"
        try:
            _passed(app.verify_release(a, target))
        except Rejected:
            promote = False
        except Exception as exc:
            raise record_hold() from exc

    if not promote:
        control(_fallback(a, phase))
        phase = "fallback"
        check_source()
        try:
            _passed(app.verify_release(a, previous))
        except Exception as exc:
            # There is no second fallback. Keep the original fenced as well.
            raise record_hold() from exc
        check_source()

    # Never retry a commit with unknown outcome. A failed transaction leaves the
    # previous journal phase in place and the partial unique index blocks replay.
    control(_finish(a, promote))
    return a, "promoted" if promote else "quarantined"
