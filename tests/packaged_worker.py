"""Offline control-plane acceptance checks run against the installed Docker wheel.

Uses real Git, event ingest, SQLite, scope, CLI and SMTP receipt processing.
GitHub and SMTP are simulated. One case exercises the SDK tool loop with
scripted responses. Other cases inject review outcomes to test failure modes.
This is not a qualification of any reviewer or provider.
"""
import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from codatiel_i2 import cli, dashboard_data, event_pipeline as pipeline, event_store, poller, watcher_store
from codatiel_i2 import operator_config as oc, runtime_sdk as sdk, scope, service
from codatiel_i2.github import ack, comments

REPO = "finch/mobile"
INVENTORY = [{"key": "1:10", "name": "finch", "all_access": True,
              "repos": [{"name": REPO, "id": 42, "private": True}]}]


class PackagedDashboard(unittest.TestCase):
    def test_header_and_favicon_render_without_a_source_checkout(self):
        from fastapi.testclient import TestClient

        from codatiel_i2.dashboard_app import create_app

        with tempfile.TemporaryDirectory() as state:
            with TestClient(create_app(state), base_url="http://localhost") as client:
                page = client.get("/repos")
        self.assertEqual(page.status_code, 200)
        for attr, size in (("href", 16), ("src", 72)):
            match = re.search(fr'{attr}="data:image/svg\+xml,([^"]+)"', page.text)
            self.assertIsNotNone(match, attr)
            svg = ET.fromstring(urllib.parse.unquote(match[1]))
            self.assertEqual(svg.get("viewBox"), f"0 0 {size} {size}")


