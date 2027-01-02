"""Tests for Phase 3 benchmark tracks, scoring and focused context."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from codatiel_i2.benchmark import BENCHMARK_VERSION
from codatiel_i2.benchmark.context import (
    build_focused_context,
    expected_location_coverage,
)
from codatiel_i2.benchmark.runner import (
    run_focused_case,
    run_verification_case,
)
from codatiel_i2.benchmark.scoring import (
    classify_findings,
    match_expected_issue_level,
    match_expected_strict,
    score_case,
    summarize_scores,
)
from codatiel_i2.benchmark.cli import summarize_results, render_scorecard


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> dict:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "b@t")
    _git(root, "config", "user.name", "b")
    (root / "app.py").write_text("from helper import LIMIT\n\n\ndef handle(x):\n    return min(x, LIMIT)\n")
    (root / "helper.py").write_text("LIMIT = 100\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text("from helper import LIMIT\n\ndef test_handle():\n    assert LIMIT == 100\n")
    (root / "README.md").write_text("# Policy\n\nLIMIT is 100.\n")
    (root / "big.py").write_text("\n".join(f"VALUE_{i} = {i}" for i in range(300)) + "\n")
    (root / "unrelated.py").write_text("\n".join(f"U_{i} = {i}" for i in range(300)) + "\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "helper.py").write_text("LIMIT = 10\n")
    (root / "README.md").write_text("# Policy\n\nLIMIT is 10.\n")
    (root / "big.py").write_text("\n".join(f"VALUE_{i} = {i}" for i in range(150))
                                 + "\nCHANGED = 1\n"
                                 + "\n".join(f"VALUE_{i} = {i}" for i in range(151, 300)) + "\n")
    (root / "unrelated.py").write_text("\n".join(f"U_{i} = {i}" for i in range(300)) + "\nUNRELATED = 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "head")
    head = _git(root, "rev-parse", "HEAD")
    return {"root": root, "base": base, "head": head}


def _case(case_id="case-1", expected=None):
    return {
        "id": case_id, "repo": "o/r", "pr": 1,
        "base_sha": "a" * 40, "head_sha": "b" * 40,
        "expected_findings": expected or [],
        "classification": "INTERNAL",
    }


def _finding(path="helper.py", line=1, title="limit changed", claim="LIMIT dropped 100 to 10"):
    return {"detector": "contracts", "title": title, "path": path,
            "revision": "head", "line_start": line, "line_end": line,
            "claim": claim, "evidence_ids": []}


def test_strict_vs_issue_level_and_classification():
    exp = [{"title": "Unit authentication operations reject valid empty successes",
            "path": "AuthApi.kt", "line_start": 36, "line_end": 45,
            "human_verdict": "empty success ack is rejected"}]
    near = _finding("AuthApi.kt", 55, "Empty ack rejected at runtime", "empty success ack rejected")
    strict = match_expected_strict(exp, [near])
    issue = match_expected_issue_level(exp, [near])
    assert strict[0]["matched"] is False
    assert issue[0]["matched"] is True
    out_of_scope = _finding("AuthApi.kt", 90, "Cosmetic rename", "naming style only")
    assert classify_findings(exp, [near, near, out_of_scope],
                             [{"path": "AuthApi.kt", "line_start": 90,
                               "title_contains": "Cosmetic", "status": "incorrect",
                               "rationale": "style"}])[1]["category"] == "duplicate"
    sc = score_case(_case(expected=exp), [near, near, out_of_scope],
                    [{"path": "AuthApi.kt", "line_start": 90,
                      "title_contains": "Cosmetic", "status": "incorrect",
                      "rationale": "style"}],
                    review_status="finding", complete=True)
    assert sc["counts"]["expected"] == 1
    assert sc["counts"]["duplicate"] == 1
    assert sc["counts"]["incorrect"] == 1
    assert sc["counts"]["unresolved"] == 0
    assert sc["adjudicated_precision"] == 0.5
    assert sc["strict_recall"]["hits"] == 0
    assert sc["issue_recall"]["hits"] == 1



def test_issue_level_rejects_unrelated_same_path_issue():
    exp = [{"title": "Compact receipts can lose their only retained evidence after a crash",
            "path": "summary_cli.py", "line_start": 140, "line_end": 146}]
    unrelated = {"detector": "contracts",
                 "title": "Unvalidated phase argument in retain() permits symlink/permission escape",
                 "path": "summary_cli.py", "revision": "head",
                 "line_start": 112, "line_end": 116,
                 "claim": "retain() uses the phase argument directly in a path without validating it against a known phase set.",
                 "evidence_ids": []}
    assert match_expected_strict(exp, [unrelated])[0]["matched"] is False
    assert match_expected_issue_level(exp, [unrelated])[0]["matched"] is False

def test_unmatched_is_unresolved_not_false_positive():
    sc = score_case(_case(), [_finding("x.py", 10, "new issue", "possible issue")],
                    review_status="finding", complete=True)
    assert sc["counts"]["unresolved"] == 1
    assert sc["counts"]["incorrect"] == 0
    assert sc["adjudicated_precision"] is None


def test_silence_controls_and_summary():
    ctrl = _case("ctrl")
    silent = score_case(ctrl, [], review_status="silence", complete=True)
    noisy = score_case(ctrl, [_finding()], review_status="finding", complete=True)
    assert silent["silence_correct"] is True
    assert noisy["silence_correct"] is False
    s = summarize_scores([silent, noisy])
    assert s["silence_controls_total"] == 2
    assert s["silence_controls_correct"] == 1
    assert s["adjudicated_precision"] is None


def test_focused_context_is_localised_not_full_file_dump(repo):
    bundle = build_focused_context(repo["root"], repo["base"], repo["head"], budget_chars=40000)
    text = bundle["text"]
    assert "changed files: 4" in text.lower()
    assert "diff --git a/helper.py" in text
    assert "LIMIT = 10" in text
    assert "test_handle" in text          # changed/applicable test
    assert "U_100 = 100" not in text      # unrelated file not concatenated wholesale
    assert "VALUE_299 = 299" not in text  # far-from-hunk content not dumped wholesale
    cov = expected_location_coverage(
        bundle, [{"title": "limit changed", "path": "helper.py",
                  "line_start": 1, "line_end": 1}])
    assert cov[0]["covered"] is True
    assert bundle["chars"] <= bundle["budget_chars"]


def test_focused_track_and_score(repo, tmp_path):
    case = _case(expected=[])
    case["_repo_root"] = str(repo["root"])
    case["base_sha"], case["head_sha"] = repo["base"], repo["head"]
    captured = {}

    def call_fn(model_spec, system, user, max_tokens):
        captured["prompt"] = user
        captured["max_tokens"] = max_tokens
        return {"content": json.dumps({"status": "silence", "summary": "checked", "findings": []}),
                "finish_reason": "stop", "wall_seconds": 0.01,
                "prompt_tokens": 100, "completion_tokens": 10,
                "reasoning_tokens": 0}

    model_spec = {"name": "fake", "model": "fake", "call_fn": call_fn,
                  "checkpoint": "ckpt", "quantization": "q4", "engine": "test",
                  "reasoning_effort": "off"}
    rec = run_focused_case(case, model_spec,
                           {"max_tokens": 1024, "context_budget_chars": 20000,
                            "diff_context_lines": 25}, tmp_path / "out")
    assert rec["completed"] is True
    assert rec["review_status"] == "silence"
    assert rec["score"]["silence_correct"] is True
    assert rec["model"]["checkpoint"] == "ckpt"
    assert "FOCUSED REVIEW EVIDENCE PACK" in captured["prompt"]
    assert captured["max_tokens"] == 1024
    assert (Path(rec["artifacts"]) / "focused_prompt.txt").exists()


def test_verification_track_hides_truth_and_scores(repo, tmp_path):
    case = _case(expected=[])
    case["_repo_root"] = str(repo["root"])
    case["base_sha"], case["head_sha"] = repo["base"], repo["head"]
    entry = {
        "version": "v-test",
        "candidates": [
            {"candidate_id": "g1", "truth": "genuine",
             "finding": _finding("helper.py", 1, "limit changed", "LIMIT changed")},
            {"candidate_id": "d1", "truth": "incorrect",
             "finding": _finding("README.md", 1, "wrong", "style only")},
        ],
    }
    captured = {}

    def call_fn(model_spec, system, user, max_tokens):
        captured["prompt"] = user
        return {"content": json.dumps({"decisions": [
            {"candidate_id": "g1", "verdict": "confirm", "rationale": "diff supports"},
            {"candidate_id": "d1", "verdict": "reject", "rationale": "out of scope"}]}),
            "finish_reason": "stop", "wall_seconds": 0.02,
            "prompt_tokens": 100, "completion_tokens": 20,
            "reasoning_tokens": 0}

    model_spec = {"name": "fake", "model": "fake", "call_fn": call_fn}
    rec = run_verification_case(case, model_spec,
                                {"max_tokens": 1024, "context_budget_chars": 20000},
                                entry, tmp_path / "out")
    assert rec["correct_decisions"] == 2
    assert rec["accuracy"] == 1.0
    assert '"truth"' not in captured["prompt"]
    assert '"adjudication"' not in captured["prompt"]


def test_summary_and_scorecard_projection():
    results = [
        {"track": "focused", "case_id": "a", "model": {"name": "m", "model": "x"},
         "config": {"max_tokens": 10}, "prompt_version": "focused-review-v2.0",
         "completed": True, "natural_completion": True, "forced_completion": False,
         "findings": [], "wall_seconds": 1.0, "prompt_tokens": 10, "generated_tokens": 2,
         "reasoning_tokens": 0, "relevant_evidence_coverage": {"rate": 1.0},
         "score": {"expected_total": 0, "strict_recall": {"hits": 0},
                   "issue_recall": {"hits": 0}, "counts": {
                       "expected": 0, "valid_novel": 0, "duplicate": 0,
                       "incorrect": 0, "unresolved": 0},
                   "completed": True, "is_silence_control": True,
                   "silence_correct": True}},
    ]
    summary = summarize_results(results, profile="standardised")
    assert summary["benchmark_version"] == BENCHMARK_VERSION
    assert summary["tracks"]["focused"]["score"]["silence_controls_correct"] == 1
    md = render_scorecard(summary)
    assert "Track focused" in md
    assert "Adjudicated precision" in md
    assert "Run-to-run variability" not in md


def test_scorecard_reliability_reports_parser_repairs():
    results = [
        {"track": "focused", "case_id": "a", "model": {"name": "m", "model": "x"},
         "config": {}, "prompt_version": "focused-review-v2.0",
         "completed": True, "natural_completion": True, "findings": [],
         "parser_repaired": True, "outcome_class": "complete",
         "wall_seconds": 1.0, "prompt_tokens": 10, "generated_tokens": 2,
         "reasoning_tokens": 0,
         "score": {"expected_total": 0, "strict_recall": {"hits": 0},
                   "issue_recall": {"hits": 0}, "counts": {
                       "expected": 0, "valid_novel": 0, "duplicate": 0,
                       "incorrect": 0, "unresolved": 0},
                   "completed": True, "is_silence_control": True,
                   "silence_correct": True}},
    ]
    summary = summarize_results(results)
    rel = summary["tracks"]["focused"]["reliability"]
    assert rel["parser_repaired_count"] == 1
    assert rel["parser_repaired_cases"] == ["a"]
    md = render_scorecard(summary)
    assert "parser-repaired 1" in md


def test_frozen_v21_config_matches_code():
    import json
    from pathlib import Path
    from codatiel_i2.benchmark import BENCHMARK_VERSION, SCORING_VERSION
    from codatiel_i2.benchmark.cli import STANDARDISED_CONFIGS
    from codatiel_i2.benchmark import scoring
    config = json.loads((Path(__file__).resolve().parent.parent / "benchmark" / "v2.1" / "standardised.json").read_text())
    assert config["benchmark_version"] == BENCHMARK_VERSION
    assert config["scoring_version"] == SCORING_VERSION
    assert config["standardised_config"] == STANDARDISED_CONFIGS
    assert config["scoring_policy"]["strict"]["line_tolerance"] == scoring.STRICT_LINE_TOLERANCE
    assert config["scoring_policy"]["issue_level"]["line_tolerance"] == scoring.ISSUE_LINE_TOLERANCE
    assert config["scoring_policy"]["issue_level"]["near_min_token_overlap"] == scoring.ISSUE_NEAR_MIN_OVERLAP
    assert config["scoring_policy"]["issue_level"]["semantic_only_token_overlap"] == scoring.ISSUE_TOKEN_OVERLAP


def test_reusable_entry_point_help():
    import subprocess, sys
    p = subprocess.run([sys.executable, "benchmark/run_model_benchmark.py", "--help"],
                       cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True)
    assert p.returncode == 0
    assert "--model-name" in p.stdout and "--base-url" in p.stdout


def test_strict_location_without_semantic_overlap_is_not_issue_match():
    exp = [{"title": "unrelated wording", "path": "a.py",
            "line_start": 10, "line_end": 12}]
    strict_hit = {"title": "different words", "claim": "nothing shared",
                  "path": "a.py", "line_start": 11, "line_end": 11}
    assert match_expected_strict(exp, [strict_hit])[0]["matched"] is True
    assert match_expected_issue_level(exp, [strict_hit])[0]["matched"] is False


def test_rescore_writes_copy_and_preserves_original(tmp_path):
    import json
    from codatiel_i2.benchmark.cli import main as cli_main
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"cases": [{"id": "c", "repo": "r", "pr": 1,
                                                "base_sha": "a" * 40, "head_sha": "b" * 40,
                                                "expected_findings": []}]}))
    results_dir = tmp_path / "orig"
    results_dir.mkdir()
    original = json.dumps({"track": "focused", "case_id": "c", "completed": True,
                           "review_status": "silence", "findings": [], "score": {}}) + "\n"
    results = results_dir / "results.jsonl"
    results.write_text(original)
    out = tmp_path / "rescored"
    rc = cli_main(["rescore", "--results", str(results), "--manifest", str(manifest),
                   "--out", str(out)])
    assert rc == 0
    assert results.read_text() == original
    assert (out / "results.jsonl").exists()
    assert (out / "summary.json").exists()
    try:
        cli_main(["rescore", "--results", str(results), "--manifest", str(manifest),
                  "--out", str(results_dir)])
    except SystemExit as exc:
        assert "refuses to overwrite" in str(exc)
    else:
        raise AssertionError("in-place rescore was not refused")


def test_standardised_profile_rejects_resource_overrides():
    from codatiel_i2.benchmark.cli import _validate_profile_config, STANDARDISED_CONFIGS
    _validate_profile_config("focused", dict(STANDARDISED_CONFIGS["focused"]), "standardised")
    bad = dict(STANDARDISED_CONFIGS["focused"])
    bad["max_tokens"] = 4096
    try:
        _validate_profile_config("focused", bad, "standardised")
    except SystemExit as exc:
        assert "forbids" in str(exc)
    else:
        raise AssertionError("standardised override accepted")
    _validate_profile_config("focused", bad, "model-optimised")


def test_candidate_map_preserves_version(tmp_path):
    import json
    from codatiel_i2.benchmark.cli import _candidate_map
    p = tmp_path / "cand.json"
    p.write_text(json.dumps({"version": "v-test", "cases": {"c": {"candidates": []}}}))
    m = _candidate_map(p)
    assert m["c"]["version"] == "v-test"


def test_cli_catches_per_case_exception_and_writes_infra_record(tmp_path, monkeypatch):
    import json
    from codatiel_i2.benchmark import cli as cli_mod
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"cases": [
        {"id": "a", "repo": "r", "pr": 1, "base_sha": "a" * 40,
         "head_sha": "b" * 40, "expected_findings": []},
        {"id": "b", "repo": "r", "pr": 2, "base_sha": "a" * 40,
         "head_sha": "c" * 40, "expected_findings": []},
    ]}))
    out = tmp_path / "out"

    def fake_run(prepared, model_spec, cfg, out_root, repeat=0):
        if prepared["id"] == "a":
            raise RuntimeError("simulated transport failure")
        return {"benchmark_version": "codatiel-benchmark-v2.1", "track": "focused",
                "case_id": "b", "repeat": repeat, "completed": True,
                "review_status": "silence", "outcome_class": "complete",
                "error_class": None, "findings": [], "parser_repaired": False,
                "model": {"name": "m", "model": "x"}, "config": cfg,
                "prompt_version": "focused-review-v2.0", "wall_seconds": 0.1,
                "prompt_tokens": 1, "generated_tokens": 1, "reasoning_tokens": 0}

    monkeypatch.setenv("TEST_BENCH_SECRET", "super-secret-api-key")
    monkeypatch.setattr(cli_mod, "run_focused_case", fake_run)
    monkeypatch.setattr(cli_mod, "prepare_case", lambda case, clones: case)
    rc = cli_mod.main([
        "run", "--track", "focused", "--manifest", str(manifest),
        "--clones", str(tmp_path), "--all-cases", "--model-name", "m",
        "--model", "x", "--base-url", "http://127.0.0.1:9/v1",
        "--api-key-env", "TEST_BENCH_SECRET",
        "--profile", "model-optimised", "--out", str(out),
    ])
    assert rc == 0
    rows = [json.loads(l) for l in (out / "results.jsonl").read_text().splitlines() if l.strip()]
    assert len(rows) == 2
    bad = next(r for r in rows if r["case_id"] == "a")
    assert bad["outcome_class"] == "infrastructure_error"
    assert bad["error_class"] == "infrastructure_error"
    assert "simulated transport failure" in bad["error"]
    assert "super-secret-api-key" not in (out / "results.jsonl").read_text()


def test_scoring_ignores_non_object_findings_without_crashing():
    exp = [{"title": "limit changed", "path": "a.py", "line_start": 1, "line_end": 2}]
    sc = score_case({"id": "c", "expected_findings": exp},
                    ["not a dict", _finding("a.py", 1)],  # type: ignore[list-item]
                    review_status="finding", complete=True)
    assert sc["expected_total"] == 1
    assert sc["counts"]["expected"] == 1


def test_pretruncated_diff_is_not_counted_as_evidence_coverage(repo):
    # Add a large changed file so the diff entry hits max_chars pre-truncation.
    root = repo["root"]
    big = root / "huge.py"
    big.write_text("\n".join(f"LINE_{i} = {i}" for i in range(1200)) + "\n")
    _git(root, "add", "huge.py")
    _git(root, "commit", "-qm", "huge")
    base2 = repo["head"]
    big.write_text("\n".join(f"LINE_{i} = {i}" for i in range(1200))
                   + "\nLINE_1300 = 1300\n")
    _git(root, "add", "huge.py")
    _git(root, "commit", "-qm", "huge2")
    head2 = _git(root, "rev-parse", "HEAD")
    bundle = build_focused_context(root, base2, head2, budget_chars=12000)
    truncated = [i for i in bundle["included"] if i["path"] == "huge.py" and i.get("truncated")]
    assert truncated
    cov = expected_location_coverage(bundle, [{"title": "last line", "path": "huge.py",
                                               "line_start": 1300, "line_end": 1300}])
    assert cov[0]["covered"] is False


def test_verification_invalid_or_missing_verdict_is_not_completed(repo, tmp_path):
    case = _case(expected=[])
    case["_repo_root"] = str(repo["root"])
    case["base_sha"], case["head_sha"] = repo["base"], repo["head"]
    entry = {"version": "v-test", "candidates": [
        {"candidate_id": "g1", "truth": "genuine",
         "finding": _finding("helper.py", 1, "limit changed", "LIMIT changed")},
        {"candidate_id": "d1", "truth": "incorrect",
         "finding": _finding("README.md", 1, "wrong", "style only")},
    ]}

    def call_invalid(model_spec, system, user, max_tokens):
        return {"content": json.dumps({"decisions": [
            {"candidate_id": "g1", "verdict": "maybe", "rationale": "?"}]}),
            "finish_reason": "stop", "wall_seconds": 0.1,
            "prompt_tokens": 10, "completion_tokens": 5, "reasoning_tokens": 0}

    model_spec = {"name": "fake", "model": "fake", "call_fn": call_invalid}
    rec = run_verification_case(case, model_spec,
                                {"max_tokens": 1024, "context_budget_chars": 20000},
                                entry, tmp_path / "out")
    assert rec["completed"] is False
    assert rec["outcome_class"] == "invalid_output"
    assert rec["invalid_verdicts"]
    assert rec["missing_decisions"] == ["d1"]
