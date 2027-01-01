"""Control-plane regressions using disposable state. No external services."""
import json
import os
import time

import pytest

from codatiel_i2 import dashboard_data as data, event_store, event_pipeline, operator_config as oc
from codatiel_i2 import poller, scope, service
from tests.scope_helpers import grant


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODATIEL_ENV", "dev")
    monkeypatch.setenv("CODATIEL_DEV_STATE", str(tmp_path))
    monkeypatch.setenv("CODATIEL_REPOSITORY_SOURCE", "installation")
    monkeypatch.setenv("CODATIEL_MANAGED", "1")
    monkeypatch.setenv("CODATIEL_EVENTS_TRANSPORT", "smtp2go")
    monkeypatch.setenv("CODATIEL_DEV_TO", "owner@example.com")
    monkeypatch.setenv("CODATIEL_DEV_SENDER", "sender@example.com")
    monkeypatch.delenv("CODATIEL_DEV_REPOS", raising=False)
    monkeypatch.delenv("CODATIEL_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("CODATIEL_GITHUB_COMMENTS", "on")
    scope.update_inventory(tmp_path, inventory())
    return tmp_path


def inventory(n=3):
    return [{"key": "7:11", "name": "finch", "all_access": True,
             "repos": [{"name": "finch/" + name, "id": i + 1, "private": i != 1}
                       for i, name in enumerate(["mobile", "docs", "api", "payments"][:n])]}]


def change(state, mode, **fields):
    scope.save(state, {"mode": [mode], "org": ["7:11"],
                       "revision": [scope.groups(state)[0]["revision"]], **fields})


def effective(state):
    return oc.apply_to_event_config(event_pipeline.config_from_env()).repos


def test_modes_access_revocation_and_replays(state):
    assert effective(state) == []
    change(state, "selected", selected=["1", "2", "3"], findings=["1"])
    stale = scope.groups(state)[0]["revision"]
    scope.update_inventory(state, inventory(4))
    assert effective(state) == ["finch/mobile", "finch/docs", "finch/api"]
    with pytest.raises(ValueError):
        change(state, "selected", revision=[stale])
    with pytest.raises(ValueError):
        change(state, "all")
    with pytest.raises(ValueError):
        change(state, "selected", selected=["87"])
    change(state, "all", confirm=["yes"], findings=["1"])
    assert len(effective(state)) == 4
    assert scope.permits(state, "finch/mobile", "findings")
    assert not scope.permits(state, "finch/mobile", "status")
    assert not scope.permits(state, "finch/payments", "findings")
    scope.update_inventory(state, inventory(0))
    assert not scope.permits(state, "finch/mobile", "findings")
    scope.update_inventory(state, inventory(3))
    assert len(effective(state)) == 3
    assert not scope.permits(state, "finch/mobile", "findings")
    change(state, "selected", selected=[], findings=["1"])
    assert effective(state) == []
    change(state, "none", selected=["1"], status=["1"])
    assert effective(state) == []
    assert not scope.permits(state, "finch/mobile", "status")


def test_no_grants_follow_a_transfer_or_reinstall(state):
    change(state, "all", confirm=["yes"], findings=["1"])
    new = inventory()
    new[0]["key"] = "7:12"
    scope.update_inventory(state, new)
    assert not effective(state)
    new[0]["key"] = "8:11"
    scope.update_inventory(state, new)
    assert not effective(state)


def test_mail_consent_bound_to_destination(state, monkeypatch):
    change(state, "selected", selected=["1"], email=["1"])
    def allowed(addr):
        return scope.permits(state, "finch/mobile", "email", recipients=[addr], sender="sender@example.com")
    assert allowed("owner@example.com")
    monkeypatch.setenv("CODATIEL_DEV_TO", "other@example.com")
    assert not allowed("other@example.com") and not allowed("owner@example.com")
    assert not scope.groups(state)[0]["repos"][0]["email"]


def test_blank_legacy_map_never_enables_anything(tmp_path):
    limits = ["a/b", "a/c"]
    oc.save(tmp_path, {"repos": dict.fromkeys(limits, True)})
    oc.save(tmp_path, {"repos": {"a/c": True}})
    assert oc.effective_repos(oc.load(tmp_path)[0], limits) == ["a/c"]
    oc.save(tmp_path, {"repos": {}})
    assert not oc.effective_repos(oc.load(tmp_path)[0], limits)


def test_current_blocks_ignore_ten_more_recent_obsolete_heads(state):
    change(state, "selected", selected=["1"])
    store = event_store.Store(state / "events.sqlite")
    repo = "finch/mobile"
    try:
        for i in range(1, 13):
            number = i if i <= 2 else 3 + (i - 3) % 5
            store.delivery_record(delivery_id=str(i), event_type="pull_request", action="synchronize",
                                  repo=repo, pr=number, head_sha=f"{i:040x}", decision="skipped:ceiling",
                                  cost_usd=0, reason="budget", now=i)
        store.review_record(repo=repo, pr=1, kind="full", base_sha="b"*40, head_sha="a"*40,
                            diff_sha="", files=1, pipeline="terra_only", status="complete",
                            terra_findings=0, luna_added=0, cost_usd=0.1, cost_unknown=False, run_dir="")
        store.checkpoint_upsert({"repo": repo, "pr": 1, "status": "reviewed", "last_reviewed_head": "a"*40})
        rows = [{"repo": repo, "pr": i, "head": f"{i if i <= 2 else i+10:040x}",
                 "base": "b"*40, "draft": False, "id": 1} for i in range(1, 8)]
        scope.write(state / "scan.json", {"at": "2026-12-30T10:00:00Z", "rows": rows,
                    "revisions": {"7:11": scope.groups(state)[0]["revision"]}})
        view = data.collect_overview(state)
        assert [r["pr"] for r in view["budget_blocked"]] == [1, 2]
        assert view["current"][0]["status"] == "blocked"
        assert view["current"][0]["last_reviewed_head"] == "a"*40
        assert view["current"][0]["stale"]
        assert data.collect_pr(state, repo, 1)["current"] == view["current"][:1]
        assert data.collect_repos(state)["repos"][0]["queue_by_state"]["blocked"] == 2
    finally:
        store.close()


def pr(number, created="2000-01-01T00:00:00Z"):
    return dict(number=number, state="open", draft=False, created_at=created,
                base={"sha": "a"*40, "repo": {"id": 1}},
                head={"sha": f"{number:040x}", "ref": "topic"})


def test_poll_admission_and_pagination(state, monkeypatch):
    monkeypatch.setattr(poller, "inventory", inventory)
    calls, eligible = [], []
    def api(path):
        calls.append(path)
        if "page=1" in path.split("&")[-1]:
            return [pr(i) for i in range(1, 101)]
        return [pr(101, "2099-01-01T00:00:00Z")]
    def ingest(state, row):
        st = event_store.Store(state / "events.sqlite")
        if not st.checkpoint_get(row["repo"], row["pr"]):
            eligible.append(row["pr"])
        st.close()
        return {"status": "skipped"}
    monkeypatch.setattr(poller, "api", api)
    monkeypatch.setattr(poller, "ingest", ingest)
    assert poller.tick(state) == 0 and not calls
    change(state, "selected", selected=["1"])
    assert poller.tick(state) == 101
    assert eligible == [101] and len(calls) == 2
    assert all("/finch/mobile/" in call for call in calls)
    change(state, "none")
    assert poller.tick(state) == 0 and len(calls) == 2


def test_real_ingest_baselines_without_model_or_mail(state, monkeypatch):
    monkeypatch.setattr(poller, "inventory", inventory)
    monkeypatch.setattr(poller, "api", lambda url: [pr(1)] if "?" in url else pr(1))
    monkeypatch.setattr(event_pipeline, "run_review_for_range", lambda **kw: pytest.fail("review"))
    monkeypatch.setattr(service, "_smtp2go_send", lambda *a: pytest.fail("mail"))
    change(state, "selected", selected=["1"])
    assert poller.tick(state) == 1
    assert data.collect_overview(state)["current"][0]["status"] == "excluded"
    assert poller.tick(state) == 1
    assert data.collect_overview(state)["current"][0]["status"] == "excluded"


def test_dashboard_keyboard_and_reflow(state, monkeypatch, tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    if not os.getenv("CT_TEST_CHROMIUM") and not os.getenv("AXE_CORE"):
        with pw.sync_playwright() as probe:
            if not os.path.exists(probe.chromium.executable_path):
                pytest.skip("Chromium is not installed")
    from tests.test_dash01 import _serve
    monkeypatch.setattr(poller, "inventory", inventory)
    poller.tick(state)
    (state / "poll.last").write_text(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    server, thread, port = _serve(state)
    try:
        with pw.sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.getenv("CT_TEST_CHROMIUM"))
            page = browser.new_page(viewport={"width": 1100, "height": 940})
            failures = []
            page.on("pageerror", lambda err: failures.append(str(err)))
            page.goto(f"http://127.0.0.1:{port}/")
            wordmark = page.locator("header .wordmark")
            assert wordmark.inner_text() == "Codatiel"
            bird = wordmark.locator('[aria-hidden="true"] svg')
            assert bird.is_visible()
            none = page.get_by_role("radio", name="None", exact=False)
            assert none.is_checked()
            none.focus()
            page.keyboard.press("ArrowDown")
            page.keyboard.press("Tab")
            assert page.locator(':focus').inner_text() == "Select all current (3)"
            page.keyboard.press("Space")
            assert "3 of 3" in page.locator("output").inner_text()
            page.keyboard.press("Tab")
            page.keyboard.press("Tab")
            page.keyboard.press("Space")
            assert page.get_by_label("GitHub findings for finch/mobile").is_checked()
            page.get_by_role("button", name="Save permissions").press("Enter")
            page.wait_for_url("**/repos?saved=1")
            assert scope.permits(state, "finch/mobile", "findings")
            assert not scope.permits(state, "finch/mobile", "status")
            for scheme in ("light", "dark"):
                page.emulate_media(color_scheme=scheme)
                # External SVG images can stay dark when WebKit changes the page theme.
                ink = bird.locator("path").first.evaluate("el => getComputedStyle(el).fill")
                assert ink == wordmark.evaluate("el => getComputedStyle(el).color")
                assert ink == {"light": "rgb(16, 55, 58)", "dark": "rgb(232, 245, 241)"}[scheme]
                for width in (1100, 320):
                    page.set_viewport_size({"width": width, "height": 940})
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    if os.getenv("CT_SCREEN"):
                        page.screenshot(path=f"{os.getenv('CT_SCREEN')}-{scheme}-{width}.png", full_page=True)
                    if os.getenv("AXE_CORE"):
                        page.add_script_tag(path=os.environ["AXE_CORE"])
                        issues = page.evaluate("""async () => (await axe.run(document, {
                          runOnly:{type:'tag',values:['wcag2a','wcag2aa','wcag21a','wcag21aa']}
                        })).violations.map(x=>[x.id, x.nodes.map(n=>n.target)])""")
                        assert not issues, issues
            page.emulate_media(forced_colors="active")
            page.get_by_role("radio", name="All in this organisation", exact=False).check()
            assert page.get_by_label("I agree").is_visible()
            page.get_by_text("Preview a new private repository").press("Enter")
            assert "Reviews on · Publishing off" in page.locator(".projection").inner_text()
            page.get_by_label("I agree").check()
            page.get_by_role("button", name="Save permissions").click()
            page.get_by_role("radio", name="None", exact=False).check()
            with page.expect_navigation():
                page.get_by_role("button", name="Save permissions").click()
            assert effective(state) == []
            monkeypatch.setenv("CODATIEL_DEV_TO", "new@example.com")
            page.reload()
            assert "new@example.com" in page.locator(".picker").inner_text()
            assert "owner@example.com" not in page.locator(".picker").inner_text()
            (state / "operator.json").write_text("[")
            assert page.reload().status == 200
            assert not page.locator(".picker").count()
            assert not failures
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_mail_preview_and_partial_retry(state, monkeypatch):
    from tests.test_identity_01 import _mk_run
    from codatiel_i2 import cli
    run = _mk_run(state, "r", "finch/mobile", 1)
    monkeypatch.setenv("CODATIEL_DEV_TO", "a@example.com,b@example.com")
    change(state, "selected", selected=["1"], email=["1"])
    sent = []

    def send(to, *args):
        sent.extend(to)
        ok = len(sent) != 2
        return {"parsed": True, "succeeded": int(ok), "failed": int(not ok)}

    def attempt(transport):
        args = cli.build_parser().parse_args([
            "deliver-shadow", "--transport", transport, "--run-dir", str(run),
            "--to", "a@example.com,b@example.com", "--sender", "sender@example.com"])
        return cli.cmd_deliver_shadow(args)

    def counts():
        return data._email_outcomes(state, [{"run_dir": str(run)}])["by_outcome"]

    monkeypatch.setattr(poller.comments, "real_gh", lambda path: {
        "base": {"repo": {"id": 1}, "sha": "a"*40}, "head": {"sha": "b"*40},
        "state": "open", "draft": False})
    monkeypatch.setattr(service, "_smtp2go_send", send)
    assert attempt("fixture")["preview"] and not sent
    assert counts()["preview"] == 1 and not (run / "delivery.json").exists()
    assert attempt("smtp2go")["transport_receipt"]["failed"] == 1
    assert counts()["failed"] == 1
    assert attempt("smtp2go")["transport_receipt"]["succeeded"] == 2
    assert counts()["delivered"] == 1
    assert attempt("fixture")["preview"] and counts()["delivered"] == 1
    assert attempt("smtp2go")["delivery"] == "already-delivered"
    assert sent == ["a@example.com", "b@example.com", "b@example.com"]
    assert data._classify_receipt({"ok": True, "succeeded": 1}, 2) == "failed"
    change(state, "none")
    assert attempt("smtp2go")["status"] == "failed" and len(sent) == 3


def test_narrower_env_stops_outbound_without_waiting_for_scan(state, monkeypatch):
    change(state, "selected", selected=["1"], findings=["1"])
    monkeypatch.setenv("CODATIEL_DEV_REPOS", "finch/docs")
    assert not scope.permits(state, "finch/mobile", "findings")
    assert not effective(state)
    assert not scope.groups(state)[0]["all_access"]


def test_unselected_pending_jobs_stay_held(tmp_path):
    from tests.test_settle_01 import make_settle_mgr, activate, Harness, heads, wire
    cfg, store, mgr, now = make_settle_mgr(tmp_path)
    activate(store)
    h = Harness(tmp_path)
    heads(h, "bb" * 20)
    wire(mgr, h)
    assert mgr.cycle()["admitted"] == 1
    mgr.list_repos = lambda: (["o/r", "o/other"], "")
    assert mgr.repo_list() == ["o/r"]
    cfg.repos = None
    now[0] += 1000
    assert mgr.repo_list() == [] and not mgr.cycle()["dispatched"]
    assert not h.reviews


def test_reuse_beta_decision_only_for_the_same_full_head(state, monkeypatch):
    change(state, "selected", selected=["1"])
    monkeypatch.setattr(poller, "inventory", inventory)
    monkeypatch.setattr(poller, "api", lambda path: [pr(1), pr(2)])
    ids = []
    def record(state, row):
        ids.append(row["delivery_id"])
        return {"status": "skipped"}
    monkeypatch.setattr(poller, "ingest", record)
    store = event_store.Store(state / "events.sqlite")
    for number in (1, 2):
        store.delivery_record(delivery_id=f"poll-finch-mobile-{number}-000000000000",
                              event_type="pull_request", action="synchronize",
                              repo="finch/mobile", pr=number, head_sha=f"{1:040x}",
                              decision="skipped:ceiling", reason="limit", cost_usd=0.0)
    store.close()
    poller.tick(state)
    assert ids == ["poll-finch-mobile-1-000000000000"]
    assert scope.read(state / "scan.json")["rows"][1]["delivery_id"] == f"poll-1-2-{2:040x}"


def test_rename_holds_only_affected_repo(state, monkeypatch):
    monkeypatch.setattr(poller, "inventory", inventory)
    monkeypatch.setattr(poller, "api", lambda path: [])
    change(state, "all", confirm=["yes"], findings=["1"])
    poller.tick(state)
    new = inventory()
    new[0]["repos"][0]["name"] = "finch/desktop"
    monkeypatch.setattr(poller, "inventory", lambda: new)
    poller.tick(state)
    assert effective(state) == ["finch/docs", "finch/api"]
    assert "Renamed" in scope.groups(state)[0]["repos"][0]["hold"]
    assert not scope.permits(state, "finch/desktop", "findings")


def test_budget_applies_to_work_only_and_reserves_review_ceiling(state, monkeypatch):
    from codatiel_i2 import cli
    change(state, "selected", selected=["1"])
    assert data._effective_limits(state)["reserve_usd"] == 2.0
    oc.save(state, {"per_pr_breaker_usd": 0.5, "daily_budget_usd": 0.25})
    assert data._effective_limits(state)["reserve_usd"] == 0.5
    monkeypatch.setattr(poller, "inventory", inventory)
    new = pr(2, "2099-01-01T00:00:00Z")
    monkeypatch.setattr(poller, "api", lambda url: [pr(1), new] if "?" in url else new)
    assert poller.tick(state) == 2
    view = data.collect_overview(state)
    assert {r["pr"]: r["status"] for r in view["current"]} == {1: "excluded", 2: "blocked"}
    assert not view["current"][1]["decision"]
    assert cli.cmd_review(None)["status"] == "failed"


def test_inconclusive_status_survives_replay(state, monkeypatch):
    from codatiel_i2.github import ack
    calls = []
    monkeypatch.setattr(event_pipeline, "request_ack", lambda **kw: calls.append(kw))
    detail = event_pipeline._provenance_detail(
        repo="finch/mobile", pr=1, base="a"*40, head="b"*40, result={"status": "inconclusive"},
        kind="full", info=None, superseded=False)
    ev = {"pr_number": 1, "repo": "finch/mobile", "head_sha": "b"*40}
    event_pipeline._ack_for_terminal(None, ev, "completed", "", detail)
    event_pipeline._reconcile_ack_on_replay(None, ev, {
        "decision": "skipped:replay", "detail": json.dumps({**detail, "original_decision": "completed"})})
    assert [c["state"] for c in calls] == ["inconclusive", "inconclusive"]
    body = ack.render_ack(repo=ev["repo"], pr=1, head=ev["head_sha"], state="inconclusive")
    assert ack.parse_ack_body(body)["state"] == "inconclusive"


def test_github_installation_inventory_rejects_partial_pages(monkeypatch):
    from codatiel_i2.github import app_auth
    for reply in ({}, {"total_count": 2, "repositories": [{}]}):
        monkeypatch.setattr(app_auth, "_api", lambda *a, **kw: reply)
        with pytest.raises(ValueError):
            app_auth.list_installation_repos("unused")


@pytest.mark.parametrize("selection,limit,allowed", [
    ("all", "", True), ("selected", "", False), ("all", "finch/mobile", False)])
def test_app_access_is_a_ceiling_not_consent(state, monkeypatch, selection, limit, allowed):
    from codatiel_i2.github import app_auth
    monkeypatch.setenv("GITHUB_APP_ID", "9")
    monkeypatch.setenv("GITHUB_INSTALLATION_ID", "7")
    monkeypatch.setenv("CODATIEL_DEV_REPOS", limit)
    monkeypatch.setenv("GH_TOKEN", "unused")
    monkeypatch.setattr(app_auth.AppAuth, "token", lambda self: "unused")
    monkeypatch.setattr(app_auth, "build_jwt", lambda *a: "unused")
    monkeypatch.setattr(app_auth, "load_private_key", lambda: "unused")
    owner = {"login": "finch", "type": "Organization", "id": 11}
    def github(method, path, **kw):
        assert method == "GET"
        if path == "/app/installations/7":
            return dict(account=owner, repository_selection=selection, id=7)
        assert path.startswith("/installation/repositories?")
        return {"total_count": 1, "repositories": [
            dict(id=1, full_name="finch/mobile", private=True, owner=owner)]}
    monkeypatch.setattr(app_auth, "_api", github)
    assert poller.tick(state) == 0
    assert not effective(state)
    assert scope.groups(state)[0]["all_access"] is allowed
    if not allowed:
        with pytest.raises(ValueError):
            change(state, "all", confirm=["yes"])


def test_pause_resume_retry_and_revocation_during_review(state, monkeypatch):
    from types import SimpleNamespace
    change(state, "selected", selected=["1"], email=["1"])
    oc.save(state, {"pause_reviews": True})
    monkeypatch.setattr(poller, "inventory", inventory)
    new = pr(7, "2099-01-01T00:00:00Z")
    monkeypatch.setattr(poller, "api", lambda path: [new] if "?" in path else new)
    monkeypatch.setattr(poller.comments, "real_gh", lambda path: new)
    monkeypatch.setattr(event_pipeline, "get_live_head", lambda *args: new["head"]["sha"])
    monkeypatch.setattr(event_pipeline, "resolve_access", lambda cfg, repo: (
        SimpleNamespace(path=state, compare=lambda *a, **kw: (
            {"empty": False, "diff_sha": "b"*40, "files": 2}, "")), ""))
    monkeypatch.setattr(event_pipeline, "_notify", lambda *a, **kw: pytest.fail("revoked delivery"))
    calls = []
    def run(**kw):
        calls.append(kw["head"])
        change(state, "none")
        return {"status": "complete", "cost_usd": 0.1, "run_dir": ""}
    monkeypatch.setattr(event_pipeline, "run_review_for_range", run)
    assert poller.tick(state) == 1
    assert not calls and data.collect_overview(state)["current"][0]["status"] == "deferred"
    oc.save(state, {"pause_reviews": False})
    assert poller.tick(state) == 1
    assert calls == [new["head"]["sha"]]
    assert not data.collect_overview(state)["current"]
    assert poller.tick(state) == 0
