"""What the merge queue (turn.py) remembers about a pull request: one comment, written by the steward app.

steward.py reads it too: with the queue on, it must not let through what the queue refused.
"""

import re
from datetime import datetime, timezone

MARKER = "<!-- merge-steward-turn"
RECORD = re.compile(r"^<!-- merge-steward-turn head=(?P<head>[0-9a-f]{40}) fp=(?P<fp>[0-9a-f]{64}|-) "
                    r"at=(?P<at>[0-9TZ:-]{20}) outcome=(?P<outcome>merged|owner|unsafe|question|retry) -->$", re.MULTILINE)
RETRY_HOURS = 6
# The title of the green check the queue publishes. It stands for the few seconds GitHub needs to merge.
RELEASED = "the AI found this safe and every rule agrees"
APPROVED = "approved by the owner, and this is its turn"


def stamp(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def remembered(gh, number, policy):
    """(comment, record) of the app's own turn comment, or (None, None)."""
    for comment in gh.paginate(f"issues/{number}/comments"):
        if comment["body"].startswith(MARKER) and (comment.get("performed_via_github_app") or {}).get("id") == policy["steward_app_id"]:
            found = RECORD.match(comment["body"])
            return comment, found.groupdict() if found else None
    return None, None


def answered(record, head, fingerprint):
    """True when the record is about this change. A rebase does not reopen it."""
    return bool(record) and (record["head"] == head or record["fp"] == fingerprint)
