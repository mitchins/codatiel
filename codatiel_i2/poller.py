"""Single, locked five-minute poller for the event worker and dashboard."""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from codatiel_i2 import cli, event_pipeline as pipeline, event_store, operator_config as oc, scope
from codatiel_i2.github import app_auth, comments


def api(path):
    return app_auth._api("GET", path, bearer=os.environ["GH_TOKEN"])


def inventory():
    """Discover names and stable IDs only. No PRs are fetched at this stage."""
    prefix = "CODATIEL_" + os.environ["CODATIEL_ENV"].upper() + "_"
    limit = set(pipeline._env_list(prefix + "REPOS"))
    groups = {}
    if os.getenv("GITHUB_APP_ID"):
        app = app_auth.AppAuth.from_env()
        if not app.installation_id:
            raise ValueError("Set GITHUB_INSTALLATION_ID")
        os.environ["GH_TOKEN"] = app.token()
        jwt = app_auth.build_jwt(app.app_id, app_auth.load_private_key())
        inst = app_auth._api("GET", f"/app/installations/{app.installation_id}", bearer=jwt)
        owner = inst["account"]
        if inst.get("suspended_at") or inst["id"] != app.installation_id:
            raise ValueError("Installation unavailable")
        source = str(app.installation_id)
        dynamic = os.getenv("CODATIEL_REPOSITORY_SOURCE") == "installation"
        groups[owner["id"]] = {
            "key": f"{source}:{owner['id']}", "name": owner["login"],
            "all_access": bool(dynamic and not limit and owner.get("type") == "Organization"
                               and inst["repository_selection"] == "all"),
            "repos": [],
        }
        records = app_auth.list_installation_repos(os.environ["GH_TOKEN"])
        if not dynamic and not limit:
            records = []
    else:
        if not limit or not os.environ.get("GH_TOKEN"):
            raise ValueError("Supply a GitHub App installation or a token and explicit repositories")
        if not all(oc.REPO_RE.fullmatch(name) for name in limit):
            raise ValueError("Invalid repository name")
        source = "token"
        records = [api(f"/repos/{name}") for name in sorted(limit)]
    seen = set()
    for r in records:
        name = r["full_name"]
        if r.get("archived") or r.get("disabled") or (limit and name not in limit):
            continue
        owner = r["owner"]
        if (not oc.REPO_RE.fullmatch(name) or name.split("/")[0] != owner["login"]
                or (source != "token" and owner["id"] not in groups)
                or r["id"] in seen or type(r["id"]) is not int):
            raise ValueError("Inconsistent installation inventory")
        seen.add(r["id"])
        group = groups.setdefault(owner["id"], {
            "key": f"{source}:{owner['id']}", "name": owner["login"],
            "all_access": False, "repos": []})
        group["repos"].append({"id": r["id"], "name": name, "private": bool(r["private"])})
    for group in groups.values():
        group["repos"].sort(key=lambda item: item["name"])
    return list(groups.values())


def pulls(state, item):
    repo = item["name"]
    page, seen = 1, set()
    while True:
        if not scope.permits(state, repo, "observe"):
            raise RuntimeError("Scope changed during scan")
        rows = api(f"/repos/{repo}/pulls?state=open&per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("Incomplete PR page")
        for pr in rows:
            head, base = pr["head"]["sha"], pr["base"]["sha"]
            if (pr["base"]["repo"]["id"] != item["id"] or pr["number"] in seen
                    or not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (head, base))
                    or pr["state"] != "open" or type(pr["draft"]) is not bool):
                raise ValueError("Inconsistent open PR inventory")
            seen.add(pr["number"])
            yield {"repo": repo, "id": item["id"], "pr": pr["number"],
                   "head": head, "base": base, "draft": pr["draft"],
                   "created": pr["created_at"], "updated": pr.get("updated_at"),
                   "branch": pr["head"]["ref"]}
        if len(rows) < 100:
            return
        page += 1


def ingest(state, row):
    repo, number, head = row["repo"], row["pr"], row["head"]
    live = api(f"/repos/{repo}/pulls/{number}")
    if live["number"] != number or live["base"]["repo"]["id"] != row["id"]:
        raise ValueError("PR identity changed during scan")
    if (live["state"] != "open" or live["head"]["sha"] != head
            or live["base"]["sha"] != row["base"] or live["draft"] != row["draft"]):
        return {"status": "skipped", "decision": "changed-during-scan"}
    delivery = row["delivery_id"]
    with tempfile.NamedTemporaryFile(mode="w") as f:
        json.dump({"repository": {"full_name": repo}, "action": "synchronize",
                   "pull_request": live}, f)
        f.flush()
        args = cli.build_parser().parse_args(["events", "ingest", "--payload", f.name,
                                               "--delivery-id", delivery])
        args.scan_grant = tuple(row["grant"])
        return cli.cmd_events(args)


