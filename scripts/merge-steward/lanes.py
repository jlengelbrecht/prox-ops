"""Pick who decides about an update, from the facts alone. See lanes.yaml.

Every reason that keeps an update off the fast lane is returned, so the agent, the owner and a
replay of old updates can all see why.
"""

from pathlib import Path

import yaml

from classify import glob_match, name_match
import facts as fact_module
from facts import STEPS

RULES = Path(__file__).with_name("lanes.yaml")
OWNER, HOLD, AGENT, FAST = "owner", "hold", "agent", "fast"


def _names(value):
    return isinstance(value, list) and bool(value) and all(isinstance(v, str) and v for v in value)


def load(path=RULES):
    rules = yaml.safe_load(Path(path).read_text())
    if not isinstance(rules, dict) or set(rules) != {"version", "bots", "owner", "shared", "fast"} or rules["version"] != 1:
        raise ValueError("unsupported lanes file")
    # A bare string would be matched letter by letter, and so match nothing.
    if not all(_names(rules[key]) for key in ("bots", "shared")) or not isinstance(rules["owner"], list) \
            or not all(isinstance(rule, dict) and _names(rule.get("paths", ["-"])) and _names(rule.get("packages", ["-"])) for rule in rules["owner"]):
        raise ValueError("bots, shared, paths and packages need lists of names")
    for rule in rules["owner"]:
        if not set(rule) <= {"reason", "paths", "packages", "from"} or not rule.get("reason") or rule.get("from") not in STEPS \
                or not (rule.get("paths") or rule.get("packages")):
            raise ValueError("an owner rule needs a reason, a from step, and paths or packages")
    if not isinstance(rules["fast"], dict) or set(rules["fast"]) != {"clean_minors", "trouble_days"} or not all(type(v) is int and v > 0 for v in rules["fast"].values()):
        raise ValueError("fast needs clean_minors and trouble_days")
    return rules


def _larger(facts, packages):
    """The larger of the step the diff shows and the one Renovate names. Unknown counts as major."""
    named = [p["update"] for p in packages]
    steps = ["digest" if n in ("pin", "pinDigest") else n for n in named] + [facts["step"]]
    return max((s if s in STEPS else "major" for s in steps), key=STEPS.index)


def diff_facts(files):
    """What GitHub's list of changed files alone says, with both names of a renamed file."""
    names = [f["filename"] for f in files] + [f["previous_filename"] for f in files if f.get("previous_filename")]
    return fact_module.gather(files, fact_module.History([], ()), 0) | {"files": names}


def owner_reason(facts, packages, rules):
    """Why the owner merges this update, or None. Needs only the diff's facts: files and step."""
    size = _larger(facts, packages)
    for rule in rules["owner"]:
        if STEPS.index(size) < STEPS.index(rule["from"]):
            continue
        if any(glob_match(g, f) for g in rule.get("paths", ()) for f in facts["files"]) \
                or any(name_match(m, p["name"]) for m in rule.get("packages", ()) for p in packages):
            return rule["reason"]
    return None


def choose(facts, packages, failing, rules):
    """(lane, reasons). packages: classify.parse_packages; failing: names of failed checks."""
    size = _larger(facts, packages)
    owner = owner_reason(facts, packages, rules)
    if owner:
        return OWNER, [owner]
    stop = [f"failing check: {name}" for name in failing] + facts.get("blocked", [])
    if stop:
        return HOLD, stop

    why = []
    if not facts["version_only"]:
        why.append("changes more than versions")
    if size == "major":
        why.append("major or unknown update")
    why += [f"shared by every app: {f}" for f in facts["files"] if any(glob_match(g, f) for g in rules["shared"])][:1]
    if not facts["rendered"]:
        why.append("could not be rendered")
    else:
        if facts["config"]:
            why.append(f"changes configuration: {facts['config'][0]}" + (f" (+{len(facts['config']) - 1} more)" if len(facts["config"]) > 1 else ""))
        if facts["unused_settings"]:
            why.append(f"the new chart ignores a setting used here: {facts['unused_settings'][0]}")
        if facts["stuck_rollouts"]:
            why.append(f"rollout can hang: {facts['stuck_rollouts'][0]}")
        if size not in ("digest", "patch") and facts["data"]["not_backed_up"]:
            why.append(f"no backup of {', '.join(facts['data']['not_backed_up'])}")
    record, need = facts["record"], rules["fast"]
    recent = [t for t in record["trouble"] if t["days_ago"] <= need["trouble_days"]]
    if recent:
        why.append(f"an earlier update was {recent[-1]['what']}")
    if size == "minor" and facts.get("reaches_cluster", True) and record["clean"] < need["clean_minors"]:
        why.append(f"{record['clean'] or 'no'} clean earlier minor{'s' if record['clean'] != 1 else ''} of this")
    if why:
        return AGENT, why
    return FAST, [f"only versions change ({size}); " + (f"clean earlier updates: {record['clean']}" if facts["reaches_cluster"]
                                                        else "nothing in the cluster changes")]