class PackagedWorker(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        root = self.state / "clones" / "finch__mobile"
        root.mkdir(parents=True)

        def git(*args):
            return subprocess.check_output(["git", "-C", root, *args], text=True).strip()
        git("init", "-q")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        commits = []
        for n in range(5):
            (root / "app.py").write_text(f"revision = {n}\n")
            git("add", "app.py")
            git("commit", "-qm", f"Revision {n}")
            commits.append(git("rev-parse", "HEAD"))
        self.a, self.b, self.c, self.d, self.e = commits
        self.pr = {"number": 7, "state": "open", "draft": False,
                   "created_at": "2000-01-01T00:00:00Z", "updated_at": "2099-01-01T00:00:00Z",
                   "head": {"sha": self.b, "ref": "topic"},
                   "base": {"sha": self.a, "repo": {"id": 42}}}
        self.live = self.pr
        self.ranges = []
        self.result = "complete"
        self.after = lambda: None
        self.install(patch.dict(os.environ, CODATIEL_MANAGED="1", CODATIEL_ENV="dev",
            CODATIEL_DEV_STATE=str(self.state), CODATIEL_REPOSITORY_SOURCE="installation",
            CODATIEL_DEV_REPO_PATHS=f"{REPO}={root}", CODATIEL_DEV_SEMDUP="0",
            REVIEW_PIPELINE="terra_only", CODATIEL_EVENTS_TRANSPORT="smtp2go",
            CODATIEL_DEV_TO="one@example.com,two@example.com", CODATIEL_DEV_SENDER="bot@example.com"))
        self.install(patch.object(poller, "inventory", lambda: copy.deepcopy(INVENTORY)))
        self.install(patch.object(poller, "api", lambda path: [self.pr] if "?" in path else self.pr))
        self.install(patch.object(comments, "real_gh", lambda path: self.live))
        self.install(patch.object(pipeline, "get_live_head", lambda *_: self.pr["head"]["sha"]))
        self.install(patch.object(sys, "argv", ["poll", "--once"]))
        self.original = pipeline.run_review_for_range
        self.install(patch.object(pipeline, "run_review_for_range", self.review))
        scope.update_inventory(self.state, INVENTORY)
        self.select()
        self.store = event_store.Store(self.state / "events.sqlite")
        self.addCleanup(self.store.close)

    def install(self, mock):
        mock.start()
        self.addCleanup(mock.stop)

    def select(self, active=True, **channels):
        group = scope.groups(self.state)[0]
        scope.save(self.state, {"org": ["1:10"], "revision": [group["revision"]],
            "mode": ["selected" if active else "none"], "selected": ["42"], **channels})

    def review(self, **kw):
        scope.require_inference()
        self.ranges.append((kw["base"], kw["head"], kw["kind"]))
        self.after()
        return {"status": self.result, "cost_usd": 0.1, "run_dir": ""}

    def tick(self):
        # Close and reopen the worker's database, lock and recovery path each time.
        self.assertEqual(poller.main(), 0)

    def cp(self):
        return self.store.checkpoint_get(REPO, 7)

    def manual(self, head):
        args = cli.build_parser().parse_args(["events", "review", "--repo", REPO,
                                             "--pr", "7", "--head", head])
        return cli.cmd_events(args)

    def test_unreviewed_draft_inconclusive_and_next_push(self):
        self.pr["draft"] = True
        self.tick()
        self.pr["head"]["sha"] = self.c
        self.tick()
        self.assertFalse(self.ranges)
        self.pr["draft"] = False
        self.tick()
        self.result = "inconclusive"
        self.pr["head"]["sha"] = self.d
        self.tick()
        self.tick()
        self.assertEqual(self.cp()["last_reviewed_head"], self.c)
        self.result = "complete"
        self.pr["head"]["sha"] = self.e
        self.tick()
        self.assertEqual(self.ranges, [(self.a, self.c, "full"), (self.c, self.d, "incremental"),
                                       (self.a, self.e, "full")])

    def test_inconclusive_first_review_then_new_draft(self):
        self.result = "inconclusive"
        self.tick()
        self.pr["head"]["sha"] = self.c
        self.pr["draft"] = True
        self.tick()
        self.tick()
        self.pr["draft"] = False
        self.result = "complete"
        self.tick()
        self.assertEqual(self.ranges, [(self.a, self.b, "full"), (self.a, self.c, "full")])

    def test_base_only_change_keeps_paid_range_without_sending(self):
        self.after = lambda: self.pr["base"].update(sha=self.c)
        self.select(email=["42"])
        with patch.object(pipeline, "_notify", side_effect=AssertionError("stale delivery")):
            self.tick()
            self.tick()
        self.assertEqual(self.cp()["last_reviewed_base"], self.a)
        self.assertEqual(self.ranges, [(self.a, self.b, "full")])
        self.assertEqual(dashboard_data.collect_overview(self.state)["current"][0]["status"], "stale")

    def test_pause_allows_started_review_to_finish_but_blocks_next_claim(self):
        def pause():
            oc.save(self.state, {"pause_reviews": True})
            scope.require_inference()
        self.after = pause
        self.tick()
        self.pr["head"]["sha"] = self.c
        self.tick()
        self.assertEqual(self.ranges, [(self.a, self.b, "full")])
        self.assertEqual(self.cp()["last_reviewed_head"], self.b)

    def test_interrupted_range_is_not_an_anchor(self):
        self.store.meta_set("known_repo_ids", json.dumps({REPO: 42}))
        self.store.claim_for_review(REPO, 7, base=self.a, head=self.b)
        self.pr["head"]["sha"] = self.c
        self.pr["draft"] = True
        self.tick()
        self.assertFalse(self.ranges)
        self.pr["draft"] = False
        self.tick()
        self.assertEqual(self.ranges, [(self.a, self.c, "full")])

    def assert_sealed(self, head, count=1):
        self.assertEqual(self.cp()["last_reviewed_head"], head)
        self.assertEqual([r["head_sha"] for r in self.store.reviews_list()], [head] * count)
        self.assertFalse(self.store.pending_verification(REPO, 7, head))

    def test_crash_before_history_write_rolls_back_entire_seal(self):
        with patch.object(event_store.Store, "review_record", side_effect=RuntimeError("power loss")):
            self.assertEqual(poller.main(), 1)
        self.assertFalse(self.cp()["last_reviewed_head"])
        self.assertFalse(self.store.reviews_list())
        self.assertTrue(self.store.pending_verification(REPO, 7, self.b))
        self.tick()
        self.assertEqual(len(self.ranges), 1)
        self.assert_sealed(self.b)

    def interrupt_verification(self):
        self.after = lambda: setattr(self, "live", None)
        self.tick()
        self.assertTrue(self.store.pending_verification(REPO, 7, self.b))
        self.assertFalse(self.cp()["last_reviewed_head"])
        self.after = lambda: None
        self.live = self.pr

    def crash_before_publication(self):
        count = len(self.store.reviews_list())
        with patch.object(pipeline, "_publish_sealed", side_effect=RuntimeError("power loss")):
            self.assertEqual(poller.main(), 1)
        if self.result == "complete":
            self.assert_sealed(self.b, count + 1)
        else:
            self.assertEqual(self.cp()["last_result"], self.result)
        self.assertTrue(self.store.pending_publication(REPO, 7, self.b))

    def test_crash_after_seal_retries_only_delivery(self):
        self.select(email=["42"])
        self.interrupt_verification()
        self.crash_before_publication()
        with patch.object(pipeline, "_notify", return_value=(True, "accepted")) as notify:
            self.tick()
            self.tick()
            notify.assert_called_once()
        self.assertFalse(self.store.pending_publication(REPO, 7, self.b))
        self.assertEqual(len(self.store.reviews_list()), 1)
        self.assertEqual(len(self.ranges), 1)
        self.assertEqual(self.store.spend_totals()["settled_usd"], 0.1)

    def budget_blocked_retarget(self):
        self.select(email=["42"], status=["42"])
        self.pr["base"]["ref"] = "main"
        self.crash_before_publication()
        self.pr["base"].update(sha=self.c, ref="release")
        self.tick()
        self.assertEqual(dashboard_data.collect_overview(self.state)["current"][0]["status"], "queued")
        oc.save(self.state, {"daily_budget_usd": 0.01})
        self.tick()
        overview = dashboard_data.collect_overview(self.state)
        self.assertEqual(overview["current"][0]["status"], "blocked")
        self.assertEqual([r["pr"] for r in overview["budget_blocked"]], [7])

    def test_retarget_back_to_initial_blocked_base_uses_a_new_delivery(self):
        self.budget_blocked_retarget()
        self.pr["base"]["sha"] = self.d
        oc.save(self.state, {"daily_budget_usd": 10})
        self.crash_before_publication()
        self.pr["base"].update(sha=self.c, ref="hotfix")
        with patch.object(pipeline, "_notify", return_value=(True, "accepted")) as notify:
            self.tick()
            notify.assert_not_called()
            self.tick()
            self.tick()
            notify.assert_called_once()
        self.assertEqual(self.ranges, [(self.a, self.b, "full"), (self.d, self.b, "full"),
                                      (self.c, self.b, "full")])
        self.assertEqual(self.cp()["last_reviewed_base"], self.c)
        self.assertAlmostEqual(self.store.spend_totals()["settled_usd"], 0.3)

    def test_inconclusive_old_base_cannot_hide_replacement_queue_or_budget(self):
        self.result = "inconclusive"
        self.budget_blocked_retarget()
        self.assertEqual(len(self.ranges), 1)
        oc.save(self.state, {"daily_budget_usd": 10})
        self.tick()
        self.assertEqual(dashboard_data.collect_overview(self.state)["current"][0]["status"], "inconclusive")

    def test_inconclusive_incremental_uses_target_not_diff_anchor(self):
        self.tick()
        self.pr["head"]["sha"] = self.c
        self.result = "inconclusive"
        self.tick()
        self.tick()
        self.assertEqual(self.ranges[-1], (self.b, self.c, "incremental"))
        self.assertEqual(dashboard_data.collect_overview(self.state)["current"][0]["status"], "inconclusive")

    def test_retarget_after_seal_rechecks_budget_and_reviews_new_range_once(self):
        self.select(email=["42"], status=["42"])
        self.pr["base"]["ref"] = "main"
        self.crash_before_publication()
        self.pr["base"].update(sha=self.c, ref="release")
        os.environ[comments.SWITCH_ENV] = "on"
        oc.save(self.state, {"daily_budget_usd": 0.01, "pause_github_comments": False})
        comment = {"id": 1, "body": ack.render_ack(repo=REPO, pr=7, head=self.b, state="in_progress")}
        states = []
        def update(repo, cid, body, runner):
            comment["body"] = body
            states.append(ack.parse_ack_body(body)["state"])
            return comment
        self.install(patch.object(comments, "list_issue_comments", return_value=[comment]))
        self.install(patch.object(ack, "gh_patch_comment", update))
        with patch.object(pipeline, "_notify", return_value=(True, "accepted")) as notify:
            self.tick()
            self.assertFalse(self.store.pending_publication(REPO, 7, self.b))
            self.assertEqual(dashboard_data.collect_overview(self.state)["current"][0]["status"], "queued")
            self.tick()
            self.pr["base"]["sha"] = self.d
            self.tick()
            self.assertEqual(states, ["deferred"])
            notify.assert_not_called()
            self.assertEqual(len(self.ranges), 1)
            current = dashboard_data.collect_overview(self.state)["current"][0]
            self.assertEqual(current["status"], "blocked")
            self.assertTrue(current["stale"])
            oc.save(self.state, {"daily_budget_usd": 10, "pause_github_comments": False})
            self.tick()
            self.tick()
            notify.assert_called_once()
        self.assertEqual(states, ["deferred", "in_progress", "completed"])
        self.assertEqual(self.ranges, [(self.a, self.b, "full"), (self.d, self.b, "full")])
        self.assertEqual(self.cp()["last_reviewed_base"], self.d)
        retries = self.store.cx.execute(
            "SELECT json_extract(detail,'$.budget_retry_attempts') FROM deliveries WHERE delivery_id LIKE 'retarget-%'"
        ).fetchall()
        self.assertEqual(retries, [(1,)])
        self.assertEqual(self.store.spend_totals()["settled_usd"], 0.2)
        self.assertEqual(dashboard_data.collect_overview(self.state)["current"][0]["status"], "reviewed")

    def test_replacement_ack_rechecks_base_on_delivery_recovery_and_replay(self):
        self.select(email=["42"], status=["42"])
        self.crash_before_publication()
        self.pr["base"]["sha"] = self.c
        self.tick()
        self.crash_before_publication()
        os.environ[comments.SWITCH_ENV] = "on"
        comment = {"id": 1, "body": ack.render_ack(repo=REPO, pr=7, head=self.b, state="in_progress")}
        def advance_after_verification(*args, **kwargs):
            self.live = copy.deepcopy(self.pr)
            self.live["base"]["sha"] = self.d
            return False, "target changed"
        with patch.object(comments, "list_issue_comments", return_value=[comment]), \
                patch.object(ack, "gh_patch_comment", return_value=comment) as update, \
                patch.object(pipeline, "_notify", advance_after_verification):
            self.tick()
            self.tick()
            update.assert_not_called()
            self.live = self.pr
            self.tick()
            update.assert_called_once()
            self.assertEqual(ack.parse_ack_body(update.call_args.args[2])["state"], "completed")
        self.assertEqual(self.ranges, [(self.a, self.b, "full"), (self.c, self.b, "full")])

    def test_retarget_without_branch_metadata_survives_second_crash(self):
        self.select(email=["42"], status=["42"])
        self.crash_before_publication()
        self.pr["base"]["sha"] = self.c
        self.tick()
        with patch.object(event_store.Store, "review_record", side_effect=RuntimeError("power loss")):
            self.assertEqual(poller.main(), 1)
        self.assertTrue(self.store.pending_verification(REPO, 7, self.b))
        oc.save(self.state, {"daily_budget_usd": 0.01})
        with patch.object(pipeline, "_notify", return_value=(True, "accepted")) as notify:
            self.tick()
            self.tick()
            notify.assert_called_once()
        self.assertEqual(self.ranges, [(self.a, self.b, "full"), (self.c, self.b, "full")])
        self.assertEqual(self.cp()["last_reviewed_base"], self.c)
        self.assertEqual(len(self.store.reviews_list()), 2)
        self.assertFalse(self.store.pending_work(REPO, 7, self.b))

    def test_retarget_during_verification_preserves_paid_range_and_replaces_it(self):
        self.interrupt_verification()
        self.pr["base"]["sha"] = self.c
        with patch.object(pipeline, "_notify", return_value=(True, "accepted")) as notify:
            self.tick()
            notify.assert_not_called()
            self.assertEqual(self.cp()["last_reviewed_base"], self.a)
            self.tick()
            self.tick()
        self.assertEqual(self.ranges, [(self.a, self.b, "full"), (self.c, self.b, "full")])
        self.assertEqual(self.cp()["last_reviewed_base"], self.c)

    def test_same_target_branch_advance_during_recovery_stays_stale(self):
        self.assert_target_advance_stale()

    def test_inconclusive_on_old_target_is_stale_without_a_replacement(self):
        self.result = "inconclusive"
        self.assert_target_advance_stale()
        self.assertIsNone(dashboard_data.collect_overview(self.state)["current"][0]["last_reviewed_head"])

    def assert_target_advance_stale(self):
        self.select(email=["42"], status=["42"])
        self.pr["base"]["ref"] = "main"
        self.crash_before_publication()
        self.pr["base"]["sha"] = self.c
        with patch.object(pipeline, "_notify") as notify:
            self.tick()
            self.tick()
            notify.assert_not_called()
        self.assertEqual(self.ranges, [(self.a, self.b, "full")])
        self.assertEqual(dashboard_data.collect_overview(self.state)["current"][0]["status"], "stale")

    def test_retarget_cannot_carry_consent_across_revocation(self):
        with patch.object(pipeline, "_notify") as notify:
            self.budget_blocked_retarget()
            self.select(False)
            self.tick()
            oc.save(self.state, {"daily_budget_usd": 10})
            self.select(email=["42"])
            self.tick()
            self.tick()
            notify.assert_not_called()
        self.assertEqual(self.ranges, [(self.a, self.b, "full")])
        self.assertEqual(dashboard_data.collect_overview(self.state)["current"][0]["status"], "stale")

    def test_advancing_retarget_does_not_reset_exhausted_budget_retries(self):
        self.budget_blocked_retarget()
        refused, = self.store.cx.execute("SELECT delivery_id FROM deliveries WHERE decision='skipped:ceiling'")
        self.store.delivery_update_detail(refused[0], {"budget_retry_attempts": pipeline.BUDGET_RETRY_MAX_ATTEMPTS})
        self.pr["base"]["sha"] = self.d
        oc.save(self.state, {"daily_budget_usd": 10})
        self.tick()
        self.tick()
        self.assertEqual(self.ranges, [(self.a, self.b, "full")])
        current = dashboard_data.collect_overview(self.state)["current"][0]
        self.assertEqual(current["status"], "blocked")
        self.assertIn("exhausted", current["reason"])

    def test_verify_after_restart_without_rebilling(self):
        self.interrupt_verification()
        oc.save(self.state, {"daily_budget_usd": 0.01})
        self.tick()
        self.tick()
        self.assertEqual(len(self.ranges), 1)
        self.assert_sealed(self.b)
        self.assertEqual(self.store.spend_totals()["settled_usd"], 0.1)

    def test_manual_verification_recovery_never_publishes(self):
        self.select(email=["42"])
        self.pr["draft"] = True
        self.tick()
        self.pr["draft"] = False
        self.after = lambda: setattr(self, "live", None)
        self.assertEqual(self.manual(self.b)["decision"], "skipped:verification_pending")
        self.live = self.pr
        with patch.object(pipeline, "_notify", side_effect=AssertionError("manual delivery")):
            self.tick()
        self.assertEqual(len(self.ranges), 1)
        self.assertEqual(self.cp()["last_reviewed_head"], self.b)

    def test_queued_target_survives_supersession_pause_and_restart(self):
        def next_head():
            self.pr["base"]["sha"], self.pr["head"]["sha"] = self.c, self.d
            self.assertEqual(poller.ingest(self.state, {
                "repo": REPO, "pr": 7, "base": self.c, "head": self.d, "id": 42,
                "draft": False, "delivery_id": "poll-42-7-" + self.d,
                "grant": scope.grant(self.state, REPO)})["decision"], "queued")
            oc.save(self.state, {"pause_reviews": True})
        self.after = next_head
        self.tick()
        self.tick()
        self.assertEqual((self.cp()["queued_base"], self.cp()["queued_head"]), (self.c, self.d))
        self.after = lambda: None
        oc.save(self.state, {"pause_reviews": False})
        self.tick()
        self.tick()
        self.assertEqual(self.ranges, [(self.a, self.b, "full"), (self.c, self.d, "full")])
        self.assertEqual(self.cp()["last_reviewed_base"], self.c)
        self.assertFalse(self.cp()["queued_head"])

    def test_revocation_and_repository_replacement_in_file_managed_cli(self):
        self.pr["draft"] = True
        self.tick()
        self.pr["draft"] = False
        os.environ.pop("CODATIEL_MANAGED")
        self.live = copy.deepcopy(self.pr)
        self.live["base"]["repo"]["id"] = 999
        self.assertEqual(self.manual(self.b)["status"], "failed")
        self.assertFalse(self.ranges)
        self.live = self.pr

        def revoke():
            self.select(False)
            with self.assertRaises(PermissionError):
                scope.require_inference()
            self.select()
            with self.assertRaises(PermissionError):
                scope.require_inference()
        self.after = revoke
        self.manual(self.b)
        self.assertEqual(len(self.ranges), 1)

    def test_disabled_backlog_cannot_starve_selected_queue(self):
        store = watcher_store.Store(self.state / "watch.sqlite")
        self.addCleanup(store.close)
        for repo in ("finch/disabled", REPO):
            store.upsert_pair(repo, 7, self.a, self.b)
        store.cx.execute("UPDATE pairs SET status='queued'")
        self.assertEqual(store.queued_pairs(1, allowed_repos=set()), [])
        self.assertEqual(store.queued_pairs(1, allowed_repos={REPO})[0]["repo"], REPO)

    def test_scan_epoch_and_live_revision_change(self):
        def toggle(path):
            self.select(False)
            self.select()
            return [self.pr]
        with patch.object(poller, "api", toggle):
            self.assertEqual(poller.tick(self.state), 0)
        self.assertFalse(self.cp())
        changed = copy.deepcopy(self.pr)
        changed["head"]["sha"] = self.c
        with patch.object(poller, "api", lambda path: [self.pr] if "?" in path else changed):
            self.tick()
        self.assertFalse(self.ranges)

    def test_verified_beta_history_import_is_separate_from_consent(self):
        from codatiel_i2 import review_identity
        self.select(False)
        run = self.state / "runs" / "legacy"
        run.mkdir(parents=True)
        (run / "run.json").write_text(json.dumps({"run_id": "legacy", "repo": "/clones/finch__mobile",
                                                   "base_sha": self.a, "head_sha": self.b}))
        (run / "shadow_result.json").write_text(json.dumps({"status": "complete", "advisory": []}))
        ident = review_identity.bind_run(run, repo_slug=REPO, pr_number=7, base_sha=self.a,
                                         head_sha=self.b, run_id="legacy", binder="fixture")
        record = {"identity": ident, "to": ["one@example.com"], "sender": "bot@example.com",
                  "transport_receipt": {"parsed": True, "succeeded": 1, "failed": 0}}
        (run / "delivery.json").write_text(json.dumps(record))
        self.store.review_record(repo=REPO, pr=7, kind="full", base_sha=self.a, head_sha=self.b,
                diff_sha="f"*40, files=1, pipeline="terra_only", status="complete", terra_findings=0,
                luna_added=0, cost_usd=0.1, cost_unknown=False, run_dir=str(run))
        self.tick()
        self.assertTrue(scope.groups(self.state)[0]["repos"][0]["hold"])
        def adopt(repo_id):
            return cli.cmd_events(cli.build_parser().parse_args(
                ["events", "adopt-history", "--repo", REPO, "--repo-id", str(repo_id)]))
        self.assertEqual(adopt(43)["status"], "failed")
        self.assertEqual(adopt(42)["receipts_imported"], 1)
        self.tick()
        self.assertFalse(scope.permits(self.state, REPO))
        self.assertFalse(scope.permits(self.state, REPO, "findings"))
        self.assertEqual(len(self.store.reviews_list()), 1)
        self.assertFalse(self.ranges)
        # A separate run must honour just the adopted recipient's proof.
        _, args = self.digest()
        with patch.object(service, "_smtp2go_send", return_value={"parsed": True, "failed": 0, "succeeded": 1}) as smtp:
            self.assertEqual(cli.cmd_deliver_shadow(args)["transport_receipt"]["succeeded"], 2)
            self.assertEqual([c.args[0] for c in smtp.call_args_list], [["two@example.com"]])

    def digest(self):
        from codatiel_i2 import review_identity
        self.select(email=["42"])
        run = self.state / "example"
        run.mkdir()
        (run / "run.json").write_text(json.dumps({"run_id": "fixture", "repo": "/clones/finch__mobile",
                                                   "base_sha": self.a, "head_sha": self.b}))
        (run / "shadow_result.json").write_text(json.dumps({"status": "complete", "advisory": []}))
        review_identity.bind_run(run, repo_slug=REPO, pr_number=7, base_sha=self.a,
                                 head_sha=self.b, run_id="fixture", binder="fixture")
        args = cli.build_parser().parse_args(["deliver-shadow", "--run-dir", str(run),
            "--to", os.environ["CODATIEL_DEV_TO"], "--sender", os.environ["CODATIEL_DEV_SENDER"],
            "--transport", "smtp2go"])
        return run, args

    def assert_partial_delivery(self, revoke_on_check):
        run, args = self.digest()
        sent = []
        checks = 0
        permits = scope.permits
        proof = {"succeeded": 1, "failed": 0, "parsed": True, "email_id": "first"}

        def submit(to, *args):
            sent.extend(to)
            return proof

        def revoke(state, repo, channel="review", **kwargs):
            nonlocal checks
            if sent and channel == "email":
                checks += 1
                if checks == revoke_on_check:
                    self.select(False)
            return permits(state, repo, channel, **kwargs)

        with patch.object(service, "_smtp2go_send", submit):
            with patch.object(scope, "permits", revoke):
                self.assertEqual(cli.cmd_deliver_shadow(args)["status"], "failed")
            self.assertEqual(sent, ["one@example.com"])
            receipt = json.loads((run / "delivery.json").read_text())["transport_receipt"]
            self.assertIsNotNone(receipt)
            from codatiel_i2 import watcher
            self.assertEqual(watcher.classify_receipt(receipt), "partial")
            self.assertEqual(receipt["succeeded"], 1)
            self.assertEqual(receipt["pending"], 1)
            self.assertEqual(receipt["per_recipient"], [proof])
            self.assertFalse(service._receipt_delivered(receipt, 2))
            history = [json.loads(line) for line in (run / "delivery-history.jsonl").read_text().splitlines()]
            self.assertEqual([h.get("recipient") for h in history if h.get("receipt") == proof], sent)
            self.select(email=["42"])
            self.assertEqual(cli.cmd_deliver_shadow(args)["transport_receipt"]["succeeded"], 2)
            self.assertEqual(sent, ["one@example.com", "two@example.com"])

    def test_acceptance_survives_revocation_before_next_recipient(self):
        self.assert_partial_delivery(1)

    def test_acceptance_survives_revocation_during_next_claim(self):
        self.assert_partial_delivery(2)

    def test_missing_key_retries_but_ambiguous_recipient_is_held(self):
        _, args = self.digest()
        os.environ.pop("SMTP2GO_API_KEY", None)
        self.assertEqual(cli.cmd_deliver_shadow(args)["transport_receipt"]["failed"], 2)
        self.assertEqual(self.store.cx.execute("SELECT COUNT(*) FROM email_acceptances").fetchone()[0], 0)
        outcomes = [TimeoutError(), {"parsed": True, "failed": 0, "succeeded": 1}]
        with patch.object(service, "_smtp2go_send", side_effect=outcomes) as smtp:
            for _ in range(2):
                self.assertEqual(cli.cmd_deliver_shadow(args)["transport_receipt"]["succeeded"], 1)
            self.assertEqual(smtp.call_count, 2)

    def test_revocation_blocks_second_sdk_request_and_publication(self):
        self.select(email=["42"], findings=["42"], status=["42"])
        revoke = lambda: self.select(False)

        class RevokingModel(sdk.ScriptedModel):
            async def get_response(self, *args, **kwargs):
                response = await super().get_response(*args, **kwargs)
                revoke()
                return response

        model = RevokingModel([
            sdk.scripted_tool_call(call_id="t", name="read_file",
                arguments={"path": "app.py", "revision": "head", "start_line": 1, "end_line": 0},
                response_id="r1"),
            sdk.scripted_final(json.dumps({"status": "silence", "summary": "test", "findings": []}),
                               response_id="r2")])

        def run(**kw):
            kw["model_factory"] = lambda role: (model, "scripted:revoke")
            return self.original(**kw)

        with patch.object(pipeline, "run_review_for_range", run), patch.object(
                service, "_smtp2go_send") as smtp, patch.object(comments, "gh_post_comment") as post:
            poller.main()
            self.assertEqual(model.calls, 1)
            self.assertFalse(self.cp()["last_reviewed_head"])
            smtp.assert_not_called()
            post.assert_not_called()

    def test_file_managed_publication_and_paths_fail_closed(self):
        self.select(status=["42"], findings=["42"])
        os.environ.pop("CODATIEL_MANAGED")
        for channel in ("status", "findings"):
            self.assertTrue(scope.publication_allowed(self.store, REPO, channel, live={"repo_id": 42}))
            for wrong in (None, 0, 43, "42"):
                self.assertFalse(scope.publication_allowed(self.store, REPO, channel, live={"repo_id": wrong}))
        with self.assertRaises(oc.OperatorConfigError):
            oc._atomic_write(self.state / "unrelated", b"x")
        with self.assertRaises(oc.OperatorConfigError):
            oc._atomic_write(self.state / ".." / "scope.json", b"x")
        with self.assertRaises(ValueError):
            scope.checked_run(self.state, self.state.parent)

    def test_unsent_variant_write_failure_releases_only_the_unsent_recipient(self):
        import hashlib
        run, args = self.digest()
        def items(count):
            rows = [{"revised_comment": f"Finding {i}", "target": {"symbol": str(i)}} for i in range(count)]
            (run / "semdup.json").write_text(json.dumps({"status": "ok", "published": rows}))

        write = service.write_json
        def fail_second_variant(path, doc):
            if "two@example.com" in doc.get("recipient_bodies", {}):
                raise OSError("disk full")
            write(path, doc)

        with patch.object(service, "_smtp2go_send", return_value={"succeeded": 1, "failed": 0, "parsed": True}) as smtp:
            items(1)
            self.assertEqual(cli.cmd_deliver_shadow(args)["transport_receipt"]["succeeded"], 2)
            smtp.reset_mock()
            items(2)
            with patch.object(service, "write_json", fail_second_variant):
                self.assertEqual(cli.cmd_deliver_shadow(args)["status"], "failed")
            self.assertEqual([c.args[0] for c in smtp.call_args_list], [["one@example.com"]])
            self.assertEqual(self.store.cx.execute(
                "SELECT COUNT(*) FROM email_acceptances WHERE receipt IS NULL").fetchone()[0], 0)
            for _ in range(2):
                self.assertEqual(cli.cmd_deliver_shadow(args)["transport_receipt"]["succeeded"], 2)
            self.assertEqual([c.args[0] for c in smtp.call_args_list], [["one@example.com"], ["two@example.com"]])
            for call in smtp.call_args_list:
                self.assertNotIn("Finding 0", call.args[3])
                self.assertIn("Finding 1", call.args[3])
            history = [json.loads(line) for line in (run / "delivery-history.jsonl").read_text().splitlines()]
            replay, = [h for h in history if h["outcome"] == "previously-accepted"]
            self.assertEqual(replay["recipient"], "one@example.com")
            self.assertNotIn("body_sha256", replay)
            self.assertNotIn("html_sha256", replay)
            accepted = [h for h in history if h["outcome"] == "accepted"]
            for entry, call in zip(accepted[-2:], smtp.call_args_list, strict=True):
                self.assertEqual(entry["recipient"], call.args[0][0])
                self.assertEqual(entry["body_sha256"], hashlib.sha256(call.args[3].encode()).hexdigest())
                self.assertEqual(entry["html_sha256"], hashlib.sha256(call.args[4].encode()).hexdigest())
            for summary in history[-2:]:
                self.assertNotIn("body_sha256", summary)

    def test_unmanaged_retry_keeps_fresh_recipient_hashes(self):
        import hashlib
        run, _ = self.digest()
        addresses = ["one@example.com", "two@example.com"]
        accepted = {"parsed": True, "succeeded": 1, "failed": 0}
        rejected = {"parsed": True, "succeeded": 0, "failed": 1}
        with patch.dict(os.environ, CODATIEL_MANAGED="0", CODATIEL_DEV_STATE=str(self.state / "legacy")), \
                patch.object(service, "_smtp2go_send", side_effect=[accepted, rejected, rejected, accepted]) as smtp:
            self.assertIsNone(scope.configured_state())
            for expected in (1, 1, 2):
                record = service.deliver_shadow(run, to=addresses, sender="bot@example.com")
                self.assertEqual(record["transport_receipt"]["succeeded"], expected)
        self.assertEqual([call.args[0] for call in smtp.call_args_list], [[addresses[0]]] + [[addresses[1]]] * 3)
        history = [json.loads(line) for line in (run / "delivery-history.jsonl").read_text().splitlines()]
        replay = [h for h in history if h["outcome"] == "previously-accepted"]
        self.assertEqual(len(replay), 2)
        self.assertTrue(all("body_sha256" not in h for h in replay))
        attempts = [h for h in history if h.get("recipient") == addresses[1]]
        self.assertEqual([h["outcome"] for h in attempts], ["unconfirmed", "unconfirmed", "accepted"])
        for attempt, call in zip(attempts, smtp.call_args_list[1:], strict=True):
            self.assertEqual(attempt["body_sha256"], hashlib.sha256(call.args[3].encode()).hexdigest())
            self.assertEqual(attempt["html_sha256"], hashlib.sha256(call.args[4].encode()).hexdigest())

    def test_custom_transport_metadata_cannot_break_history_or_retry(self):
        from unittest.mock import Mock
        run, _ = self.digest()
        send = Mock(return_value={"ok": True, "per_recipient": 1})
        send.preview = False
        def deliver():
            return service.deliver_shadow(run, to=["one@example.com", "two@example.com"],
                                          sender="bot@example.com", transport=send)
        self.assertTrue(deliver()["transport_receipt"]["ok"])
        self.assertEqual(deliver()["delivery"], "already-delivered")
        send.assert_called_once()
        self.assertEqual([json.loads(line)["outcome"] for line in
                          (run / "delivery-history.jsonl").read_text().splitlines()], ["sent", "already-delivered"])

    def test_custom_tuple_with_reused_acceptance_never_claims_current_hashes(self):
        run, _ = self.digest()
        def send(*args):
            return {"ok": True, "per_recipient": ({"previously_accepted": True}, {"ok": True})}

        for _ in range(2):
            service.deliver_shadow(run, to=["one@example.com", "two@example.com"],
                                   sender="bot@example.com", transport=send)
        history = [json.loads(line) for line in (run / "delivery-history.jsonl").read_text().splitlines()]
        self.assertEqual([h["outcome"] for h in history], ["sent", "already-delivered"])
        for entry in history:
            self.assertTrue(entry["receipt"]["per_recipient"][0]["previously_accepted"])
            self.assertNotIn("body_sha256", entry)
            self.assertNotIn("html_sha256", entry)

    def test_recipient_specific_bytes_are_recorded_before_send(self):
        import hashlib
        run, args = self.digest()
        first = {"revised_comment": "First finding", "target": {"symbol": "first"}}
        second = {"revised_comment": "Second finding", "target": {"symbol": "second"}}
        sent = []
        def submit(to, sender, subject, body, html):
            sent.append(to[0])
            if len(sent) == 3:
                saved = json.loads((run / "delivery.json").read_text())["recipient_bodies"][to[0]]
                self.assertEqual(saved["body"], body)
                self.assertEqual(saved["html_sha256"], hashlib.sha256(html.encode()).hexdigest())
                self.assertNotIn("First finding", body)
                self.assertIn("Second finding", body)
            if len(sent) == 4:
                self.assertIn("First finding", body)
                self.assertIn("Second finding", body)
            return {"parsed": True, "succeeded": int(len(sent) != 2), "failed": int(len(sent) == 2)}
        with patch.object(service, "_smtp2go_send", submit):
            for rows in ([first], [first, second]):
                (run / "semdup.json").write_text(json.dumps({"status": "ok", "published": rows}))
                self.assertIn("transport_receipt", cli.cmd_deliver_shadow(args))
        self.assertEqual(len(sent), 4)
        before = (run / "semdup.json").read_bytes()
        model, *_ = comments._load_model(run, exclude_reuse={pipeline._finding_hash_from_row(first)})
        self.assertEqual(model["n_reuse"], 1)
        self.assertEqual(model["semdup"]["published"][0]["comment"], "Second finding")
        self.assertEqual((run / "semdup.json").read_bytes(), before)

    def test_scripted_sdk_tool_loop_and_partial_mail_across_runs(self):
        self.select(email=["42"])
        sent, runs = [], []

        def factory(role):
            return sdk.ScriptedModel([
                sdk.scripted_tool_call(call_id="tool1", name="read_file",
                    arguments={"path": "app.py", "revision": "head", "start_line": 1, "end_line": 0},
                    response_id="r1"),
                sdk.scripted_final(json.dumps({"status": "silence", "summary": "test", "findings": []}),
                                   response_id="r2")]), "scripted:worker"

        def run(**kw):
            kw["model_factory"] = factory
            result = self.original(**kw)
            self.assertEqual(result["status"], "complete", result)
            runs.append(Path(result["run_dir"]))
            return result

        def send(to, *_):
            sent.extend(to)
            return {"parsed": True, "succeeded": int(len(sent) != 2), "failed": int(len(sent) == 2)}
        with patch.object(service, "_smtp2go_send", send), patch.object(
                pipeline, "run_review_for_range", run):
            self.tick()
            self.assertEqual(sent, ["one@example.com", "two@example.com"])
            self.assertEqual(self.manual(self.b)["status"], "complete")
            self.assertNotEqual(runs[0], runs[1])
            delivery = cli.build_parser().parse_args(["deliver-shadow", "--run-dir", str(runs[1]),
                "--to", os.environ["CODATIEL_DEV_TO"], "--sender", os.environ["CODATIEL_DEV_SENDER"],
                "--transport", "smtp2go"])
            self.assertEqual(cli.cmd_deliver_shadow(delivery)["transport_receipt"]["succeeded"], 2)
            self.assertEqual(sent, ["one@example.com", "two@example.com", "two@example.com"])
            delivery.run_dir = str(runs[0])
            replay = cli.cmd_deliver_shadow(delivery)
            self.assertEqual(replay["delivery"], "already-delivered")
            last = json.loads((runs[0] / "delivery-history.jsonl").read_text().splitlines()[-1])
            self.assertEqual(last["outcome"], replay["delivery"])
            self.assertNotIn("body_sha256", last)
            self.assertEqual(len(sent), 3)
            oc.save(self.state, {"notify_to": ["new@example.com"]})
            oc.save(self.state, {"notify_to": ["one@example.com", "two@example.com"]})
            self.assertEqual(cli.cmd_deliver_shadow(delivery)["status"], "failed")
            self.assertEqual(len(sent), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