def tick(state):
    try:
        discovered = inventory()
        store = event_store.Store(state / "events.sqlite")
        try:
            known = json.loads(store.meta_get("known_repo_ids") or "{}")
            legacy = {row[0] for row in store.cx.execute(
                "SELECT repo FROM reviews UNION SELECT repo FROM checkpoints")} - known.keys()
        finally:
            store.close()
        # Legacy review history is keyed by owner/name. Do not attach it to
        # another repository, or repeat original work under a new name.
        by_id = {v: k for k, v in known.items()}
        for org in discovered:
            for r in org["repos"]:
                if r["name"] in legacy:
                    r["legacy"] = True
                    r["hold"] = (f"Beta history has no repository ID. Verify GitHub ID {r['id']} "
                                 "before linking this history with events adopt-history.")
                elif known.get(r["name"], r["id"]) != r["id"]:
                    r["hold"] = "Name reused. Reconcile repository history before resuming."
                elif by_id.get(r["id"], r["name"]) != r["name"]:
                    r["hold"] = "Renamed from " + by_id[r["id"]] + ". Reconcile history before resuming."
        scope.update_inventory(state, discovered)
    except Exception:
        scope.write(state / "inventory.error", True)
        raise
    (state / "inventory.error").unlink(missing_ok=True)
    with scope.locked(state):
        cfg = oc.apply_to_event_config(pipeline.config_from_env())
        groups = scope.groups(state)
        current = {r["name"]: r for org in groups for r in org["repos"]
                   if r["enabled"] and r["name"] in cfg.repos}
        revisions = {g["key"]: g["revision"] for g in groups}
        grants = {r["name"]: (g["key"], r["id"], r["since"])
                  for g in groups for r in g["repos"] if r["enabled"]}
    # Never replace the last complete scan with a partial page set.
    rows = [dict(row, grant=grants[item["name"]])
            for item in current.values() for row in pulls(state, item)]
    store = event_store.Store(state / "events.sqlite")
    try:
        with scope.locked(state):
            if revisions != {g["key"]: g["revision"] for g in scope.groups(state)}:
                return 0  # Never commit a baseline under a different consent epoch.
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if not store.meta_get("enabled_at"):
                store.meta_set("enabled_at", stamp)
            active = {r: v["id"] for r, v in current.items()}
            # Persist identity before any checkpoint can reference this slug.
            store.meta_set("known_repo_ids", json.dumps({**known, **active}))
            for row in rows:
                # Never reset the retry limit or repeat paid work on upgrade.
                # Reuse the beta key only if the full stored identity agrees.
                legacy = f"poll-{row['repo'].replace('/', '-')}-{row['pr']}-{row['head'][:12]}"
                prior = store.delivery_get(legacy)
                row["delivery_id"] = (
                    legacy if prior and (prior["repo"], prior["pr"], prior["head_sha"])
                    == (row["repo"], row["pr"], row["head"])
                    else f"poll-{row['id']}-{row['pr']}-{row['head']}")
                # A PR opened before consent may have received a push before
                # our first scan. Only baseline an unchanged, non-draft PR.
                updated = datetime.fromisoformat((row.get("updated") or row["created"]).replace("Z", "+00:00")).timestamp()
                cp = store.checkpoint_get(row["repo"], row["pr"])
                since = current[row["repo"]]["since"]
                if since > 10**12:
                    since //= 10**9
                if (not row["draft"] and updated < since
                        and not store.delivery_get(row["delivery_id"])
                        and not cp):
                    cp = {
                        "repo": row["repo"], "pr": row["pr"], "head_branch": row["branch"],
                        "pr_created_at": row["created"], "status": "grandfathered",
                        "baseline_head": row["head"], "last_reviewed_base": row["base"],
                        "note": "Baseline recorded when monitoring started"}
                    store.checkpoint_upsert(cp)
                if (cp and not row["draft"] and cp["status"] == "grandfathered"
                        and cp["baseline_head"] == row["head"]):
                    row["excluded"] = True
            store.meta_set("pipeline", cfg.pipeline)
            store.meta_set("repos", json.dumps(sorted(active)))
            if comments.is_enabled() and comments.armed_at(store) is None:
                comments.arm(store)
            scope.write(state / "scan.json", {"at": stamp, "rows": rows, "revisions": revisions,
                        "comments": comments.is_enabled(),
                        "transport": os.getenv("CODATIEL_EVENTS_TRANSPORT", "fixture"),
                        **scope.destination(state)})
    finally:
        store.close()
    failed = 0
    for row in rows:
        if (row.get("excluded") or not scope.permits(state, row["repo"], "observe")
                or scope.grant(state, row["repo"]) != row["grant"]):
            continue
        try:
            result = ingest(state, row)
            if result.get("status") not in ("completed", "skipped", "queued"):
                failed += 1
        except Exception as exc:
            print(f"Ingest failed ({type(exc).__name__})", file=sys.stderr)
            failed += 1
    if failed:
        raise RuntimeError(f"{failed} failed ingests")
    return len(rows)


def main():
    state = oc.state_dir_from_env()
    if not state:
        raise SystemExit("Set the event state directory")
    state.mkdir(parents=True, exist_ok=True)
    if "--health" in sys.argv:
        marker = state / "poll.last"
        return int(not marker.exists() or time.time() - marker.stat().st_mtime > 900
                   or (state / "poll.error").exists())
    os.environ["CODATIEL_MANAGED"] = "1"
    with (state / "poll.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The lifetime worker lock excludes another packaged poller.
        cfg = pipeline.config_from_env()
        cfg.stale_after_s = 0
        store = event_store.Store(state / "events.sqlite")
        try:
            pipeline.recover(cfg=cfg, store=store)
        finally:
            store.close()
        while True:
            try:
                count = tick(state)
                end = f"ok ingested={count}"
                code = 0
            except Exception as exc:
                end = "failed " + type(exc).__name__
                code = 1
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            message = f"{stamp} poll[worker] END {end}"
            print(message, flush=True)
            with (state / "poll.log").open("a", encoding="utf-8") as log:
                print(message, file=log)
            if code:
                scope.write(state / "poll.error", stamp)
            else:
                (state / "poll.error").unlink(missing_ok=True)
                oc._atomic_write(state / "poll.last", stamp.encode())
            if "--once" in sys.argv:
                return code
            time.sleep(300)


if __name__ == "__main__":
    raise SystemExit(main())
