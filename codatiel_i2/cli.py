"""Codatiel Iteration 2 CLI: scan / index / tail entry points."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from codatiel_i2 import scope
from codatiel_i2.core import coverage as coverage_mod
from codatiel_i2.core import diff as diff_mod


def _record_explicit_superseded(store, cfg, repo, number, head, cost, unknown, reason):
    """Deduplicated superseded explicit-review delivery (collision-safe ID, unknown preserved)."""
    delivery_id = f"explicit:{repo}:{number}:{head}:{int(cfg.clock()*1000000)}:{uuid.uuid4().hex[:8]}"
    return store.delivery_record(
        delivery_id=delivery_id,
        event_type="explicit_review", action="redrive",
        repo=repo, pr=number, head_sha=head,
        decision="skipped:stale_superseded",
        reason=reason,
        cost_usd=(None if unknown else cost),
        detail={"explicit": True, "cost_unknown": bool(unknown)},
        now=cfg.clock())


def _queued_extra_for(store, repo, number):
    """Surfaced queued head after explicit review (no auto-run, informational)."""
    cp = store.checkpoint_get(repo, number)
    qh = (cp or {}).get("queued_head") or ""
    qb = (cp or {}).get("queued_base") or ""
    if qh:
        return {"queued_remaining": {"base": qb, "head": qh},
                "note": "Queued revision retained for the next worker scan."}
    return {}


from codatiel_i2.core import files as files_mod
from codatiel_i2.core import runs as runs_mod
from codatiel_i2.core import workspace as workspace_mod
from codatiel_i2.detectors.noop import NoOpDetector


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codatiel-i2", description="Codatiel Iteration 2 scanner")
    sub = parser.add_subparsers(dest="cmd", required=True)

    scan = sub.add_parser("scan", help="Deterministic inventory/preflight: workspace, diff, classification. No models, no findings.")
    scan.add_argument("--repo", default="")
    scan.add_argument("--pr", default="")
    scan.add_argument("--repo-root", default="")
    scan.add_argument("--base", default="")
    scan.add_argument("--head", default="")
    scan.add_argument("--runs-root", default="runs")
    scan.add_argument("--work-root", default=".codatiel-i2-work")
    scan.add_argument("--detectors", default="none", help="comma list; 'none' runs no-op pipeline")

    index = sub.add_parser("index", help="Build main-branch index (Phase B skeleton).")
    index.add_argument("--repo-root", required=True)
    index.add_argument("--repo-id", required=True)
    index.add_argument("--commit", required=True)
    index.add_argument("--out", required=True)

    tail = sub.add_parser("tail", help="Discover open PRs and scan changed ones (report-only).")
    tail.add_argument("--repo", required=True)
    tail.add_argument("--runs-root", default="runs")
    tail.add_argument("--state", default="tailer_state.json")
    tail.add_argument("--limit", type=int, default=20)

    review = sub.add_parser("review", help="Canonical agentic review: local pair or GitHub PR.")
    review.add_argument("--repo-root", default="", help="local git repo (pair mode)")
    review.add_argument("--base", default="")
    review.add_argument("--head", default="")
    review.add_argument("--repo", default="", help="owner/name (PR mode)")
    review.add_argument("--pr", default="", help="PR number (PR mode)")
    review.add_argument("--model", default="",
                        help="scripted:<scenario.json> for mock runs, or "
                             "luna|haiku|gemma (provider wiring, M4)")
    review.add_argument("--runs-root", default="runs")
    review.add_argument("--work-root", default=".codatiel-i2-work")
    review.add_argument("--max-turns", type=int, default=12)
    review.add_argument("--max-spend-usd", type=float, default=None,
                        help="per-review ceiling (default: profile or "
                             "CODATIEL_I2_SPEND_CEILING_USD or 5.0)")
    review.add_argument("--expected-base", default="",
                        help="refuse PR review unless live base matches")
    review.add_argument("--expected-head", default="",
                        help="refuse PR review unless live head matches")

    deliver = sub.add_parser("deliver-shadow", help="Deliver a run's shadow digest.")
    deliver.add_argument("--run-dir", required=True)
    deliver.add_argument("--to", required=True,
                         help="comma-separated recipient addresses")
    deliver.add_argument("--sender", default="",
                         help="envelope sender address (required; no default is assumed)")
    deliver.add_argument("--transport", default="smtp2go",
                         help="smtp2go (ops) or fixture (tests/gates)")
    deliver.add_argument("--context", default="",
                         help="event label added to the digest header "
                              "(e.g. dev:owner/repo#123); evidence untouched")

    watcher = sub.add_parser("watcher", help="v0.1.0 continuous shadow-review watcher.")
    watcher.add_argument("op", choices=["activate", "run-once", "daemon",
                                        "status", "backfill",
                                        "replay-delivery", "pause-repo",
                                        "resume-repo", "reconcile",
                                        "settle-override"],
                         help="run-once: single poll; daemon: loop until "
                              "SIGTERM; status: state summary; backfill: "
                              "run-once; replay-delivery: "
                              "resend one run's digest without new inference; "
                              "settle-override: flag one pending PR for "
                              "immediate review (--repos single, --pr, --by, "
                              "--reason required)")
    watcher.add_argument("--repos", default="",
                         help="comma-separated owner/name allowlist "
                              "(default: CODATIEL_WATCH_REPOS)")
    watcher.add_argument("--to", default="",
                         help="comma-separated recipients "
                              "(default: CODATIEL_WATCH_TO)")
    watcher.add_argument("--sender", default="",
                         help="envelope sender (default: CODATIEL_WATCH_SENDER)")
    watcher.add_argument("--state", default="",
                         help="state file (default: CODATIEL_WATCH_STATE)")
    watcher.add_argument("--runs-root", default="",
                         help="default: CODATIEL_WATCH_RUNS")
    watcher.add_argument("--work-root", default="",
                         help="default: CODATIEL_WATCH_WORK")
    watcher.add_argument("--interval", type=int, default=-1,
                         help="daemon poll seconds (-1: env/default 300)")
    watcher.add_argument("--spend-cap", type=float, default=-1.0,
                         help="total pilot cap USD (-1: env/default 5.0)")
    watcher.add_argument("--run-dir", default="",
                         help="replay-delivery/reconcile target run dir")
    watcher.add_argument("--pr", default="",
                         help="directed backfill PR number (single --repos entry)")
    watcher.add_argument("--actual-usd", type=float, default=None,
                         help="reconcile: provider-confirmed actual USD")
    watcher.add_argument("--note", default="",
                         help="reconcile: evidence note (required)")
    watcher.add_argument("--by", default="",
                         help="settle-override: who requested it (required)")
    watcher.add_argument("--reason", default="",
                         help="settle-override: why now (required)")

    events = sub.add_parser("events", help="Event-driven incremental review pipeline (TEST/DEV operational verification).")
    events.add_argument("op", choices=["enable", "ingest", "status",
                                       "dashboard", "reset-spend", "recover",
                                       "review", "resume-semdup",
                                       "bind-identity", "adopt-history", "github-arm",
                                       "github-publish"],
                        help="enable: watermark + grandfather open PRs (no "
                             "inference); ingest: process one webhook payload; "
                             "status/dashboard: operational state; "
                             "reset-spend: zero env ledger (no auto-backlog); "
                             "recover: mark stale in-flight interrupted; "
                             "review: operator-explicit single re-drive; "
                             "resume-semdup: continue semdup for a pinned "
                             "delta at an approved ceiling (no emails); "
                             "bind-identity: attest the (repo, PR, SHAs, run) "
                             "binding for a legacy run dir, corroborated "
                             "against the reviews table (no inference); "
                             "github-arm: write the GitHub-comments arming "
                             "watermark (immutable; only later reviews may "
                             "publish); github-publish: post one "
                             "consolidated PR comment for a bound completed "
                             "run dir (needs CODATIEL_GITHUB_COMMENTS=on)")
    events.add_argument("--payload", default="",
                        help="ingest: webhook JSON body file")
    events.add_argument("--delivery-id", default="",
                        help="ingest: X-GitHub-Delivery value")
    events.add_argument("--signature", default="",
                        help="ingest: X-Hub-Signature-256 value")
    events.add_argument("--pr", default="",
                        help="review: explicit PR number re-drive")
    events.add_argument("--repo-id", type=int, help="adopt-history: verified numeric GitHub repository ID")
    events.add_argument("--repo", default="",
                        help="resume-semdup: owner/name under review")
    events.add_argument("--head", default="",
                        help="review: explicit head SHA re-drive")
    events.add_argument("--base", default="",
                        help="review: explicit base SHA re-drive; "
                             "resume-semdup: pinned base SHA")
    events.add_argument("--run-dir", default="",
                        help="resume-semdup: completed run dir whose "
                             "artifacts identify the delta and prior spend")
    events.add_argument("--stale-after", type=float, default=-1.0,
                        help="recover: in-flight age seconds to mark "
                             "interrupted (-1: env/default 3600)")
    events.add_argument("--ceiling", type=float, default=-1.0,
                        help="resume-semdup: approved whole-PR remainder "
                             "ceiling in USD for the resumed stage")
    events.add_argument("--superseded-by", type=int, default=None,
                        help="github-publish: PR number that supersedes the "
                             "review's PR (publication refused, email-only)")
    semdup = sub.add_parser("semdup", help="DEV semantic-duplication shadow worker (report-only; TEST/Production untouched).")
    semdup.add_argument("op", choices=["config-check", "build-base",
                                       "process-event", "report"],
                        help="config-check: validate DEV semdup env (no "
                             "secrets echoed); build-base: synchronous "
                             "persistent base-index build; process-event: "
                             "process one PR delta; report: render latest "
                             "run (optionally digest it)")
    semdup.add_argument("--payload", default="",
                        help="process-event: delta JSON file "
                             "{repo, pr, base_rev, head_rev, action?}")
    semdup.add_argument("--delivery-id", default="",
                        help="process-event: stable delivery identity "
                             "(replays never repeat inference)")
    semdup.add_argument("--repo-path", default="",
                        help="build-base/process-event: local git checkout "
                             "of the repo")
    semdup.add_argument("--repo", default="",
                        help="build-base/report: repository full name")
    semdup.add_argument("--pr", default="", help="report: PR number")
    semdup.add_argument("--rev", default="",
                        help="build-base: base revision SHA")
    semdup.add_argument("--head", default="",
                        help="report: restrict to head SHA prefix")
    semdup.add_argument("--grandfather", action="store_true",
                        help="process-event: PR predates DEV enable; "
                             "baseline only, no inference")
    semdup.add_argument("--send", action="store_true",
                        help="report: digest to the configured DEV "
                             "destination only (never a PR comment)")

    dash = sub.add_parser("dashboard", help="Local operator dashboard "
                                           "(loopback-only HTTP; overview + "
                                           "settings).")
    dash.add_argument("--port", type=int, default=8487,
                      help="local port to bind (default 8487; 0 = "
                           "ephemeral)")
    dash.add_argument("--host", default="127.0.0.1",
                      help="bind address; loopback only "
                           "(non-loopback hosts are refused)")
    dash.add_argument("--state-dir", default="",
                      help="env state dir holding events.sqlite "
                           "(default: CODATIEL_DEV_STATE or "
                           "CODATIEL_TEST_STATE)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "scan":
        payload = cmd_scan(args)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0 if payload.get("status") == "ready" else 1
    if args.cmd == "index":
        payload = cmd_index(args)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0
    if args.cmd == "tail":
        payload = cmd_tail(args)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0
    if args.cmd == "review":
        payload = cmd_review(args)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0 if payload.get("status") == "complete" else 1
    if args.cmd == "deliver-shadow":
        payload = cmd_deliver_shadow(args)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        from codatiel_i2.service import _receipt_delivered
        delivered = _receipt_delivered(payload.get("transport_receipt"), len(payload.get("to") or []))
        return 0 if delivered or payload.get("preview") else 1
    if args.cmd == "watcher":
        payload = cmd_watcher(args)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0 if payload.get("status") in ("ok", "delivered",
                                              "duplicate-suppressed",
                                              "paused", "resumed",
                                              "override-set") else 1
    if args.cmd == "events":
        payload = cmd_events(args)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0 if payload.get("status") in ("ok", "completed",
                                              "skipped", "queued",
                                              "needs_attention", "posted", "complete") else 1
    if args.cmd == "semdup":
        from codatiel_i2.semdup_dev import cli_ops as semdup_ops
        if args.op != "config-check" and scope.configured_state():
            payload = {"status": "failed", "stage": "config",
                       "error": "Use the managed event worker for duplicate-code checks."}
        elif args.op == "config-check":
            payload = semdup_ops.cmd_config_check(args)
        elif args.op == "build-base":
            payload = semdup_ops.cmd_build_base(args)
        elif args.op == "process-event":
            payload = semdup_ops.cmd_process_event(args)
        elif args.op == "report":
            payload = semdup_ops.cmd_report(args)
        else:
            payload = {"status": "failed", "stage": "config",
                       "error": f"unknown semdup op {args.op!r}"}
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0 if payload.get("status") in ("ok", "complete", "completed",
                                              "partial", "skipped",
                                              "grandfathered", "deferred",
                                              "indexing") else 1
    if args.cmd == "dashboard":
        return cmd_dashboard(args)
    return 1


_SQLITE_SUFFIX = ".sqlite"


_DEFAULT_WORK_ROOT = ".codatiel-i2-work"


def watcher_config_from_env(args: Any) -> Any:
    import os
    from codatiel_i2 import watcher_manager as mgr_mod

    def pick(flag: str, env: str, default: str = "") -> str:
        return (flag or os.environ.get(env, "") or default).strip()

    repos_raw = pick(args.repos, "CODATIEL_WATCH_REPOS")
    repos = ([r.strip() for r in repos_raw.split(",") if r.strip()]
             if repos_raw else None)
    exclude = [r.strip() for r in
               pick("", "CODATIEL_WATCH_EXCLUDE").split(",") if r.strip()]
    to = [a.strip() for a in
          pick(args.to, "CODATIEL_WATCH_TO").split(",") if a.strip()]
    sender = pick(args.sender, "CODATIEL_WATCH_SENDER")
    state = pick(args.state, "CODATIEL_WATCH_STATE", "watcher_state.json")
    runs_root = pick(args.runs_root, "CODATIEL_WATCH_RUNS", "runs")
    work_root = pick(args.work_root, "CODATIEL_WATCH_WORK",
                     _DEFAULT_WORK_ROOT)
    interval = int(args.interval) if args.interval is not None and args.interval >= 0 \
        else int(os.environ.get("CODATIEL_WATCH_INTERVAL", "300"))
    cap = float(args.spend_cap) if args.spend_cap is not None and args.spend_cap >= 0 \
        else float(os.environ.get("CODATIEL_WATCH_SPEND_CAP", "5.0"))
    daily = float(os.environ.get("CODATIEL_WATCH_DAILY_CAP", "2.0"))
    seed = float(os.environ.get("CODATIEL_WATCH_SEED_SPENT", "0"))
    cfg = mgr_mod.ManagerConfig(
        repos=repos, exclude=exclude,
        runs_root=Path(runs_root), work_root=Path(work_root),
        recipients=to, sender=sender, spend_total_cap_usd=cap,
        spend_seed_usd=seed, spend_daily_cap_usd=daily,
        per_poll_cap=int(os.environ.get("CODATIEL_WATCH_PER_POLL_CAP",
                                        "3")),
        settle_quiet_s=float(os.environ.get("CODATIEL_SETTLE_QUIET_S",
                                            "900")),
        settle_max_deferral_s=float(os.environ.get(
            "CODATIEL_SETTLE_MAX_DEFERRAL_S", "3600")))
    return cfg, state, interval


def cmd_watcher(args: Any) -> dict:
    import os
    import time as _time
    from codatiel_i2 import watcher as watcher_mod
    from codatiel_i2 import watcher_manager as mgr_mod
    from codatiel_i2 import watcher_store as store_mod

    op = args.op
    cfg, state_path, interval = watcher_config_from_env(args)
    if scope.configured_state() and op != "status":
        return {"status": "failed", "stage": "config",
                "error": "Managed installations use the event worker only."}
    if op == "activate":
        try:
            store = store_mod.Store(
                Path(state_path).with_suffix(_SQLITE_SUFFIX))
        except store_mod.StoreError as exc:
            return {"status": "failed", "stage": "store",
                    "error": str(exc)}
        try:
            at = store.activate()
        except store_mod.StoreError as exc:
            return {"status": "failed", "stage": "activate",
                    "error": str(exc)}
        finally:
            store.close()
        return {"status": "ok", "activated_at": at}
    if op == "status":
        try:
            store = store_mod.Store(
                Path(state_path).with_suffix(_SQLITE_SUFFIX))
        except store_mod.StoreError as exc:
            return {"status": "failed", "stage": "store",
                    "error": str(exc)}
        try:
            auth_mode, _ = watcher_mod.resolve_github_auth()
        except RuntimeError as exc:
            auth_mode = f"missing: {exc}"
        try:
            activated = store.require_activated()
        except store_mod.StoreError as exc:
            activated = f"missing: {exc}"
        return {"status": "ok",
                "auth": auth_mode,
                "activated_at": activated,
                "repos": cfg.repos, "exclude": cfg.exclude,
                "recipients": cfg.recipients,
                "spend_total_usd": store.spend_total(),
                "reserved_usd": store.reserved_total(),
                "spend_cap_usd": cfg.spend_total_cap_usd,
                "queued": store.count_status("queued"),
                "running": store.count_status("running"),
                "delivered": store.count_status("delivered")}
    if op in ("pause-repo", "resume-repo"):
        if not args.repos:
            return {"status": "failed", "stage": "config",
                    "error": "pass --repos owner/name,..."}
        try:
            from codatiel_i2 import watcher_store as _sm
            _st = _sm.Store(Path(state_path).with_suffix(_SQLITE_SUFFIX))
        except Exception as exc:
            return {"status": "failed", "stage": "store",
                    "error": str(exc)}
        try:
            _st.cx.execute("CREATE TABLE IF NOT EXISTS repos_paused("
                           "repo TEXT PRIMARY KEY)")
            _st.cx.commit()
            for repo in [r.strip() for r in args.repos.split(",")
                         if r.strip()]:
                if op == "pause-repo":
                    _st.cx.execute("INSERT OR IGNORE INTO repos_paused(repo)"
                                   " VALUES(?)", (repo,))
                else:
                    _st.cx.execute("DELETE FROM repos_paused WHERE repo=?",
                                   (repo,))
            _st.cx.commit()
        except Exception as exc:
            return {"status": "failed", "stage": "store",
                    "error": str(exc)}
        finally:
            _st.close()
        return {"status": "paused" if op == "pause-repo" else "resumed",
                "repos": args.repos}
    if op == "reconcile":
        return cmd_watcher_reconcile(args)
    if op == "settle-override":
        repos = [r.strip() for r in (args.repos or "").split(",")
                 if r.strip()]
        if len(repos) != 1 or not args.pr:
            return {"status": "failed", "stage": "config",
                    "error": "settle-override needs one --repos entry and --pr"}
        try:
            number = int(args.pr)
        except (TypeError, ValueError):
            return {"status": "failed", "stage": "config",
                    "error": "settle-override needs a numeric --pr"}
        if not args.by or not args.reason:
            return {"status": "failed", "stage": "config",
                    "error": "settle-override needs --by and --reason"}
        try:
            _st = store_mod.Store(
                Path(state_path).with_suffix(_SQLITE_SUFFIX))
        except Exception as exc:
            return {"status": "failed", "stage": "store",
                    "error": str(exc)}
        try:
            import time as _time2
            row = _st.set_pending_override(
                repos[0], number, by=args.by, reason=args.reason,
                now=_time2.time())
        except Exception as exc:
            return {"status": "failed", "stage": "settle-override",
                    "error": str(exc)}
        finally:
            _st.close()
        return {"status": "override-set",
                "pr": f"{repos[0]}#{number}",
                "by": row.get("override_by"),
                "reason": row.get("override_reason")}
    if op == "replay-delivery":
        return cmd_watcher_replay(args)
    if op == "backfill":
        return cmd_watcher_backfill(args)
    try:
        auth_mode, app = watcher_mod.resolve_github_auth()
    except RuntimeError as exc:
        return {"status": "failed", "stage": "auth", "error": str(exc)}
    if auth_mode == "token" and not cfg.repos:
        return {"status": "failed", "stage": "config",
                "error": "token mode needs an explicit allowlist: pass "
                         "--repos or CODATIEL_WATCH_REPOS"}
    if not cfg.recipients or not cfg.sender:
        return {"status": "failed", "stage": "config",
                "error": "recipients and sender required (--to/--sender or env)"}
    try:
        store = store_mod.Store(Path(state_path).with_suffix(_SQLITE_SUFFIX))
        store.require_activated()
    except store_mod.StoreError as exc:
        if op == "daemon":
            # Awaiting first activation is a normal pre-operational state,
            # not a crash: hold the loop (and the lease-free heartbeat)
            # until an operator activates.
            import signal as _signal

            held = {"flag": False}

            def _hold(signum: int, frame: Any) -> None:
                held["flag"] = True

            _signal.signal(_signal.SIGTERM, _hold)
            _signal.signal(_signal.SIGINT, _hold)
            store.close()
            while not held["flag"]:
                _time.sleep(30)
            return {"status": "ok", "stopped": True,
                    "note": "stopped before activation"}
        return {"status": "failed", "stage": "store", "error": str(exc)}

    def sender(run_dir: Any, subject: str, body: str) -> dict:
        if run_dir is None:
            from codatiel_i2.delivery import smtp2go as smtp_mod
            return smtp_mod.send_email(cfg.recipients, cfg.sender,
                                       subject, body)
        from codatiel_i2 import service as service_mod
        return service_mod.deliver_shadow(
            run_dir, to=cfg.recipients, sender=cfg.sender,
            subject=subject, text_body=body)["transport_receipt"]

    if auth_mode == "app":
        try:
            os.environ["GH_TOKEN"] = app.token()
        except Exception as exc:
            return {"status": "failed", "stage": "auth", "error": str(exc)}

        def _app_repos() -> tuple[list[str] | None, str]:
            try:
                from codatiel_i2.github import app_auth as _am
                token = app.token()
                os.environ["GH_TOKEN"] = token
                names = _am.active_repo_names(
                    _am.list_installation_repos(token))
                return names, ""
            except Exception as exc:
                return None, f"{type(exc).__name__}: {exc}"
        lister = _app_repos
    else:
        lister = None
    if not (store.spend_get("seed_usd") or 0.0) > 0.0:
        store.spend_set("seed_usd", cfg.spend_seed_usd)
    mgr = mgr_mod.Manager(cfg, store, sender=sender, list_repos=lister)
    try:
        mgr.check_in()
    except store_mod.StoreError as exc:
        return {"status": "failed", "stage": "lease",
                "error": str(exc)}
    recovery = mgr.recover()
    import signal as _signal
    stop = {"flag": False}

    def _handle(signum: int, frame: Any) -> None:
        mgr.stop()
        stop["flag"] = True

    if op == "daemon":
        _signal.signal(_signal.SIGTERM, _handle)
        _signal.signal(_signal.SIGINT, _handle)
    while True:
        try:
            mgr.check_in()
        except store_mod.StoreError as exc:
            return {"status": "failed", "stage": "lease",
                    "error": str(exc), "recovery": recovery}
        if auth_mode == "app":
            try:
                os.environ["GH_TOKEN"] = app.token()
            except Exception as exc:
                if op != "daemon":
                    return {"status": "failed", "stage": "auth",
                            "error": str(exc)}
                _time.sleep(min(interval, 300))
                continue
        try:
            summary = mgr.cycle()
        except store_mod.StoreError as exc:
            return {"status": "failed", "stage": "store",
                    "error": str(exc), "recovery": recovery}
        summary["recovery"] = recovery
        recovery = {"adopted": 0, "requeued": 0, "delivered_adopted": 0}
        Path(str(state_path) + ".heartbeat").write_text(
            json.dumps({"ts": _time.time(),
                        "spend_total_usd": store.spend_total(),
                        "summary": summary}, ensure_ascii=False),
            encoding="utf-8")
        if op != "daemon":
            summary["status"] = "ok"
            try:
                store.release_lease(mgr.instance_id)
            except Exception:
                pass
            store.close()
            return summary
        if stop["flag"]:
            summary["status"] = "ok"
            summary["stopped"] = True
            try:
                store.release_lease(mgr.instance_id)
            except Exception:
                pass
            store.close()
            return summary
        _time.sleep(interval)


def cmd_watcher_replay(args: Any) -> dict:
    """Resend one run's exact digest bytes without new inference.

    Store-backed: the deliveries table is authoritative. An already
    delivered (run_dir, body_sha) is suppressed as a duplicate; anything
    else resends the identical bytes via the manager email path.
    """
    import hashlib as _hashlib
    import os
    from codatiel_i2 import watcher as watcher_mod
    from codatiel_i2 import watcher_manager as mgr_mod
    from codatiel_i2 import watcher_store as store_mod

    cfg, state_path, _interval = watcher_config_from_env(args)
    run_dir = Path(args.run_dir or "")
    if not run_dir.is_dir():
        return {"status": "failed", "stage": "delivery",
                "error": f"no such run dir {args.run_dir!r}"}
    to = [a.strip() for a in (args.to or os.environ.get(
        "CODATIEL_WATCH_TO", "") or "").split(",") if a.strip()]
    sender = (args.sender or os.environ.get("CODATIEL_WATCH_SENDER", "")
              ).strip()
    if not to or not sender:
        return {"status": "failed", "stage": "delivery",
                "error": "recipients and sender required"}
    try:
        run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        metrics = json.loads((run_dir / "metrics.json").read_text(
            encoding="utf-8"))
    except Exception as exc:
        return {"status": "failed", "stage": "delivery",
                "error": f"unreadable run record: {exc}"}
    identity = {"repo": run.get("repo"), "number": run.get("pr_number"),
                "url": run.get("pr_url"), "base": run.get("base_sha"),
                "head": run.get("head_sha")}
    try:
        subj, body = mgr_mod.build_email(identity, run_dir)
    except ValueError as exc:
        return {"status": "failed", "stage": "delivery",
                "error": f"identity invalid, delivery blocked: {exc}"}
    sha = _hashlib.sha256(body.encode()).hexdigest()
    try:
        store = store_mod.Store(Path(state_path).with_suffix(_SQLITE_SUFFIX))
    except store_mod.StoreError as exc:
        return {"status": "failed", "stage": "store", "error": str(exc)}
    existing = store.get_delivery(str(run_dir), sha)
    if existing and existing["status"] == "delivered":
        store.close()
        return {"status": "duplicate-suppressed", "subject": subj,
                "body_sha256": sha,
                "email_id": (existing.get("receipt") or {}).get("email_id")}
    # Adopt on-disk receipts (crash orphans): a delivered delivery.json
    # suppresses the resend and is adopted into the store.
    disk_path = run_dir / "delivery.json"
    if disk_path.exists():
        try:
            disk = json.loads(disk_path.read_text(encoding="utf-8"))
            from codatiel_i2 import watcher as _wm
            if (_wm.classify_receipt(disk.get("transport_receipt"))
                    == "delivered"
                    and disk.get("body_sha256") == sha):
                store.record_delivery(str(run_dir), sha, subj, "delivered",
                                      disk.get("transport_receipt") or {})
                store.close()
                return {"status": "duplicate-suppressed", "subject": subj,
                        "body_sha256": sha, "adopted_from_disk": True,
                        "email_id": (disk.get("transport_receipt") or {}
                                     ).get("email_id")}
        except Exception:
            pass
    from codatiel_i2 import service as service_mod

    def _send(t: list[str], s_: str, b: str) -> dict:
        return service_mod.deliver_shadow(
            str(run_dir), to=t, sender=sender, subject=s_,
            text_body=b)["transport_receipt"]

    try:
        receipt = _send(to, subj, body)
    except Exception as exc:
        store.record_delivery(str(run_dir), sha, subj, "failed",
                              {"error": f"{type(exc).__name__}: {exc}"})
        store.close()
        return {"status": "failed", "stage": "delivery",
                "error": f"{type(exc).__name__}: {exc}"}
    result = watcher_mod.classify_receipt(receipt)
    store.record_delivery(str(run_dir), sha, subj, result, receipt)
    store.close()
    return {"status": "delivered" if result == "delivered" else "failed",
            "subject": subj, "body_sha256": sha, "receipt": receipt}


def cmd_watcher_reconcile(args: Any) -> dict:
    """Replace an unknown-usage reservation with provider-confirmed actuals.

    Requires the run dir and the actual billed USD (from the provider
    dashboard) plus an evidence note. Releases the $1.00 conservative
    reservation and debits actuals instead.
    """
    from codatiel_i2 import watcher_store as store_mod

    cfg, state_path, _interval = watcher_config_from_env(args)
    run_dir = (args.run_dir or "").strip()
    if not run_dir:
        return {"status": "failed", "stage": "config",
                "error": "pass --run-dir"}
    if args.actual_usd is None or not (args.note or "").strip():
        return {"status": "failed", "stage": "config",
                "error": "pass --actual-usd and --note (evidence required)"}
    try:
        store = store_mod.Store(Path(state_path).with_suffix(_SQLITE_SUFFIX))
    except store_mod.StoreError as exc:
        return {"status": "failed", "stage": "store", "error": str(exc)}
    row = store.cx.execute(
        "SELECT repo, pr, base, head, usd, spend_unknown, reserved_usd "
        "FROM pairs WHERE run_dir=?", (run_dir,)).fetchone()
    if not row:
        store.close()
        return {"status": "failed", "stage": "config",
                "error": "no pair recorded for that run dir"}
    repo, pr, base, head, _usd, unknown, reserved = row
    if not unknown:
        store.close()
        return {"status": "failed", "stage": "config",
                "error": "pair accounting is already known; nothing to do"}
    import time as _t
    day = _t.strftime("%Y-%m-%d", _t.gmtime())
    store.set_status(repo, pr, base, head, store.get_pair(
        repo, pr, base, head)["status"], usd=float(args.actual_usd),
                     spend_unknown=0, reserved_usd=0.0,
                     note=f"reconciled: {args.note.strip()}")
    store.spend_add(day, float(args.actual_usd))
    store.close()
    return {"status": "ok", "run_dir": run_dir,
            "actual_usd": float(args.actual_usd)}


def cmd_watcher_backfill(args: Any) -> dict:
    """Directed manual backfill of ONE repo+PR. Outside the polling path.

    Validates eligibility (open, not draft, valid SHAs) but bypasses the
    activation createdAt gate: the operator explicitly names the pair.
    Still subject to budget and delivery rules. One review only.
    """
    import time as _time
    from codatiel_i2 import watcher_eligibility as _E
    from codatiel_i2 import watcher_manager as _M
    from codatiel_i2 import watcher_store as _S

    cfg, state_path, _interval = watcher_config_from_env(args)
    repos = [r.strip() for r in (args.repos or "").split(",") if r.strip()]
    if len(repos) != 1 or not args.pr:
        return {"status": "failed", "stage": "config",
                "error": "directed backfill needs exactly --repos R and --pr N"}
    try:
        number = int(args.pr)
    except ValueError:
        return {"status": "failed", "stage": "config",
                "error": f"invalid --pr {args.pr!r}"}
    try:
        store = _S.Store(Path(state_path).with_suffix(_SQLITE_SUFFIX))
        store.require_activated()
    except _S.StoreError as exc:
        return {"status": "failed", "stage": "store", "error": str(exc)}
    if not cfg.recipients or not cfg.sender:
        store.close()
        return {"status": "failed", "stage": "config",
                "error": "recipients and sender required"}
    from codatiel_i2 import watcher as _W
    try:
        _mode, _app = _W.resolve_github_auth()
        if _mode == "app":
            import os as _os
            _os.environ["GH_TOKEN"] = _app.token()
    except RuntimeError as exc:
        store.close()
        return {"status": "failed", "stage": "auth", "error": str(exc)}

    def _sender(run_dir: Any, subject: str, body: str) -> dict:
        from codatiel_i2 import service as _S2
        return _S2.deliver_shadow(
            run_dir, to=cfg.recipients, sender=cfg.sender,
            subject=subject, text_body=body)["transport_receipt"]

    mgr = _M.Manager(cfg, store, sender=_sender)
    try:
        mgr.check_in()
    except _S.StoreError as exc:
        store.close()
        return {"status": "failed", "stage": "lease", "error": str(exc)}
    import time as _t2
    if mgr.availability(_t2.strftime("%Y-%m-%d", _t2.gmtime())) <= 0:
        store.close()
        return {"status": "paused", "stage": "budget",
                "error": "spend caps exhausted; backfill refused"}
    raw, err = _E.fetch_pr(repos[0], number)
    if raw is None:
        store.close()
        return {"status": "failed", "stage": "fetch", "error": err}
    vpr, reason = _E.validate_pr_metadata(repos[0], raw)
    if vpr is None:
        store.close()
        return {"status": "failed", "stage": "validate",
                "error": reason}
    if vpr.is_draft or vpr.merged_at or vpr.state != "OPEN":
        store.close()
        return {"status": "failed", "stage": "validate",
                "error": "not open/ready (manual backfill still requires "
                         "open, ready, unmerged)"}
    store.upsert_pair(vpr.repo, vpr.number, vpr.base_sha, vpr.head_sha,
                      pr_url=vpr.url, pr_created_at=vpr.created_at)
    store.set_status(vpr.repo, vpr.number, vpr.base_sha, vpr.head_sha,
                     "eligible", note="manual directed backfill")
    rec = mgr.dispatch(vpr.repo, vpr.number, vpr.base_sha, vpr.head_sha,
                         mgr.day())
    store.close()
    return {"status": "ok", "backfill": rec}
def cmd_scan(args) -> dict:
    started = time.monotonic()
    runs_root = Path(args.runs_root)
    work_root = Path(args.work_root)

    if args.repo_root and args.base and args.head:
        ws = workspace_mod.prepare_local_workspace(Path(args.repo_root), args.base, args.head, work_root)
        repo_label = str(Path(args.repo_root).resolve())
        diff_repo = Path(args.repo_root)
    elif args.repo and args.pr:
        if scope.configured_state():
            return {"status": "failed", "error": "Use the managed event worker for GitHub scans."}
        ws = workspace_mod.prepare_github_workspace(args.repo, int(args.pr), work_root)
        repo_label = args.repo
        diff_repo = Path(ws.head_dir) if ws.status == "ready" else Path(".")
    else:
        return {"status": "failed", "error": "scan needs --repo-root/--base/--head or --repo/--pr"}

    if ws.status != "ready":
        return {"status": "failed", "error": ws.error, "workspace": ws.to_dict()}

    from codatiel_i2.common.git import GitError

    try:
        changes = diff_mod.changed_files(diff_repo, ws.base_sha, ws.head_sha)
    except GitError as exc:
        return {"status": "failed", "error": f"diff failed: {exc}", "workspace": ws.to_dict()}
    binary_paths = {row["path"] for row in changes if row.get("is_binary")}
    classification = files_mod.classify_changes(changes, binary_paths=binary_paths)
    if not classification.get("accounting_complete"):
        return {"status": "failed", "error": "file accounting incomplete", "workspace": ws.to_dict()}

    # Detector pipeline (Phase A: no-op unless explicitly enabled).
    detectors = [d.strip() for d in str(args.detectors).split(",") if d.strip()] if args.detectors else []
    candidates: dict[str, list] = {d: [] for d in runs_mod.CANDIDATE_FILES}
    evidence: list[dict] = []
    verifications: list[dict] = []
    findings: list[dict] = []
    if "noop" in detectors:
        noop = NoOpDetector()
        change_set = {"changes": changes, "classification": classification}
        app = noop.applicable(change_set)
        _ = app  # recorded in metrics
    coverage = coverage_mod.empty_coverage()

    from codatiel_i2 import __version__ as _pkg_version

    config = {"detectors": detectors, "models": "none", "index": "none",
              "codatiel_i2_version": _pkg_version}
    scan_key = runs_mod.scan_key_for(repo_label, ws.base_sha, ws.head_sha, config)
    tool_ledger: list[dict] = []
    model_ledger: list[dict] = []
    metrics = {
        "schema_version": "codatiel_i2.metrics.v1",
        "runtime_seconds": round(time.monotonic() - started, 3),
        "changed_files": len(changes),
        "classified_files": classification.get("classified", 0),
        "findings": len(findings),
        "main_model_tokens": 0,
        "breadth_model_tokens": 0,
        "tool_calls": len(tool_ledger),
        "model_calls": len(model_ledger),
        "detectors_requested": detectors,
    }
    run_dir = None
    run_id = ""
    last_collision: Exception | None = None
    for _ in range(3):
        run_id = runs_mod.new_run_id()
        candidate = runs_mod.new_run_dir(runs_root, scan_key, run_id)
        try:
            runs_mod.write_run(run_dir=candidate, scan_key=scan_key, run_id=run_id,
                               repo=repo_label, base_sha=ws.base_sha, head_sha=ws.head_sha,
                               config=config,
                               workspace=ws.to_dict(), changes=changes, classification=classification,
                               coverage=coverage, candidates=candidates, evidence=evidence,
                               verifications=verifications, findings=findings, metrics=metrics,
                               tool_calls=tool_ledger, model_calls=model_ledger)
            run_dir = candidate
            break
        except FileExistsError as exc:
            last_collision = exc
            continue
    if run_dir is None:
        return {"status": "failed", "error": f"run_id collision after retries: {last_collision}"}
    return {"status": "ready", "run_dir": str(run_dir), "repo": repo_label,
            "scan_key": scan_key, "run_id": run_id,
            "base_sha": ws.base_sha, "head_sha": ws.head_sha,
            "changed_files": len(changes), "findings": 0}


def cmd_index(args) -> dict:
    from codatiel_i2.index.build import build_index
    from codatiel_i2.index.store import open_index

    conn = open_index(Path(args.out))
    result = build_index(Path(args.repo_root), args.repo_id, args.commit, conn)
    conn.close()
    return {"status": "ok", **result, "out": args.out}


def cmd_tail(args) -> dict:
    if scope.configured_state():
        return {"status": "failed", "error": "Use the managed event worker for GitHub scans."}
    from codatiel_i2.github import tailer as tailer_mod

    prs, error = tailer_mod.discover_prs(args.repo, args.limit)
    if prs is None:
        return {"status": "failed", "error": error}
    state = tailer_mod.load_state(Path(args.state))
    scanned: list[dict] = []
    skipped = 0
    for pr in prs:
        head_sha = str(pr.get("headRefOid") or "")
        should, reason = tailer_mod.note_seen(state, args.repo, int(pr.get("number")), head_sha)
        if not should:
            skipped += 1
            continue
        result = tailer_mod.scan_pr(args.repo, int(pr.get("number")), Path(args.runs_root))
        if tailer_mod.scan_succeeded(result):
            tailer_mod.note_success(state, args.repo, int(pr.get("number")), head_sha)
        scanned.append({"pr": pr.get("number"), "head_sha": head_sha, **result})
    Path(args.state).write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"status": "ok", "discovered": len(prs), "scanned": len(scanned), "skipped": skipped, "runs": scanned}


def cmd_review(args) -> dict:
    """Canonical agentic review: local revision pair or GitHub PR.

    scripted:<scenario.json> for mock runs; luna|haiku|gemma build real
    backends through providers (credentials required). Anything else fails
    loudly: no static fallback.
    """
    if scope.configured_state():
        return {"status": "failed", "stage": "config",
                "error": "Use events review with a monitored repository and verified PR head."}
    from codatiel_i2 import providers as providers_mod
    from codatiel_i2 import service as service_mod

    spec = args.model or ""
    rate: dict[str, Any] = {}
    rate_status = "unconfirmed"
    model_settings = None
    profile_ceiling: float | None = None
    if spec.startswith("scripted:"):
        try:
            model = service_mod.scripted_model_from_scenario(spec[len("scripted:"):])
        except Exception as exc:
            return {"status": "failed", "stage": "model",
                    "error": f"cannot load scenario: {type(exc).__name__}: {exc}"}
        model_name = f"scripted:{spec[len('scripted:'):]}"
    elif spec in providers_mod.BACKENDS:
        try:
            resolved = providers_mod.resolve_backend(spec)
            model, model_settings = providers_mod.build_model(spec)
        except Exception as exc:
            return {"status": "failed", "stage": "model",
                    "error": f"cannot build backend {spec!r}: "
                             f"{type(exc).__name__}: {exc}"}
        model_name = f"{spec}:{resolved['model']}"
        rate = resolved["rate_usd_per_mtok"]
        rate_status = resolved["rate_status"]
        profile_ceiling = resolved.get("max_usd_per_review")
    else:
        return {"status": "failed", "stage": "model",
                "error": f"unsupported model {spec!r}: use scripted:<scenario.json> "
                         "or luna|haiku|gemma"}
    if args.max_spend_usd is not None:
        ceiling = args.max_spend_usd
    elif profile_ceiling is not None:
        ceiling = profile_ceiling
    else:
        ceiling = None
    kwargs: dict[str, Any] = {"model": model, "model_name": model_name,
                              "runs_root": args.runs_root,
                              "work_root": args.work_root,
                              "max_turns": args.max_turns,
                              "model_settings": model_settings,
                              "rate": rate, "rate_status": rate_status,
                              "max_usd_per_review": ceiling}
    if getattr(args, "expected_base", "") or getattr(args, "expected_head", ""):
        kwargs["expected_base"] = getattr(args, "expected_base", "") or None
        kwargs["expected_head"] = getattr(args, "expected_head", "") or None
    if args.repo_root and args.base and args.head:
        return service_mod.review_local(
            args.repo_root, args.base, args.head, **kwargs)
    if args.repo and args.pr:
        try:
            pr_number = int(args.pr)
        except ValueError:
            return {"status": "failed", "stage": "args",
                    "error": f"invalid --pr {args.pr!r}"}
        return service_mod.review_pr(
            args.repo, pr_number, **kwargs)
    return {"status": "failed", "stage": "args",
            "error": "review needs --repo-root+--base+--head or --repo+--pr"}


def cmd_deliver_shadow(args) -> dict:
    """Deliver a run's shadow digest via smtp2go or a fixture transport."""
    from codatiel_i2 import service as service_mod

    to = [a.strip() for a in (args.to or "").split(",") if a.strip()]
    if not to:
        return {"status": "failed", "stage": "delivery",
                "error": "no recipients: pass --to addr@example.com,..."}
    if not (args.sender or "").strip():
        return {"status": "failed", "stage": "delivery",
                "error": "no sender: pass --sender addr@example.com"}

    sender = args.sender.strip()
    transport = None
    if args.transport == "fixture":
        sent: list[dict] = []

        def transport(to_addrs: list[str], subject: str,
                      body: str, html: str | None = None) -> dict:
            sent.append({"to": to_addrs, "subject": subject,
                         "body": body, "html": html})
            return {"accepted_by_transport": True, "parsed": True,
                    "fixture": True, "succeeded": len(to_addrs),
                    "failed": 0, "email_id": "fixture-no-send"}
        transport.preview = True
    elif args.transport != "smtp2go":
        return {"status": "failed", "stage": "delivery",
                "error": f"unknown transport {args.transport!r}: "
                         "smtp2go|fixture"}
    try:
        if args.transport == "smtp2go":
            import os
            if not scope.configured_state():
                raise ValueError("A managed state directory and email grant are required to send")
            if not os.getenv("GH_TOKEN") and os.getenv("GITHUB_APP_ID"):
                from codatiel_i2.github.app_auth import AppAuth
                os.environ["GH_TOKEN"] = AppAuth.from_env().token()
        return service_mod.deliver_shadow(
            args.run_dir, to=to, sender=sender, transport=transport,
            context=(args.context.strip() or None)
            if hasattr(args, "context") else None,
            force=bool(getattr(args, "force", False)))

    except Exception as exc:
        return {"status": "failed", "stage": "delivery",
                "error": f"{type(exc).__name__}: {exc}"}


    sender = args.sender.strip()
    transport = None
    if args.transport == "fixture":
        sent: list[dict] = []

        def transport(to_addrs: list[str], subject: str,
                      body: str, html: str | None = None) -> dict:
            sent.append({"to": to_addrs, "subject": subject,
                         "body": body, "html": html})
            return {"accepted_by_transport": True, "parsed": True,
                    "fixture": True, "succeeded": len(to_addrs),
                    "failed": 0, "email_id": "fixture-no-send"}
    elif args.transport != "smtp2go":
        return {"status": "failed", "stage": "delivery",
                "error": f"unknown transport {args.transport!r}: "
                         "smtp2go|fixture"}
    try:
        return service_mod.deliver_shadow(
            args.run_dir, to=to, sender=sender, transport=transport)

    except Exception as exc:
        return {"status": "failed", "stage": "delivery",
                "error": f"{type(exc).__name__}: {exc}"}


