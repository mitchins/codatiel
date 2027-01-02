#!/usr/bin/env python3
"""One-command reusable entry point for all three benchmark tracks.

Example:
  python benchmark/run_model_benchmark.py \
    --model-name qwen4 --model Qwen4-35B-A3B \
    --base-url http://192.168.2.216:8745/v1 \
    --checkpoint Qwen4-35B-A3B --quantization UD-Q4_K_XL --engine "gufo 0.46.0" \
    --reasoning-effort off --seed 42 \
    --manifest /data/coding/codatiel-i2/regression-suite/manifest.json \
    --clones /data/coding/codatiel-i2/semdup-08/devstate/clones \
    --candidate-set /data/coding/codatiel-i2/benchmark-v2/candidates/verification-candidates-v2.0.json \
    --adjudications /data/coding/codatiel-i2/benchmark-v2/adjudications.json \
    --out /path/to/results/<model>-standardised

Defaults for manifest/clones/candidate-set/adjudications can be supplied by
environment variables CODATIEL_BENCHMARK_MANIFEST, CODATIEL_BENCHMARK_CLONES,
CODATIEL_BENCHMARK_CANDIDATES, CODATIEL_BENCHMARK_ADJUDICATIONS.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Run all three Codatiel benchmark tracks for one model")
    ap.add_argument("--model-name", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--api-key", default="local")
    ap.add_argument("--api-key-env", default=None)
    ap.add_argument("--checkpoint", default=None)
    ap.add_argument("--quantization", default=None)
    ap.add_argument("--engine", default=None)
    ap.add_argument("--reasoning-effort", default=None)
    ap.add_argument("--sampling", default='{"temperature":1.0}')
    ap.add_argument("--extra-body", default=None)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--max-tokens", type=int, default=8192)
    ap.add_argument("--max-tokens-field", choices=("max_tokens", "max_completion_tokens"),
                    default="max_tokens")
    ap.add_argument("--profile", choices=("standardised", "model-optimised"),
                    default="standardised")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--manifest", default=os.environ.get("CODATIEL_BENCHMARK_MANIFEST"))
    ap.add_argument("--clones", default=os.environ.get("CODATIEL_BENCHMARK_CLONES"))
    ap.add_argument("--candidate-set", default=os.environ.get("CODATIEL_BENCHMARK_CANDIDATES"))
    ap.add_argument("--adjudications", default=os.environ.get("CODATIEL_BENCHMARK_ADJUDICATIONS"))
    ap.add_argument("--case", action="append", default=[])
    ap.add_argument("--all-cases", action="store_true")
    ap.add_argument("--max-turns", type=int, default=None)
    ap.add_argument("--tool-budget", type=int, default=None)
    ap.add_argument("--enable-final", action=argparse.BooleanOptionalAction, default=None)
    ap.add_argument("--finalization-context-chars", type=int, default=None)
    ap.add_argument("--context-budget-chars", type=int, default=None)
    ap.add_argument("--diff-context-lines", type=int, default=None)
    ap.add_argument("--out", required=True)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.manifest or not args.clones or not args.candidate_set:
        raise SystemExit("manifest, clones and candidate-set are required (flags or env vars)")
    if not args.all_cases and not args.case:
        args.all_cases = True
    from codatiel_i2.benchmark import BENCHMARK_VERSION
    from codatiel_i2.benchmark.cli import main as cli_main
    out_root = Path(args.out)
    out_root.mkdir(parents=True, exist_ok=True)  # NOSONAR - operator-supplied output directory
    base = [
        "--manifest", args.manifest, "--clones", args.clones,
        "--model-name", args.model_name, "--model", args.model,
        "--base-url", args.base_url, "--api-key", args.api_key,
        "--max-tokens", str(args.max_tokens), "--max-tokens-field", args.max_tokens_field,
        "--profile", args.profile, "--repeats", str(args.repeats),
        "--sampling", args.sampling,
    ]
    if args.api_key_env:
        base += ["--api-key-env", args.api_key_env]
    for flag, value in (("--checkpoint", args.checkpoint), ("--quantization", args.quantization),
                        ("--engine", args.engine), ("--reasoning-effort", args.reasoning_effort),
                        ("--extra-body", args.extra_body), ("--max-turns", args.max_turns),
                        ("--tool-budget", args.tool_budget), ("--context-budget-chars", args.context_budget_chars),
                        ("--diff-context-lines", args.diff_context_lines),
                        ("--finalization-context-chars", args.finalization_context_chars)):
        if value is not None:
            base += [flag, str(value)]
    if args.seed is not None:
        base += ["--seed", str(args.seed)]
    if args.enable_final is not None:
        base += ["--enable-final" if args.enable_final else "--no-enable-final"]
    if args.all_cases:
        base += ["--all-cases"]
    for case in args.case:
        base += ["--case", case]
    outdirs = {}
    for track in ("focused", "verification", "autonomous"):
        track_out = out_root / track
        outdirs[track] = str(track_out)
        extra = ["--track", track, "--out", str(track_out)]
        if track == "verification":
            extra += ["--candidate-set", args.candidate_set]
        elif args.adjudications:
            extra += ["--adjudications", args.adjudications]
        rc = cli_main(["run"] + base + extra)
        if rc != 0:
            return rc
    summaries = {}
    for track, outdir in outdirs.items():
        sp = Path(outdir) / "summary.json"
        if sp.exists():
            summaries[track] = json.loads(sp.read_text())
    combined = {"benchmark_version": BENCHMARK_VERSION,
                "profile": args.profile, "model_name": args.model_name,
                "model": args.model, "tracks": summaries}
    (out_root / "combined-summary.json").write_text(json.dumps(combined, indent=1) + "\n")  # NOSONAR - operator-supplied output dir
    lines = [f"# Benchmark run — {args.model_name} ({args.model})", "",
             f"Profile: `{args.profile}`; combined summary: `combined-summary.json`", ""]
    for track, outdir in outdirs.items():
        lines.append(f"- **{track}**: `{outdir}/results.jsonl` / `summary.json` / `scorecard.md`")
    (out_root / "SUMMARY.md").write_text("\n".join(lines) + "\n")  # NOSONAR - operator-supplied output dir
    print(json.dumps({"out": str(out_root), "summary": str(out_root / "combined-summary.json")}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
