"""Executable entry point for the versioned benchmark tracks.

Examples (see benchmark/README-v2.md for full runbook):
  python -m codatiel_i2.benchmark.cli run --track autonomous --all-cases ...
  python -m codatiel_i2.benchmark.cli run --track focused --all-cases ...
  python -m codatiel_i2.benchmark.cli run --track verification --all-cases ...
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
from pathlib import Path
from typing import Any

from codatiel_i2.benchmark import BENCHMARK_VERSION, TRACKS
from codatiel_i2.benchmark.runner import (
    FOCUSED_PROMPT_VERSION, VERIFICATION_PROMPT_VERSION,
    load_manifest, model_metadata, prepare_case, run_autonomous_case,
    run_focused_case, run_verification_case,
)
from codatiel_i2.benchmark.scoring import score_case, summarize_scores

STANDARDISED_CONFIGS = {
    "autonomous": {
        "max_turns": 11, "enable_final": True, "tool_budget": 40,
        "max_tokens": 8192, "finalization_context_chars": 160000,
        "inventory_strategy": "bundle-0.1",
    },
    "focused": {
        "max_tokens": 8192, "context_budget_chars": 120000,
        "diff_context_lines": 25,
    },
    "verification": {
        "max_tokens": 8192, "context_budget_chars": 120000,
        "diff_context_lines": 25,
    },
}


def _load_json_arg(raw: str | None) -> dict:
    if not raw:
        return {}
    if raw.startswith("@"):
        raw = Path(raw[1:]).read_text()  # NOSONAR - operator-supplied local benchmark arg
    return json.loads(raw)


def _candidate_map(path: Path | str | None) -> dict[str, Any]:
    if not path:
        return {}
    data = json.loads(Path(path).read_text())  # NOSONAR - operator-supplied local benchmark path
    cases = data.get("cases", data) if isinstance(data, dict) else data
    if isinstance(cases, dict):
        version = data.get("version") if isinstance(data, dict) else None
        schema = data.get("schema") if isinstance(data, dict) else None
        for entry in cases.values():
            if isinstance(entry, dict):
                if version:
                    entry.setdefault("version", version)
                if schema:
                    entry.setdefault("schema", schema)
    return cases


def _adjudications(path: Path | str | None) -> list[dict]:
    if not path:
        return []
    data = json.loads(Path(path).read_text())  # NOSONAR - operator-supplied local benchmark path
    return data.get("entries", data) if isinstance(data, dict) else data


def _run_variability(results: list[dict]) -> dict[str, Any]:
    by_case: dict[str, list[dict]] = {}
    for r in results:
        by_case.setdefault(str(r.get("case_id")), []).append(r)
    variability: dict[str, Any] = {}
    for cid, rows in by_case.items():
        if len(rows) < 2:
            continue
        def vals(getter):
            out = []
            for r in rows:
                v = getter(r)
                if isinstance(v, (int, float)):
                    out.append(float(v))
            return out
        ent = {"repeats": len(rows)}
        for name, getter in (
            ("completed", lambda r: 1 if r.get("completed") else 0),
            ("finding_count", lambda r: len(r.get("findings") or [])),
            ("strict_recall", lambda r: (r.get("score") or {}).get("strict_recall", {}).get("hits")),
            ("issue_recall", lambda r: (r.get("score") or {}).get("issue_recall", {}).get("hits")),
            ("wall_seconds", lambda r: r.get("wall_seconds")),
            ("generated_tokens", lambda r: r.get("generated_tokens")),
            ("accuracy", lambda r: r.get("accuracy")),
        ):
            vs = vals(getter)
            if vs:
                ent[name] = {
                    "min": min(vs), "max": max(vs),
                    "mean": round(statistics.mean(vs), 4),
                    "stdev": round(statistics.pstdev(vs), 4) if len(vs) > 1 else 0.0,
                    "values": vs,
                }
        variability[cid] = ent
    return variability


def summarize_results(results: list[dict], *, profile: str = "standardised") -> dict[str, Any]:
    tracks: dict[str, Any] = {}
    for track in TRACKS:
        rows = [r for r in results if r.get("track") == track]
        if not rows:
            continue
        ent: dict[str, Any] = {
            "track": track,
            "runs": len(rows),
            "cases": sorted({str(r.get("case_id")) for r in rows}),
            "model": rows[0].get("model"),
            "config": rows[0].get("config"),
            "prompt_versions": sorted({str(r.get("prompt_version")) for r in rows if r.get("prompt_version")}),
        }
        if track in ("autonomous", "focused"):
            scores = [r["score"] for r in rows if r.get("score")]
            ent["score"] = summarize_scores(scores)
            ent["natural_completion_rate"] = round(
                sum(1 for r in rows if r.get("natural_completion")) / len(rows), 4)
            if track == "autonomous":
                ent["forced_completion_rate"] = round(
                    sum(1 for r in rows if r.get("forced_completion")) / len(rows), 4)
            for metric in ("prompt_tokens", "generated_tokens", "reasoning_tokens",
                           "wall_seconds", "tool_calls"):
                vs = [r.get(metric) for r in rows if isinstance(r.get(metric), (int, float))]
                if vs:
                    ent[metric] = {"min": min(vs), "max": max(vs),
                                   "sum": sum(vs),
                                   "mean": round(statistics.mean(vs), 2)}
            covs = [((r.get("relevant_evidence_coverage") or {}).get("rate"))
                    for r in rows if (r.get("relevant_evidence_coverage") or {}).get("rate") is not None]
            if covs:
                ent["relevant_evidence_coverage_rate"] = round(statistics.mean(covs), 4)
            infra = sum(1 for r in rows if r.get("outcome_class") == "infrastructure_error"
                        or r.get("error_class") == "infrastructure_error")
            ent["infrastructure_failures"] = infra
            ent["invalid_output_count"] = sum(
                1 for r in rows if r.get("outcome_class") in ("invalid_output", "output_length_exhausted"))
            perf_rows = [r.get("provider_performance") for r in rows
                         if isinstance(r.get("provider_performance"), dict)
                         and r["provider_performance"].get("requests_with_performance")]
            if perf_rows:
                def wavg(tokens_key, tps_key):
                    pairs = [(p.get(tokens_key), p.get(tps_key)) for p in perf_rows]
                    pairs = [(float(a), float(b)) for a, b in pairs if isinstance(a, (int, float)) and isinstance(b, (int, float)) and a > 0 and b > 0]
                    tot = sum(a for a, _ in pairs)
                    return round(sum(a * b for a, b in pairs) / tot, 2) if tot else None
                # per-request max tokens are the right weight approximation available in summary
                ent["provider_performance"] = {
                    "prefill_tps_weighted": wavg("max_prompt_tokens", "prefill_tps_weighted"),
                    "decode_tps_weighted": wavg("max_completion_tokens", "decode_tps_weighted"),
                    "draft_tokens": sum(int(p.get("draft_tokens") or 0) for p in perf_rows),
                    "draft_tokens_accepted": sum(int(p.get("draft_tokens_accepted") or 0) for p in perf_rows),
                }
                dt = ent["provider_performance"]["draft_tokens"]; da = ent["provider_performance"]["draft_tokens_accepted"]
                ent["provider_performance"]["draft_acceptance_pct"] = round(100.0 * da / dt, 2) if dt else None
        else:
            per_case = {}
            for cid in ent["cases"]:
                crows = [r for r in rows if str(r.get("case_id")) == cid]
                accs = [r.get("accuracy") for r in crows if isinstance(r.get("accuracy"), (int, float))]
                per_case[cid] = {
                    "runs": len(crows),
                    "accuracy": round(statistics.mean(accs), 4) if accs else None,
                    "correct_decisions": sum(r.get("correct_decisions", 0) for r in crows),
                    "total_candidates": sum(r.get("total_candidates", 0) for r in crows),
                    "decisions": [d for r in crows for d in (r.get("decisions") or [])],
                }
            total_correct = sum(v["correct_decisions"] for v in per_case.values())
            total_candidates = sum(v["total_candidates"] for v in per_case.values())
            ent["per_case"] = per_case
            ent["completed"] = sum(1 for r in rows if r.get("completed"))
            ent["completion_rate"] = round(ent["completed"] / len(rows), 4) if rows else None
            ent["accuracy"] = round(total_correct / total_candidates, 4) if total_candidates else None
            ent["correct_decisions"] = total_correct
            ent["total_candidates"] = total_candidates
            covs = [((r.get("relevant_evidence_coverage") or {}).get("rate"))
                    for r in rows if (r.get("relevant_evidence_coverage") or {}).get("rate") is not None]
            if covs:
                ent["relevant_evidence_coverage_rate"] = round(statistics.mean(covs), 4)
            ent["infrastructure_failures"] = sum(
                1 for r in rows if r.get("outcome_class") == "infrastructure_error"
                or r.get("error_class") == "infrastructure_error")
            ent["invalid_output_count"] = sum(
                1 for r in rows if r.get("outcome_class") in ("invalid_output", "output_length_exhausted"))
            for metric in ("prompt_tokens", "generated_tokens", "reasoning_tokens", "wall_seconds"):
                vs = [r.get(metric) for r in rows if isinstance(r.get(metric), (int, float))]
                if vs:
                    ent[metric] = {"min": min(vs), "max": max(vs),
                                   "sum": sum(vs),
                                   "mean": round(statistics.mean(vs), 2)}
            perf_rows = [r.get("provider_performance") for r in rows
                         if isinstance(r.get("provider_performance"), dict)
                         and r["provider_performance"].get("requests_with_performance")]
            if perf_rows:
                dt = sum(int(p.get("draft_tokens") or 0) for p in perf_rows)
                da = sum(int(p.get("draft_tokens_accepted") or 0) for p in perf_rows)
                ent["provider_performance"] = {
                    "prefill_tps_weighted": round(statistics.mean([p.get("prefill_tps_weighted") for p in perf_rows if isinstance(p.get("prefill_tps_weighted"), (int, float))]), 2) if any(isinstance(p.get("prefill_tps_weighted"), (int, float)) for p in perf_rows) else None,
                    "decode_tps_weighted": round(statistics.mean([p.get("decode_tps_weighted") for p in perf_rows if isinstance(p.get("decode_tps_weighted"), (int, float))]), 2) if any(isinstance(p.get("decode_tps_weighted"), (int, float)) for p in perf_rows) else None,
                    "draft_tokens": dt, "draft_tokens_accepted": da,
                    "draft_acceptance_pct": round(100.0 * da / dt, 2) if dt else None,
                }
        ent["run_to_run_variability"] = _run_variability(rows)
        repaired = [str(r.get("case_id")) for r in rows if r.get("parser_repaired")]
        ent["reliability"] = {
            "parser_repaired_count": len(repaired),
            "parser_repaired_cases": repaired,
            "parser_repair_rate": round(len(repaired) / len(rows), 4) if rows else None,
            "invalid_output_count": sum(
                1 for r in rows if r.get("outcome_class") in ("invalid_output", "output_length_exhausted")),
            "infrastructure_failures": sum(
                1 for r in rows if r.get("outcome_class") == "infrastructure_error"
                or r.get("error_class") == "infrastructure_error"),
        }
        tracks[track] = ent
    return {
        "schema": "codatiel_i2.benchmark_summary.v2",
        "benchmark_version": BENCHMARK_VERSION,
        "profile": profile,
        "results": len(results),
        "tracks": tracks,
    }


def render_scorecard(summary: dict[str, Any]) -> str:
    lines = [
        f"# Codatiel benchmark scorecard — {summary.get('benchmark_version')}",
        "",
        f"Profile: **{summary.get('profile')}**",
        "",
    ]
    for name, ent in (summary.get("tracks") or {}).items():
        model = ent.get("model") or {}
        lines += [
            f"## Track {name}",
            "",
            f"- Model: `{model.get('name')}` / served `{model.get('model')}`",
            f"- Checkpoint/quantization/engine: {model.get('checkpoint')} / "
            f"{model.get('quantization')} / {model.get('engine')}",
            f"- Reasoning: `{model.get('reasoning_effort')}`; seed: `{model.get('seed')}`",
            f"- Runs: {ent.get('runs')} over {len(ent.get('cases') or [])} cases",
        ]
        if name in ("autonomous", "focused"):
            sc = ent.get("score") or {}
            lines += [
                f"- Completion: {sc.get('completed')}/{sc.get('cases')} "
                f"(natural rate {ent.get('natural_completion_rate')}; forced rate {ent.get('forced_completion_rate', 0)})",
                f"- Strict historical recall: {sc.get('strict_recall_hits')}/{sc.get('expected_total')} "
                f"({sc.get('strict_recall_rate')})",
                f"- Issue-level recall: {sc.get('issue_recall_hits')}/{sc.get('expected_total')} "
                f"({sc.get('issue_recall_rate')})",
                f"- Adjudicated precision: {sc.get('adjudicated_precision')}",
                f"- Novel valid / duplicate / incorrect / unresolved: "
                f"{sc.get('novel_valid_findings')} / {sc.get('duplicate_findings')} / "
                f"{sc.get('incorrect_findings')} / {sc.get('unresolved_findings')}",
                f"- Silence controls: {sc.get('silence_controls_correct')}/{sc.get('silence_controls_total')}",
                f"- Relevant evidence coverage: {ent.get('relevant_evidence_coverage_rate')}",
                f"- Infrastructure failures: {ent.get('infrastructure_failures')}",
            ]
            if ent.get("provider_performance"):
                pp = ent["provider_performance"]
                lines.append(f"- Provider performance: prefill {pp.get('prefill_tps_weighted')} tok/s, "
                             f"decode {pp.get('decode_tps_weighted')} tok/s, "
                             f"draft acceptance {pp.get('draft_acceptance_pct')}%")
            rel = ent.get("reliability") or {}
            if rel:
                lines.append(f"- Reliability: parser-repaired {rel.get('parser_repaired_count')} "
                             f"(cases {rel.get('parser_repaired_cases')}), invalid/output-length "
                             f"{rel.get('invalid_output_count')}, infrastructure failures "
                             f"{rel.get('infrastructure_failures')}")
            for metric in ("prompt_tokens", "generated_tokens", "reasoning_tokens",
                           "wall_seconds", "tool_calls"):
                if metric in ent:
                    m = ent[metric]
                    lines.append(f"- {metric}: min {m['min']}, max {m['max']}, sum {m['sum']}, mean {m['mean']}")
        else:
            lines += [
                f"- Completed decision responses: {ent.get('completed')}/{ent.get('runs')} "
                f"({ent.get('completion_rate')})",
                f"- Decision accuracy: {ent.get('correct_decisions')}/{ent.get('total_candidates')} "
                f"({ent.get('accuracy')})",
            ]
            for metric in ("prompt_tokens", "generated_tokens", "reasoning_tokens", "wall_seconds"):
                if metric in ent:
                    m = ent[metric]
                    lines.append(f"- {metric}: min {m['min']}, max {m['max']}, sum {m['sum']}")
            if ent.get("provider_performance"):
                pp = ent["provider_performance"]
                lines.append(f"- Provider performance: prefill {pp.get('prefill_tps_weighted')} tok/s, "
                             f"decode {pp.get('decode_tps_weighted')} tok/s, "
                             f"draft acceptance {pp.get('draft_acceptance_pct')}%")
        if ent.get("run_to_run_variability"):
            lines += ["", "### Run-to-run variability", "",
                      "```json", json.dumps(ent["run_to_run_variability"], indent=1)[:4000], "```"]
        lines.append("")
    return "\n".join(lines)


def _validate_profile_config(track: str, cfg: dict[str, Any], profile: str) -> None:
    if profile != "standardised":
        return
    base = STANDARDISED_CONFIGS[track]
    overrides = {k: v for k, v in cfg.items()
                 if k not in ("profile", "benchmark_version") and base.get(k) != v}
    if overrides:
        raise SystemExit(
            "standardised profile forbids resource/task overrides "
            f"for {track}: {overrides}; use --profile model-optimised for "
            "adapted configurations")


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Codatiel versioned benchmark runner")
    sub = ap.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run one track on selected corpus cases")
    run.add_argument("--track", required=True, choices=list(TRACKS))
    run.add_argument("--manifest", required=True)
    run.add_argument("--clones", required=True)
    run.add_argument("--case", action="append", default=[])
    run.add_argument("--all-cases", action="store_true")
    run.add_argument("--model-name", required=True)
    run.add_argument("--model", required=True)
    run.add_argument("--base-url", required=True)
    run.add_argument("--api-key", default="local")
    run.add_argument("--api-key-env", default=None,
                     help="read API key from this environment variable instead of --api-key")
    run.add_argument("--max-tokens-field", choices=("max_tokens", "max_completion_tokens"),
                     default="max_tokens",
                     help="request field used for the output token limit")
    run.add_argument("--checkpoint")
    run.add_argument("--quantization")
    run.add_argument("--engine")
    run.add_argument("--reasoning-effort", default=None,
                     help="e.g. off|low|high; omit for model default")
    run.add_argument("--sampling", default=None,
                     help="JSON object of request sampling fields (e.g. {'temperature':1})")
    run.add_argument("--extra-body", default=None,
                     help="JSON object merged into request body (e.g. {'seed':7})")
    run.add_argument("--seed", type=int, default=None)
    run.add_argument("--profile", choices=("standardised", "model-optimised"),
                     default="standardised")
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument("--max-tokens", type=int, default=None)
    run.add_argument("--max-turns", type=int, default=None)
    run.add_argument("--tool-budget", type=int, default=None)
    run.add_argument("--enable-final", action=argparse.BooleanOptionalAction,
                     default=None)
    run.add_argument("--finalization-context-chars", type=int, default=None)
    run.add_argument("--context-budget-chars", type=int, default=None)
    run.add_argument("--diff-context-lines", type=int, default=None)
    run.add_argument("--candidate-set", default=None)
    run.add_argument("--adjudications", default=None)
    run.add_argument("--out", required=True)
    rescore = sub.add_parser("rescore", help="rescore saved autonomous/focused results with updated adjudications")
    rescore.add_argument("--results", required=True)
    rescore.add_argument("--manifest", required=True)
    rescore.add_argument("--adjudications", default=None)
    rescore.add_argument("--profile", default="standardised")
    rescore.add_argument("--out", required=True,
                         help="new directory for copied rescored results/summary/scorecard; originals are never overwritten")
    return ap


def _make_config(args, track: str) -> dict[str, Any]:
    cfg = dict(STANDARDISED_CONFIGS[track])
    if args.max_tokens is not None:
        cfg["max_tokens"] = args.max_tokens
    if track == "autonomous":
        if args.max_turns is not None:
            cfg["max_turns"] = args.max_turns
        if args.tool_budget is not None:
            cfg["tool_budget"] = args.tool_budget
        if args.enable_final is not None:
            cfg["enable_final"] = bool(args.enable_final)
        if args.finalization_context_chars is not None:
            cfg["finalization_context_chars"] = args.finalization_context_chars
    else:
        if args.context_budget_chars is not None:
            cfg["context_budget_chars"] = args.context_budget_chars
        if args.diff_context_lines is not None:
            cfg["diff_context_lines"] = args.diff_context_lines
    cfg["profile"] = args.profile
    cfg["benchmark_version"] = BENCHMARK_VERSION
    return cfg


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.command == "rescore":
        manifest = load_manifest(args.manifest)
        cases = {c["id"]: c for c in manifest["cases"]}
        adj = _adjudications(args.adjudications)
        results_path = Path(args.results)
        out_dir = Path(args.out).resolve()
        if out_dir == results_path.parent.resolve():
            raise SystemExit("rescore refuses to overwrite original results directory; pass a new --out directory")
        out_dir.mkdir(parents=True, exist_ok=True)
        rows = [json.loads(l) for l in results_path.read_text().splitlines() if l.strip()]  # NOSONAR - operator-supplied local benchmark path
        for r in rows:
            if r.get("track") in ("autonomous", "focused"):
                c = cases.get(r.get("case_id"))
                if c is not None:
                    r["score"] = score_case(
                        c, r.get("findings") or [], adjudications=adj,
                        review_status=r.get("review_status"),
                        complete=bool(r.get("completed")))
        out_results = out_dir / "results.jsonl"
        out_results.write_text("".join(json.dumps(r) + "\n" for r in rows))
        summary = summarize_results(rows, profile=args.profile)
        (out_dir / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
        (out_dir / "scorecard.md").write_text(render_scorecard(summary) + "\n")
        print(json.dumps({"results": str(out_results),
                          "summary": str(out_dir / "summary.json"),
                          "scorecard": str(out_dir / "scorecard.md")}, indent=1))
        return 0
    if args.command != "run":
        return 2
    manifest = load_manifest(args.manifest)
    cases = manifest["cases"]
    if args.all_cases:
        selected = cases
    else:
        wanted = set(args.case or [])
        selected = [c for c in cases if c["id"] in wanted]
    if not selected:
        raise SystemExit("no cases selected; use --all-cases or --case")
    cfg = _make_config(args, args.track)
    _validate_profile_config(args.track, cfg, args.profile)
    if args.profile == "standardised":
        missing = [name for name, value in (
            ("--checkpoint", args.checkpoint),
            ("--quantization", args.quantization),
            ("--engine", args.engine)) if not value]
        if missing:
            raise SystemExit("standardised runs require model metadata: "
                             + ", ".join(missing))
    sampling = _load_json_arg(args.sampling)
    extra_body = _load_json_arg(args.extra_body)
    api_key = args.api_key
    if args.api_key_env:
        api_key = os.environ.get(args.api_key_env)
        if not api_key:
            raise SystemExit(f"environment variable {args.api_key_env} is not set")
    model_spec = {
        "name": args.model_name,
        "model": args.model,
        "base_url": args.base_url,
        "api_key": api_key,
        "max_tokens_field": args.max_tokens_field,
        "checkpoint": args.checkpoint,
        "quantization": args.quantization,
        "engine": args.engine,
        "reasoning_effort": args.reasoning_effort,
        "sampling": sampling,
        "extra_body": extra_body,
        "seed": args.seed,
    }
    adj = _adjudications(args.adjudications)
    cand_map = _candidate_map(args.candidate_set)
    out_root = Path(args.out)
    out_root.mkdir(parents=True, exist_ok=True)  # NOSONAR - operator-supplied output directory
    results: list[dict] = []
    results_path = out_root / "results.jsonl"
    with results_path.open("w") as results_file:  # NOSONAR - operator-supplied output directory
        for case in selected:
            for repeat in range(args.repeats):
                try:
                    prepared = prepare_case(case, args.clones)
                    if args.track == "autonomous":
                        rec = run_autonomous_case(prepared, model_spec, cfg, out_root, repeat=repeat)
                        rec["score"] = score_case(
                            case, rec.get("findings") or [], adjudications=adj,
                            review_status=rec.get("review_status"),
                            complete=bool(rec.get("completed")))
                    elif args.track == "focused":
                        rec = run_focused_case(prepared, model_spec, cfg, out_root, repeat=repeat)
                        rec["score"] = score_case(
                            case, rec.get("findings") or [], adjudications=adj,
                            review_status=rec.get("review_status"),
                            complete=bool(rec.get("completed")))
                    else:
                        if case["id"] not in cand_map:
                            raise SystemExit(f"no candidates for {case['id']} in {args.candidate_set}")
                        entry = cand_map[case["id"]]
                        if isinstance(entry, list):
                            entry = {"candidates": entry}
                        rec = run_verification_case(prepared, model_spec, cfg, entry,
                                                    out_root, repeat=repeat)
                except Exception as exc:
                    rec = {
                        "benchmark_version": BENCHMARK_VERSION,
                        "track": args.track, "case_id": case["id"], "repeat": repeat,
                        "completed": False, "status": "failed",
                        "outcome_class": "infrastructure_error",
                        "error_class": "infrastructure_error",
                        "error": f"{type(exc).__name__}: {exc}",
                        "findings": [], "parser_repaired": False,
                        "model": model_metadata(model_spec), "config": cfg,
                    }
                    if args.track in ("autonomous", "focused"):
                        rec["score"] = score_case(
                            case, [], adjudications=adj,
                            review_status="unresolved", complete=False)
                results.append(rec)
                results_file.write(json.dumps(rec) + "\n")
                results_file.flush()
                print(json.dumps({
                    "track": args.track, "case": case["id"], "repeat": repeat,
                    "completed": rec.get("completed"),
                    "review_status": rec.get("review_status"),
                    "outcome_class": rec.get("outcome_class"),
                    "findings": len(rec.get("findings") or []),
                    "accuracy": rec.get("accuracy"),
                    "wall_seconds": rec.get("wall_seconds"),
                }), flush=True)
    summary = summarize_results(results, profile=args.profile)
    (out_root / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")  # NOSONAR - operator-supplied output dir
    (out_root / "scorecard.md").write_text(render_scorecard(summary) + "\n")  # NOSONAR - operator-supplied output dir
    print(json.dumps({"results": str(results_path),
                      "summary": str(out_root / "summary.json"),
                      "scorecard": str(out_root / "scorecard.md")}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