def cmd_dashboard(args: Any) -> int:
    """Serve the local operator dashboard (loopback-only HTTP).

    Prints a one-line JSON record with the URL, then serves until
    interrupted. Binds 127.0.0.1 by default; non-loopback hosts are
    refused before any socket opens.
    """
    from codatiel_i2 import operator_config as opcfg_mod
    from codatiel_i2 import dashboard_app as dash_mod

    state_dir = opcfg_mod.state_dir_from_env(
        (getattr(args, "state_dir", "") or "").strip() or None)
    if state_dir is None:
        print(json.dumps({"status": "failed", "stage": "config",
                          "error": "no state dir: pass --state-dir or set "
                                   "CODATIEL_DEV_STATE/CODATIEL_TEST_STATE"},
                         ensure_ascii=False, sort_keys=True))
        return 1
    try:
        host = dash_mod.ensure_loopback(
            getattr(args, "host", "127.0.0.1") or "127.0.0.1")
    except opcfg_mod.OperatorConfigError as exc:
        print(json.dumps({"status": "failed", "stage": "config",
                          "error": str(exc)},
                         ensure_ascii=False, sort_keys=True))
        return 1
    port = int(getattr(args, "port", 8487))
    # serve() binds first, then reports the allocated port (so
    # --port 0 prints the real ephemeral port, not 0).
    dash_mod.serve(state_dir, host, port)
    return 0


