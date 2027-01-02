"""A single desired-release reconciliation for an application with one drain agent."""

import json
import time
from uuid import uuid4

import guard


def reconcile(control, app, *, db, owner, writer, previous, target, drain_timeout=30):
    """Return true only when the requested release is active and traffic is open.

    control returns trimmed scalar text from a fresh fail-fast maintenance session.
    Every request has a unique nonce. Only the process that requested a pause can
    release it. An interrupted run requires review, even after database promotion.
    """
    guard.validate(db, owner, writer, previous, target)
    token = uuid4().hex

    def event(result):
        # Fixed fields only. Never include tool output, connection strings or exception text.
        print(
            json.dumps(
                {
                    "component": "pg_upgrade_guard",
                    "result": result,
                    "release": target,
                    "correlation": token,
                }
            ),
            flush=True,
        )
        return result in ("promoted", "current")

    try:
        decision = control(f"""
        BEGIN;
        DO $lock$ BEGIN PERFORM db FROM upgrade_guard.traffic WHERE db='{db}' FOR UPDATE; END $lock$;
        CREATE TEMP TABLE decision ON COMMIT DROP AS
        SELECT CASE
          WHEN g.pause_id IS NOT NULL OR EXISTS (SELECT FROM upgrade_guard.attempts
            WHERE db=g.db AND phase NOT IN ('promoted','quarantined')) THEN 'blocked'
          WHEN p.oid IS NULL OR p.datname<>g.db OR NOT p.datallowconn OR p.datconnlimit<>-1
            THEN 'blocked'
          WHEN t.release='{target}' THEN 'current'
          WHEN t.release<>'{previous}' THEN 'stale'
          WHEN EXISTS (SELECT FROM upgrade_guard.attempts WHERE db=g.db AND target='{target}')
            THEN 'quarantined'
          WHEN (SELECT count(*) FROM upgrade_guard.attempts j JOIN pg_database d
            ON d.oid=CASE WHEN j.phase='promoted' THEN j.source_oid ELSE j.candidate_oid END
            WHERE j.db=g.db) >= g.max_copies THEN 'capacity'
          ELSE 'drain' END AS outcome
        FROM upgrade_guard.traffic g JOIN upgrade_guard.targets t USING(db)
        LEFT JOIN pg_database p ON p.oid=t.active_oid
        WHERE g.db='{db}';
        UPDATE upgrade_guard.traffic SET pause_id='{token}', request='{token}', requested_at=clock_timestamp()
        WHERE db='{db}' AND (SELECT outcome FROM decision)='drain';
        SELECT outcome FROM decision;
        COMMIT;""")
        if decision != "drain":
            return event(
                decision
                if decision in {"current", "blocked", "stale", "quarantined", "capacity"}
                else "unregistered"
            )

        deadline = time.monotonic() + drain_timeout
        while (
            control(f"""SELECT acknowledged='{token}' AND request='{token}'
                       FROM upgrade_guard.traffic WHERE db='{db}'""")
            != "t"
        ):
            if time.monotonic() >= deadline:
                return event("drain_timeout")
            time.sleep(0.25)

        attempt, status = guard.upgrade(
            control,
            app,
            db=db,
            owner=owner,
            writer=writer,
            previous=previous,
            target=target,
            pause=token,
        )
        active = target if status == "promoted" else previous
        # Forgetting the drain request is not permission to serve. Keep the original
        # pause and its age until this process has seen the clear commit.
        proof = f"""
            FROM upgrade_guard.targets t, upgrade_guard.attempts j, pg_database d
            WHERE g.db='{db}' AND g.pause_id='{token}'
              AND t.db=g.db AND t.release='{active}' AND j.db=g.db
              AND j.id='{attempt.token}' AND j.phase='{status}'
              AND d.datname=g.db AND d.oid=t.active_oid AND d.datallowconn
              AND d.datconnlimit=-1"""
        cleared = control(f"""
            UPDATE upgrade_guard.traffic g SET request=NULL, acknowledged=NULL
            {proof} AND g.request=g.pause_id AND g.acknowledged=g.request
            RETURNING 'cleared'""")
        if cleared != "cleared":
            return event("hold")

        # This commit explicitly authorizes writes. If its reply is lost, check
        # the receipt for this exact pause without issuing another release.
        try:
            released = control(f"""
                UPDATE upgrade_guard.traffic g
                SET last_resumed=g.pause_id, pause_id=NULL, requested_at=NULL
                {proof} AND g.request IS NULL AND g.acknowledged IS NULL
                RETURNING 'resumed'""")
        except Exception:  # noqa: BLE001 - uncertain commit, read back only
            released = control(f"""
                SELECT 'resumed' FROM upgrade_guard.traffic
                WHERE db='{db}' AND pause_id IS NULL AND last_resumed='{token}'""")
        return event(status if released == "resumed" else "hold")
    except Exception:  # noqa: BLE001 - redact all adapter and SQL errors at the event boundary
        return event("hold")
