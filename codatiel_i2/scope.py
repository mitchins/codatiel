"""Repository and outbound consent. Inventory is an access ceiling, never consent.

The poller owns inventory.json. Only the dashboard writes scope.json. Both
replace complete documents under a common lock. Decisions are read afresh at
the worker boundaries, including after a long-running review.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from codatiel_i2 import operator_config as oc

MODES = ("none", "selected", "all")
CHANNELS = ("findings", "status", "email")


def write(path, data):
    oc._atomic_write(path, json.dumps(data, sort_keys=True).encode())


def read(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


@contextmanager
def locked(state):
    with (state / "scope.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def revision(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def policies(state):
    data = read(state / "scope.json", {})
    if not isinstance(data, dict):
        raise ValueError("Invalid repository settings")
    for key, rule in data.items():
        if (not isinstance(rule, dict) or rule.get("mode") not in MODES
                or set(rule) != {"mode", "selected", "since", "auto_since", "destination", *CHANNELS}
                or not isinstance(rule["since"], dict)
                or any(type(t) is not int for t in rule["since"].values())
                or type(rule["auto_since"]) is not int
                or any(not isinstance(rule[k], list) or
                       any(type(i) is not int or i <= 0 for i in rule[k])
                       for k in ("selected", *CHANNELS))):
            raise ValueError("Invalid scope for installation " + key)
    return data


def managed(state):
    return (os.environ.get("CODATIEL_MANAGED") == "1"
            or (state / "inventory.json").exists()
            or (state / "scope.json").exists())


def destination(state):
    settings, _ = oc.load(state)
    prefix = "CODATIEL_" + os.getenv("CODATIEL_ENV", "dev").upper() + "_"
    to = settings.notify_to or [a.strip() for a in os.getenv(prefix + "TO", "").split(",") if a.strip()]
    sender = settings.notify_sender or os.getenv(prefix + "SENDER", "")
    return {"recipients": sorted(set(to)), "sender": sender}


def groups(state, *, target=None):
    inventory = read(state / "inventory.json", [])
    if not isinstance(inventory, list):
        raise ValueError("Invalid installation inventory")
    rules = policies(state)
    dest = revision(destination(state) if target is None else target)
    prefix = "CODATIEL_" + os.getenv("CODATIEL_ENV", "dev").upper() + "_"
    limits = {v.strip() for v in os.getenv(prefix + "REPOS", "").split(",") if v.strip()}
    result = []
    for org in inventory:
        if limits:
            org = {**org, "all_access": False,
                   "repos": [r for r in org["repos"] if r["name"] in limits]}
        rule = rules.get(org["key"], {"mode": "none"})
        rows = []
        for item in org["repos"]:
            enabled = not item.get("hold") and (rule["mode"] == "all" or
                       (rule["mode"] == "selected" and item["id"] in rule["selected"]))
            since = rule.get("since", {}).get(str(item["id"]), rule.get("auto_since", 0))
            rows.append({**item, "enabled": enabled, "since": since,
                         **{k: enabled and item["id"] in rule[k] and
                            (k != "email" or rule["destination"] == dest) for k in CHANNELS}})
        result.append({**org, "repos": rows, "mode": rule["mode"],
                       "revision": revision([org, rule, dest])})
    return result


def update_inventory(state, inventory):
    with locked(state):
        rules = policies(state)
        # A repository leaving the installation loses its outbound grants.
        # A transfer cannot move consent to a new owner or a replacement ID.
        available = {g["key"]: {r["id"] for r in g["repos"] if not r.get("hold")} for g in inventory}
        for key, rule in rules.items():
            for channel in CHANNELS:
                rule[channel] = sorted(available.get(key, set()).intersection(rule[channel]))
        if rules:
            write(state / "scope.json", rules)
        write(state / "inventory.json", inventory)


def save(state, form):
    """One complete replacement per organisation. Never merge checkbox lists."""
    def single(key):
        vals = form.get(key, [])
        if len(vals) != 1:
            raise ValueError("Missing or duplicate field. Reload this page.")
        return vals[0]

    with locked(state):
        key, mode = single("org"), single("mode")
        target = destination(state)
        org = next((g for g in groups(state, target=target) if g["key"] == key), None)
        if not org or org["revision"] != single("revision"):
            raise ValueError("Repository access or settings changed. Reload and try again.")
        if mode not in MODES:
            raise ValueError("Choose a review mode.")
        if mode == "all" and not org["all_access"] and org["mode"] != "all":
            raise ValueError("All requires access to the whole organisation.")
        if mode == "all" and org["mode"] != "all" and form.get("confirm") != ["yes"]:
            raise ValueError("Confirm automatic reviews for future repositories.")
        ids = {item["id"] for item in org["repos"] if not item.get("hold")}

        def checked(field):
            values = {int(i) for i in form.get(field, [])}
            if not values <= ids:
                raise ValueError("Unknown repository. Reload this page.")
            return values

        selected = checked("selected") if mode == "selected" else set()
        active = ids if mode == "all" else selected
        now = int(time.time())
        since = {str(r["id"]): r["since"] if r["enabled"] else now
                 for r in org["repos"] if r["id"] in active}
        rules = policies(state)
        auto = rules[key]["auto_since"] if org["mode"] == "all" else now
        rule = {"mode": mode, "selected": sorted(selected), "since": since,
                "auto_since": auto if mode == "all" else 0,
                "destination": revision(target),
                **{k: sorted(checked(k) & active) for k in CHANNELS}}
        rules[key] = rule
        write(state / "scope.json", rules)
        oc._audit(state, {"actor": "dashboard", "action": "repository_scope",
                          "org": key, "scope": rule})


def effective(state, limits, settings):
    if not managed(state):
        return oc.effective_repos(settings, limits)
    allowed = set(limits)
    return [r["name"] for group in groups(state) for r in group["repos"]
            if r["enabled"] and r["name"] in allowed]


def inventory_names(state):
    return [r["name"] for group in groups(state) for r in group["repos"]]


def matches_repo(state, repo, repo_id):
    return any(r["name"] == repo and r["id"] == repo_id and r["enabled"]
               for group in groups(state) for r in group["repos"])


def permits(state, repo, channel="review", *, recipients=None, sender=None):
    """Check cached access, fresh scope, master switches and destinations."""
    try:
        settings, _ = oc.load(state)
        if channel in ("review", "observe"):
            if channel == "review" and settings.pause_reviews:
                return False
        elif settings.pause_publication or channel not in CHANNELS:
            return False
        elif channel == "email":
            if (not oc.email_sending_allowed(settings)
                    or os.getenv("CODATIEL_EVENTS_TRANSPORT", "fixture") != "smtp2go"):
                return False
            dest = destination(state)
            if (not dest["recipients"] or set(dest["recipients"]) != set(recipients or [])
                    or not sender or sender != dest["sender"]):
                return False
        elif settings.present and settings.pause_github_comments:
            return False
        if not managed(state):
            return channel == "review" and settings.repos.get(repo) is True
        if (state / "inventory.error").exists():
            return False
        for org in groups(state):
            for item in org["repos"]:
                if item["name"] == repo and item["enabled"]:
                    return channel in ("review", "observe") or item[channel]
    except (OSError, ValueError, TypeError, KeyError, oc.OperatorConfigError):
        pass
    return False


def publication_allowed(store, repo, channel, *, live=None):
    path = getattr(store, "path", None)
    if path is None:
        return False
    if live is not None and os.getenv("CODATIEL_MANAGED") == "1":
        if not matches_repo(Path(path).parent, repo, live.get("repo_id")):
            return False
    return permits(Path(path).parent, repo, channel)