def cmd_events(args) -> dict:
    """Event-driven incremental review pipeline (TEST/DEV)."""
    import os
    from codatiel_i2 import event_pipeline as pipe_mod
    from codatiel_i2 import event_store as store_mod

    try:
        cfg = pipe_mod.config_from_env()
    except store_mod.StoreError as exc:
        return {"status": "failed", "stage": "config", "error": str(exc)}
    # Apply explicit repository consent and spending controls before work.
    from codatiel_i2 import operator_config as opcfg_mod
    try:
        cfg = opcfg_mod.apply_to_event_config(cfg)
    except opcfg_mod.OperatorConfigError as exc:
        return {"status": "failed", "stage": "operator-config",
                "error": str(exc)}
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    try:
        store = store_mod.Store(cfg.state_dir / "events.sqlite")
    except store_mod.StoreError as exc:
        return {"status": "failed", "stage": "store", "error": str(exc)}
    worker_lock = None
    try:
        op = args.op
        if (scope.managed(cfg.state_dir) and op in ("review", "recover", "ingest", "resume-semdup", "adopt-history")
                and not getattr(args, "scan_grant", None)):
            import fcntl
            worker_lock = (cfg.state_dir / "poll.lock").open("a")
            try:
                fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "failed", "stage": op,
                        "error": "Stop the poll worker before manually running event work."}
        if (op in ("review", "ingest", "github-publish", "resume-semdup")
                and scope.managed(cfg.state_dir) and not os.getenv("GH_TOKEN")
                and os.getenv("GITHUB_APP_ID") and os.getenv("GITHUB_INSTALLATION_ID")):
            from codatiel_i2.github.app_auth import AppAuth
            try:
                os.environ["GH_TOKEN"] = AppAuth.from_env().token()
            except Exception:
                return {"status": "failed", "stage": "config",
                        "error": "Check the GitHub App installation and private key."}
        if op == "enable":
            try:
                return {"status": "ok",
                        **pipe_mod.enable(cfg=cfg, store=store)}
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "enable",
                        "error": str(exc)}
        if op == "status":
            try:
                return {"status": "ok",
                        **pipe_mod.status(cfg=cfg, store=store)}
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "status",
                        "error": str(exc)}
        if op == "dashboard":
            try:
                return {"status": "ok",
                        **pipe_mod.dashboard(cfg=cfg, store=store)}
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "dashboard",
                        "error": str(exc)}
        if op == "reset-spend":
            try:
                return {"status": "ok",
                        **pipe_mod.reset_spend(store=store)}
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "reset-spend",
                        "error": str(exc)}
        if op == "recover":
            if args.stale_after is not None and args.stale_after >= 0:
                cfg.stale_after_s = float(args.stale_after)
            try:
                return {"status": "ok",
                        **pipe_mod.recover(cfg=cfg, store=store)}
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "recover",
                        "error": str(exc)}
        if op == "review":
            # Operator-explicit single re-drive for one PR head.
            if not args.pr or not args.head or not cfg.repos:
                return {"status": "failed", "stage": "review",
                        "error": "review needs --pr, --head and a "
                                 "single configured repository"}
            if not args.repo and len(cfg.repos) != 1:
                return {"status": "failed", "stage": "review",
                        "error": "Choose a monitored repository with --repo"}
            try:
                number = int(args.pr)
            except (TypeError, ValueError):
                return {"status": "failed", "stage": "review",
                        "error": "--pr must be numeric"}
            repo = (args.repo or cfg.repos[0]).strip()
            if repo not in cfg.repos or not scope.permits(cfg.state_dir, repo):
                return {"status": "failed", "stage": "review", "error": "Review permission denied"}
            cp = store.checkpoint_get(repo, number)
            if cp is None and scope.managed(cfg.state_dir):
                # A first-head budget refusal may precede checkpoint creation.
                seen = store.cx.execute(
                    "SELECT 1 FROM deliveries WHERE repo=? AND pr=? AND head_sha=? LIMIT 1",
                    (repo, number, args.head.strip().lower())).fetchone()
                if seen:
                    cp = {"status": "deferred"}
            if cp is None:
                return {"status": "failed", "stage": "review",
                        "error": f"unknown PR {repo}#{number}; ingest an "
                                 "event first"}
            if cp.get("status") not in ("interrupted", "failed",
                                        "reviewed", "grandfathered",
                                        "draft", "deferred", "inconclusive"):
                return {"status": "failed", "stage": "review",
                        "error": f"PR status {cp.get('status')!r} is not "
                                 "explicitly re-drivable"}
            try:
                # Canonical lowercase: an uppercase --head/--base must
                # match, seal, and checkpoint identically (see
                # normalize_event for the webhook path).
                head = args.head.strip().lower()
                base = (args.base or "").strip().lower() or None
                from codatiel_i2 import event_pipeline as _pm
                target_base = None
                expected = scope.grant(cfg.state_dir, repo)
                if scope.managed(cfg.state_dir):
                    live = scope.live_pr(cfg.state_dir, repo, number, head)
                    if not live:
                        return {"status": "failed", "stage": "review",
                                "error": "Cannot confirm an open, ready PR at this commit."}
                    live_head = head
                    target_base = live["base_sha"]
                    pending = store.pending_verification(repo, number, head)
                    if pending:
                        ev = {"delivery_id": pending["delivery_id"], "repo": repo,
                              "event": "pull_request", "pr_number": number, "head_sha": head, "_manual": True,
                              "base_sha": target_base, "draft": False, "closed": False}
                        row = _pm.process_event(cfg=cfg, store=store, ev=ev)
                        return {"status": "completed" if row["decision"] == "completed" else "skipped", **row}
                else:
                    live_head = _pm.get_live_head(repo, number)
                head_norm = head.strip()
                live_norm = (live_head or "").strip()
                if not re.fullmatch(r"[0-9a-fA-F]{40}", head_norm or ""):
                    return {"status": "failed", "stage": "review",
                            "error": "explicit --head needs the full "
                                     "40-char SHA (abbreviations cannot be "
                                     "identity-bound); no spend"}
                if live_norm and not (
                        head_norm.lower() == live_norm.lower()
                        or live_norm.lower().startswith(
                            head_norm.lower())
                        or head_norm.lower().startswith(
                            live_norm.lower())):
                    return {"status": "failed", "stage": "review",
                            "error": f"explicit head {head_norm[:12]} does "
                                     f"not match the live PR head "
                                     f"({live_norm[:12]}); refresh the SHA "
                                     "and re-drive (PROD-02: no backwards "
                                     "seals)"}
                access, err = _pm.resolve_access(cfg, repo)
                if access is None:
                    return {"status": "failed", "stage": "repo_access",
                            "error": err}
                anchor = (cp.get("last_reviewed_head")
                          or cp.get("baseline_head") or "")
                if target_base and (anchor == head or base == target_base
                                    or cp.get("status") != "reviewed"
                                    or cp.get("last_result") == "inconclusive"
                                    or not cp.get("last_reviewed_head")
                                    or cp.get("last_reviewed_base") != target_base
                                    or access.ancestor(anchor, head) is not True):
                    anchor = ""
                use_base = base or anchor or target_base or head
                if target_base and use_base not in (anchor, target_base):
                    return {"status": "failed", "stage": "review",
                            "error": "Base must be the live PR base or previous review anchor."}
                info, cerr = access.compare(use_base, head,
                                            file_limit=cfg.compare_file_limit)
                if info is None:
                    return {"status": "needs_attention",
                            "decision": "needs_attention",
                            "reason": cerr}
                if info["empty"]:
                    return {"status": "skipped", "decision": "skipped",
                            "reason": "empty diff; no inference"}
                totals = store.spend_totals()
                if (totals["settled_usd"] + totals["reserved_usd"] +
                        cfg.reserve_usd > cfg.spend_cap_usd):
                    return {"status": "skipped",
                            "decision": "skipped:ceiling",
                            "reason": "spend cap reached"}
                # PROD-01 Track B: the effective daily budget also gates
                # explicit re-drives (pause_reviews does not: an explicit
                # operator command is not the automatic path).
                daily_cap = getattr(cfg, "daily_cap_usd", None)
                if daily_cap is not None:
                    import datetime as _dt_daily
                    _today = _dt_daily.datetime.now(
                        _dt_daily.timezone.utc).strftime("%Y-%m-%d")
                    try:
                        _spent = opcfg_mod.spend_on_day(store, _today)
                    except opcfg_mod.OperatorConfigError as exc:
                        return {"status": "failed",
                                "stage": "operator-config",
                                "error": str(exc)}
                    if (_spent["codatiel_ledger_usd"] + cfg.reserve_usd
                            > float(daily_cap)):
                        return {
                            "status": "skipped",
                            "decision": "skipped:ceiling",
                            "reason": (
                                "daily Codatiel budget "
                                f"${float(daily_cap):.2f} reached "
                                f"(ledger ${_spent['codatiel_ledger_usd']:.4f} "
                                f"on {_today}); re-drive refused"),
                        }
                if (not scope.permits(cfg.state_dir, repo)
                        or scope.grant(cfg.state_dir, repo) != expected):
                    return {"status": "failed", "stage": "review", "error": "Review permission changed"}
                claim = store.claim_for_review(repo, number, base=use_base,
                                               target_base=target_base, head=head, now=cfg.clock())
                if claim != "claimed":
                    return {"status": "queued", "decision": "queued",
                            "reason": f"claim returned {claim}"}
                _claimed_cp = store.checkpoint_get(repo, number)
                _claimed_run = (_claimed_cp or {}).get("in_progress_run") or ""
                _explicit_did = _pm.explicit_delivery_id(
                    repo, number, head, _claimed_run)
                store.reserve(cfg.reserve_usd, holder=_claimed_run,
                              repo=repo, pr=number, head_sha=head,
                              delivery_id=_explicit_did)
                transport = os.environ.get(
                    "CODATIEL_EVENTS_TRANSPORT", "fixture")
                with scope.inference(cfg.state_dir, repo, expected):
                    result = _pm.run_review_for_range(
                        cfg=cfg, repo=repo, pr=number, base=use_base,
                        head=head,
                        kind=("incremental" if anchor else "full"),
                        repo_path=access.path,
                        runs_root=cfg.state_dir / "runs",
                        work_root=cfg.state_dir / "work",
                        delivery_id=_explicit_did)
                cost = result.get("cost_usd")
                unknown = bool(result.get("cost_unknown")) or cost is None
                store.settle(cfg.reserve_usd,
                             None if unknown else float(cost or 0.0),
                             holder=_claimed_run)
                # Freshness recheck before sealing: the head may have
                # moved (or another run taken the pin) during
                # inference. Spend is real and stays settled; a stale
                # run records evidence but never seals, publishes, or
                # overwrites the checkpoint.
                _live_after = ((scope.live_pr(cfg.state_dir, repo, number, None) or {}).get("head_sha", "")
                               if target_base else (_pm.get_live_head(repo, number) or "").strip())
                _head_norm = (head or "").strip()
                _live_ok = (_live_after.lower() == _head_norm.lower()
                            or (not _live_after and not target_base))
                _cp_now = store.checkpoint_get(repo, number)
                # Ownership means the exact pinned claim: same head and
                # base are not enough — a recovery + reclaim may hold
                # the same range under a new generation, and sealing
                # over it would clear the newer worker's pin. The
                # deployment is single-worker; the run token is a
                # minimal generation discriminator that makes a
                # hypothetical concurrent same-range worker fail closed
                # without a concurrency framework.
                _owned_now = bool(
                    _cp_now and _cp_now.get("status") == "in_progress"
                    and (_cp_now.get("in_progress_head") or "") == head
                    and (_cp_now.get("in_progress_base") or "")
                    == use_base
                    and (_cp_now.get("in_progress_run") or "")
                    == _claimed_run)
                if not _owned_now or not _live_ok:
                    try:
                        if _owned_now:
                            _prior = (cp.get("status")
                                      if isinstance(cp, dict) else None)
                            store.release_claim(
                                repo, number,
                                "explicit review superseded before seal; "
                                "spend kept, checkpoint left",
                                base=use_base, head=head,
                                prior_status=(_prior if isinstance(
                                    _prior, str) else None),
                                claim_run=_claimed_run)
                    except store_mod.StoreError as exc:
                        return {"status": "failed", "stage": "review",
                                "error": str(exc)}
                    if (_owned_now and target_base and not _live_after
                            and result["status"] in ("complete", "inconclusive")):
                        pending = {"paid_at": cfg.clock(), "grant": expected,
                                   "target": target_base, "anchor": cp.get("last_reviewed_head") or "",
                                   "base": use_base, "result": result,
                                   "kind": "incremental" if anchor else "full",
                                   "info": {k: info[k] for k in ("diff_sha", "files")}}
                        row = store.delivery_record(delivery_id=_explicit_did, event_type="explicit_review",
                            action="redrive", repo=repo, pr=number, head_sha=head,
                            decision="skipped:verification_pending", reason="Paid review awaiting verification",
                            cost_usd=None if unknown else cost, detail={"pending": pending}, now=cfg.clock())
                        return {"status": "skipped", **row}
                    try:
                        _record_explicit_superseded(
                            store, cfg, repo, number, head, cost, unknown,
                            "explicit head went stale during inference; spend kept, no seal")
                    except store_mod.StoreError as exc:
                        return {"status": "failed", "stage": "review",
                                "error": str(exc)}
                    extra = _queued_extra_for(store, repo, number)
                    return {"status": "skipped",
                            "decision": "skipped:stale_superseded",
                            "reason": f"head {head[:12]} went stale during "
                                      f"explicit review (live "
                                      f"{(_live_after or '?')[:12]}, "
                                      f"{'claim lost' if not _owned_now else 'released'}); "
                                      f"spend kept, checkpoint unchanged",
                            "cost_usd": cost, **extra}
                if result["status"] not in ("complete", "inconclusive"):
                    store.release_claim(repo, number, "Explicit review failed",
                                        base=use_base, head=head, claim_run=_claimed_run,
                                        prior_status=cp["status"])
                    store.review_record(repo=repo, pr=number, kind="explicit",
                        base_sha=use_base, head_sha=head, diff_sha=info["diff_sha"],
                        files=info["files"], pipeline=cfg.pipeline, status="failed",
                        terra_findings=0, luna_added=0, cost_usd=cost,
                        cost_unknown=unknown, run_dir=result.get("run_dir") or "")
                    return {"status": "failed", "decision": "failed", "stage": "review"}
                _sealed = store.complete_review(
                    repo, number, base=target_base or use_base, head=head,
                    diff_sha=info["diff_sha"], files=info["files"],
                    terra_findings=int(result.get("terra_findings") or 0),
                    luna_added=int(result.get("added") or 0),
                    cost_usd=cost, cost_unknown=unknown,
                    run_dir=result.get("run_dir") or "",
                    result=result["status"],
                    claim_base=use_base, claim_head=head,
                    claim_run=_claimed_run)
                if not _sealed.get("sealed", True):
                    # Atomic seal refused: the generation was replaced
                    # (same range or not) after the freshness recheck.
                    # Spend is already settled — record it so the daily
                    # ledger sees it, just like the staleness branch
                    # above. Unknown status is preserved. A persistence
                    # failure here must NOT return success; the settled
                    # spend remains in the ledger for reconciliation.
                    try:
                        _record_explicit_superseded(
                            store, cfg, repo, number, head, cost, unknown,
                            "claim replaced during explicit review; atomic seal refused, spend kept, checkpoint unchanged")
                    except store_mod.StoreError as exc:
                        return {"status": "failed", "stage": "review",
                                "error": f"delivery record failed after atomic seal refusal: {exc}; settled spend ${cost if not unknown else 'unknown'} retained for reconciliation",
                                "cost_usd": cost, "cost_unknown": bool(unknown)}
                    extra2 = _queued_extra_for(store, repo, number)
                    return {"status": "skipped",
                            "decision": "skipped:stale_superseded",
                            "reason": "claim replaced during explicit "
                                      "review; atomic seal refused, spend "
                                      "kept, checkpoint unchanged",
                            "cost_usd": cost, **extra2}
                store.review_record(
                    repo=repo, pr=number,
                    kind=("incremental" if anchor else "full"),
                    base_sha=use_base, head_sha=head,
                    diff_sha=info["diff_sha"], files=info["files"],
                    pipeline=cfg.pipeline, status=result["status"],
                    terra_findings=int(result.get("terra_findings") or 0),
                    luna_added=int(result.get("added") or 0),
                    cost_usd=cost, cost_unknown=unknown,
                    run_dir=result.get("run_dir") or "")
                _queued3 = _sealed.get("queued")
                extra3: dict = {}
                if _queued3:
                    _qb3, _qh3 = _queued3
                    extra3["queued_remaining"] = {"base": _qb3, "head": _qh3}
                    extra3["note"] = "Queued revision retained for the next worker scan."
                return {"status": (result["status"]
                                   if result["status"] in
                                   ("complete", "incomplete",
                                    "inconclusive") else "failed"),
                        "decision": "completed", "mode": result.get("mode"),
                        "terra_findings": result.get("terra_findings"),
                        "luna_added": result.get("added"),
                        "run_dir": result.get("run_dir"), **extra3}
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "review",
                        "error": str(exc)}
        if op == "resume-semdup":
            if args.repo not in cfg.repos or not scope.permits(cfg.state_dir, args.repo):
                return {"status": "failed", "stage": "resume-semdup", "error": "Review permission denied"}
            # Operator-approved continuation: rerun ONLY the semdup
            # stage for a pinned delta at a higher ceiling. Completed
            # verdicts resume from persisted continuation ($0); no
            # normal-review rerun, no emails, no checkpoint changes.
            if not (args.repo and args.pr and args.head and args.base
                    and args.run_dir and args.ceiling > 0):
                return {"status": "failed", "stage": "resume-semdup",
                        "error": "resume-semdup needs --repo, --pr, --head, "
                                 "--base, --run-dir and a positive --ceiling"}
            try:
                number = int(args.pr)
            except (TypeError, ValueError):
                return {"status": "failed", "stage": "resume-semdup",
                        "error": "--pr must be numeric"}
            try:
                repo, base, head = args.repo.strip(), args.base.strip(), args.head.strip()
                run = args.run_dir.strip()
                managed = scope.managed(cfg.state_dir)
                expected = scope.grant(cfg.state_dir, repo)
                if managed:
                    from codatiel_i2 import review_identity
                    import math
                    run = str(scope.checked_run(cfg.state_dir, run))
                    ident = review_identity.require_bound(Path(run), None)
                    if (not ident or (ident["repo_slug"], ident["pr_number"], ident["base_sha"],
                                      ident["head_sha"]) != (repo, number, base, head)
                            or not scope.live_pr(cfg.state_dir, repo, number, head)):
                        raise ValueError("Cannot verify this run against the selected repository and PR")
                    totals = store.spend_totals()
                    if (not math.isfinite(args.ceiling) or args.ceiling > cfg.whole_pr_ceiling_usd
                            or totals["settled_usd"] + totals["reserved_usd"] + args.ceiling > cfg.spend_cap_usd):
                        raise ValueError("Continuation exceeds the configured budget")
                    if cfg.daily_cap_usd is not None:
                        day = time.strftime("%Y-%m-%d", time.gmtime(cfg.clock()))
                        if opcfg_mod.spend_on_day(store, day)["codatiel_ledger_usd"] + args.ceiling > cfg.daily_cap_usd:
                            raise ValueError("Continuation exceeds the daily budget")
                    access, error = pipe_mod.resolve_access(cfg, repo)
                    if access is None:
                        raise ValueError(error)
                    cfg.repo_paths = {repo: str(access.path)}
                    if not scope.permits(cfg.state_dir, repo) or scope.grant(cfg.state_dir, repo) != expected:
                        raise ValueError("Review permission changed")
                    holder = "resume-" + uuid.uuid4().hex
                    store.reserve(args.ceiling, holder=holder, repo=repo, pr=number,
                                  head_sha=head, delivery_id=holder)
                with scope.inference(cfg.state_dir, repo, expected):
                    outcome = pipe_mod.resume_semdup(cfg=cfg, repo=repo, pr=number,
                                base=base, head=head, run_dir=run, ceiling_usd=args.ceiling)
                if managed:
                    cost = None if outcome.get("spend_unknown") else outcome.get("new_spend_usd")
                    if outcome.get("stage") in ("config", "identity", "repo_access"):
                        cost = 0.0
                    store.settle(args.ceiling, cost, holder=holder)
                    store.delivery_record(delivery_id=holder, event_type="resume-semdup",
                        action="resume", repo=repo, pr=number, head_sha=head,
                        decision="resumed" if outcome.get("status") == "ok" else "failed",
                        reason="Operator continuation", cost_usd=cost, now=cfg.clock())
                return outcome
            except (store_mod.StoreError, ValueError, OSError, opcfg_mod.OperatorConfigError) as exc:
                return {"status": "failed", "stage": "resume-semdup",
                        "error": str(exc)}
        if op == "adopt-history":
            from codatiel_i2.mail_delivery import adopt_history
            try:
                return adopt_history(store, args.repo, args.repo_id)
            except (ValueError, OSError, store_mod.StoreError) as exc:
                return {"status": "failed", "stage": op, "error": str(exc)}
        if op == "bind-identity":
            # Operator attestation for a legacy run dir: binds (repo,
            # PR, SHAs, run) only when the reviews table corroborates
            # the exact row (same repo/PR/base/head/run_dir). Already
            # bound runs are returned unchanged when identical, and
            # refuse any differing rebind. No inference, no spend.
            if not (args.repo and args.pr and args.run_dir):
                return {"status": "failed", "stage": "bind-identity",
                        "error": "bind-identity needs --repo, --pr and "
                                 "--run-dir"}
            try:
                number = int(args.pr)
            except (TypeError, ValueError):
                return {"status": "failed", "stage": "bind-identity",
                        "error": "--pr must be numeric"}
            from codatiel_i2 import review_identity as identity_mod
            run_dir = args.run_dir.strip()
            try:
                rows = store.reviews_list()
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "bind-identity",
                        "error": str(exc)}
            match = None
            for row in rows:
                if (str(row.get("repo") or "") == args.repo.strip()
                        and int(row.get("pr") or 0) == number
                        and str(row.get("run_dir") or "") == run_dir):
                    match = row
                    break
            if match is None:
                return {"status": "failed", "stage": "bind-identity",
                        "error": f"no reviews-table row corroborates "
                                 f"{args.repo.strip()}#{number} at "
                                 f"{run_dir}; refusing unattested binding"}
            ambiguous = {(str(r.get("repo") or ""), int(r.get("pr") or 0),
                            str(r.get("base_sha") or ""),
                            str(r.get("head_sha") or ""))
                         for r in rows
                         if str(r.get("run_dir") or "") == run_dir}
            if len(ambiguous) > 1:
                return {"status": "failed", "stage": "bind-identity",
                        "error": f"run dir {run_dir} is claimed by "
                                 f"{len(ambiguous)} distinct review rows; "
                                 f"refusing ambiguous attestation"}
            try:
                run_rec = json.loads(
                    (Path(run_dir) / "run.json").read_text(
                        encoding="utf-8"))
                artifact_run_id = str(run_rec.get("run_id") or "")
            except Exception as exc:
                return {"status": "failed", "stage": "bind-identity",
                        "error": f"run.json unreadable: {exc}"}
            if not artifact_run_id:
                return {"status": "failed", "stage": "bind-identity",
                        "error": "run.json carries no run_id; refusing"}
            try:
                ident = identity_mod.bind_run(
                    run_dir, repo_slug=args.repo.strip(),
                    pr_number=number,
                    base_sha=str(match.get("base_sha") or ""),
                    head_sha=str(match.get("head_sha") or ""),
                    run_id=artifact_run_id,
                    binder="operator:bind-identity")
            except Exception as exc:
                return {"status": "failed", "stage": "bind-identity",
                        "error": f"{type(exc).__name__}: {exc}"}
            return {"status": "ok", "identity": ident}
        if op == "github-arm":
            from codatiel_i2.github import comments as comments_mod
            try:
                return {"status": "ok",
                        **comments_mod.arm(store)}
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "github-arm",
                        "error": str(exc)}
        if op == "github-publish":
            from codatiel_i2.github import comments as comments_mod
            if not args.run_dir:
                return {"status": "failed", "stage": "github-publish",
                        "error": "github-publish needs --run-dir"}
            try:
                run = args.run_dir.strip()
                if scope.managed(cfg.state_dir):
                    run = str(scope.checked_run(cfg.state_dir, run))
                pub = comments_mod.post_review_comment(
                    run_dir=run, store=store,
                    superseded_by=args.superseded_by)
            except (store_mod.StoreError, ValueError, OSError) as exc:
                return {"status": "failed", "stage": "github-publish",
                        "error": str(exc)}
            ok = pub.get("outcome") == "posted"
            return {"status": ("posted" if ok else "refused"),
                    **pub}
        if op == "ingest":
            if not args.payload:
                return {"status": "failed", "stage": "ingest",
                        "error": "ingest needs --payload file"}
            if not args.delivery_id:
                return {"status": "failed", "stage": "ingest",
                        "error": "ingest needs --delivery-id "
                                 "(X-GitHub-Delivery)"}
            try:
                raw_bytes = Path(args.payload).read_bytes()
                raw = json.loads(raw_bytes.decode("utf-8"))
            except Exception as exc:
                return {"status": "failed", "stage": "ingest",
                        "error": f"cannot read payload: {exc}"}
            ok, why = pipe_mod.verify_signature(raw_bytes, args.signature)
            if not ok:
                return {"status": "failed", "stage": "signature",
                        "error": why}
            ev, err = pipe_mod.normalize_event(raw, args.delivery_id)
            if ev is None:
                return {"status": "failed", "stage": "normalize",
                        "error": err}
            if getattr(args, "scan_grant", None):
                ev["_grant"] = args.scan_grant
            if ev["repo"] not in cfg.repos:
                return {"status": "failed", "stage": "config",
                        "error": f"repo {ev['repo']!r} not in configured "
                                 f"repositories {cfg.repos}"}
            # Recover stale in-flight work before claiming anything.
            try:
                pipe_mod.recover(cfg=cfg, store=store)
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "recover",
                        "error": str(exc)}
            # PROD-01 Track B: operator pre-inference gate (pause,
            # allowlist narrowing, effective daily budget). Records a
            # $0 decision with no inference when closed.
            try:
                gate = opcfg_mod.ingest_gate(cfg, store, ev)
            except opcfg_mod.OperatorConfigError as exc:
                return {"status": "failed", "stage": "operator-config",
                        "error": str(exc)}
            if gate is not None:
                row = store.delivery_record(
                    delivery_id=ev["delivery_id"],
                    event_type=ev["event"],
                    action=ev.get("action") or "",
                    repo=ev.get("repo") or "",
                    pr=int(ev.get("pr_number") or 0),
                    head_sha=ev.get("head_sha") or "",
                    decision=gate["decision"], reason=gate["reason"],
                    cost_usd=0.0, detail={"operator_gate": True},
                    now=cfg.clock())
                # CODATIEL-ACK-01: the synchronous poller acknowledges
                # deferred heads on ticks when the worker is between
                # reviews. Ticks serialize fully under the cron flock
                # (inference holds it), so while a review runs no tick —
                # and no deferred ack — fires; the first tick after the
                # worker frees emits it. Only the in-progress ack is
                # truly pre-inference. A stored terminal outcome for this
                # head always wins over a blind deferred request.
                if ev.get("pr_number") and gate["decision"] in (
                        "skipped:paused", "skipped:ceiling"):
                    pipe_mod.gate_ack(store=store, ev=ev, row=row,
                                      gate=gate)
                return {"status": "skipped", **row}
            transport_kind = os.environ.get("CODATIEL_EVENTS_TRANSPORT",
                                            "fixture")
            transport = None
            if transport_kind == "fixture":
                def transport(to_addrs: list[str], subject: str,
                              body: str, html: str | None = None) -> dict:
                    return {"accepted_by_transport": True, "parsed": True,
                            "fixture": True, "succeeded": len(to_addrs),
                            "failed": 0, "email_id": "fixture-no-send"}
                transport.preview = True
            elif transport_kind == "smtp2go":
                # transport=None selects the service default: real SMTP2GO
                # delivery to the configured TEST/DEV destination only.
                transport = None
            else:
                return {"status": "failed", "stage": "ingest",
                        "error": f"unknown CODATIEL_EVENTS_TRANSPORT "
                                 f"{transport_kind!r}: fixture|smtp2go"}
            # PROD-01 Track B: operator email master toggle. Disabled
            # digests refuse loudly at send time so the delivery row
            # records notified=False with the reason (never silently
            # "sent").
            if not getattr(cfg, "email_enabled", True):
                def transport(to_addrs: list[str], subject: str,
                              body: str, html: str | None = None) -> dict:
                    raise opcfg_mod.OperatorConfigError(
                        "digest emails disabled by operator settings "
                        "(email_enabled=false); refusing send")
            try:
                row = pipe_mod.process_event(
                    cfg=cfg, store=store, ev=ev, transport=transport)
            except store_mod.StoreError as exc:
                return {"status": "failed", "stage": "process",
                        "error": str(exc)}
            decision = str(row.get("decision") or "")
            if decision == "completed":
                return {"status": "completed", **row}
            if decision.startswith("skipped:") or decision in (
                    "skipped", "queued"):
                return {"status": ("queued" if decision == "queued"
                                   else "skipped"), **row}
            if decision.startswith("needs_attention:") or decision == \
                    "failed":
                return {"status": ("needs_attention"
                                   if decision.startswith("needs")
                                   else "failed"), **row}
            return {"status": "ok", **row}
        return {"status": "failed", "stage": "events",
                "error": f"unknown op {op!r}"}
    finally:
        store.close()
        if worker_lock:
            worker_lock.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
