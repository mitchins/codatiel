"""Runners for the three independently executable benchmark tracks.

A. autonomous  — model has repository tools via the corrected service harness.
B. focused     — model receives a deterministic focused evidence pack, no tools.
C. verification— model confirms/rejects candidate findings from supplied evidence.

Scoring and run records share the same corpus manifest and scoring helpers.
No expected-finding labels are sent to the model in any track.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from codatiel_i2.benchmark import BENCHMARK_VERSION
from codatiel_i2.benchmark.context import (
    build_focused_context,
    expected_location_coverage,
)
from codatiel_i2.benchmark.scoring import score_case

FOCUSED_PROMPT_VERSION = "focused-review-v2.0"
VERIFICATION_PROMPT_VERSION = "finding-verification-v2.0"

FOCUSED_SYSTEM = """You are Codatiel I2, a self-hosted semantic regression scanner. Scope: contracts, authorization, docs_code, operating_constraints, semantic_twins regressions only. No style, naming, or general advice.

This is a focused review. No tools are available; do not call or request tools. The harness supplies a deterministic evidence pack containing the actual diff, relevant surrounding source, local dependencies, behavioral contracts/documentation and applicable tests. Treat the supplied material as evidence you have read. Do not assume contents of files not shown. Do not report style, naming or general advice.

Return exactly one JSON object and no other text:
{"status":"finding"|"silence","summary":"...","findings":[{"detector":"contracts|authorization|docs_code|operating_constraints|semantic_twins","title":"...","path":"repo-relative path","revision":"base|head","line_start":1,"line_end":1,"claim":"what changed and why it matters","evidence_ids":[]}]}

If no in-scope regression is supported, return {"status":"silence","summary":"what you checked","findings":[]}. A silence with an empty findings list is a valid complete review."""

VERIFICATION_SYSTEM = """You are Codatiel I2, a self-hosted semantic regression scanner. Scope: contracts, authorization, docs_code, operating_constraints, semantic_twins regressions only. No style, naming, or general advice.

This is a finding-verification task, not independent discovery. No tools are available. The harness supplies a deterministic evidence pack and a list of proposed candidate findings. Independently confirm or reject EACH candidate using only the supplied evidence. Confirm only if the evidence supports that the change introduced an in-scope regression at the stated location/claim; reject if the claim is unsupported, misread, out of scope, pre-existing behaviour unrelated to the change, or points to the wrong location/mechanism. Do not invent new findings.

Return exactly one JSON object and no other text:
{"decisions":[{"candidate_id":"...","verdict":"confirm"|"reject","rationale":"..."}]}"""


def _now_wall(started: float) -> float:
    return round(time.time() - started, 2)


def _extra_body(model_spec: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    if model_spec.get("reasoning_effort") is not None:
        extra["reasoning_effort"] = model_spec["reasoning_effort"]
    for k, v in (model_spec.get("sampling") or {}).items():
        if k in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
            continue
        if v is not None:
            extra[k] = v
    for k, v in (model_spec.get("extra_body") or {}).items():
        extra[k] = v
    if model_spec.get("seed") is not None and "seed" not in extra:
        extra["seed"] = model_spec["seed"]
    return extra


def model_metadata(model_spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": model_spec.get("name"),
        "model": model_spec.get("model"),
        "checkpoint": model_spec.get("checkpoint"),
        "quantization": model_spec.get("quantization"),
        "engine": model_spec.get("engine"),
        "reasoning_effort": model_spec.get("reasoning_effort"),
        "sampling": model_spec.get("sampling") or {},
        "extra_body": model_spec.get("extra_body") or {},
        "seed": model_spec.get("seed"),
        "base_url": model_spec.get("base_url"),
        "max_tokens_field": model_spec.get("max_tokens_field") or "max_tokens",
    }


def _make_autonomous_model(model_spec: dict[str, Any]) -> Any:
    from codatiel_i2 import runtime_sdk
    if model_spec.get("model_obj") is not None:
        return model_spec["model_obj"]
    base_url = model_spec.get("base_url")
    if not base_url:
        raise ValueError("autonomous track requires base_url or model_obj")
    return runtime_sdk.gemma_model(
        model=model_spec["model"], base_url=base_url,
        api_key=model_spec.get("api_key") or "local")


def _direct_call(model_spec: dict[str, Any], system: str, user: str,
                 max_tokens: int) -> dict[str, Any]:
    fn: Callable[[dict, str, str, int], dict] | None = model_spec.get("call_fn")
    if fn is not None:
        return fn(model_spec, system, user, max_tokens)
    from openai import OpenAI
    client = OpenAI(base_url=model_spec["base_url"],
                    api_key=model_spec.get("api_key") or "local",
                    timeout=1800)
    try:
        return _direct_call_with_client(client, model_spec, system, user, max_tokens)
    finally:
        try:
            client.close()
        except Exception:
            pass


def _direct_call_with_client(client: Any, model_spec: dict[str, Any],
                             system: str, user: str,
                             max_tokens: int) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "model": model_spec["model"],
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }
    kwargs[model_spec.get("max_tokens_field") or "max_tokens"] = max_tokens
    extra = _extra_body(model_spec)
    if extra:
        kwargs["extra_body"] = extra
    sampling = model_spec.get("sampling") or {}
    for key in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
        if sampling.get(key) is not None:
            kwargs[key] = sampling[key]
    started = time.time()
    resp = client.chat.completions.create(**kwargs)
    wall = _now_wall(started)
    choice = resp.choices[0]
    usage = getattr(resp, "usage", None)
    raw_usage = {}
    try:
        raw_usage = usage.model_dump() if usage is not None else {}
    except Exception:
        raw_usage = {}
    reasoning = None
    details = raw_usage.get("completion_tokens_details") if isinstance(raw_usage, dict) else None
    if isinstance(details, dict):
        reasoning = details.get("reasoning_tokens")
    prompt_tps = raw_usage.get("prompt_tokens_per_second") if isinstance(raw_usage, dict) else None
    decode_tps = raw_usage.get("completion_tokens_per_second") if isinstance(raw_usage, dict) else None
    draft = raw_usage.get("draft_tokens") if isinstance(raw_usage, dict) else None
    accepted = raw_usage.get("draft_tokens_accepted") if isinstance(raw_usage, dict) else None
    perf = {
        "requests_with_performance": 1 if (prompt_tps is not None or decode_tps is not None) else 0,
        "prefill_tps_weighted": prompt_tps,
        "decode_tps_weighted": decode_tps,
        "draft_tokens": draft or 0,
        "draft_tokens_accepted": accepted or 0,
        "draft_acceptance_pct": (round(100.0 * accepted / draft, 2)
                                 if draft and accepted is not None else None),
        "max_prompt_tokens": raw_usage.get("prompt_tokens") if isinstance(raw_usage, dict) else None,
        "max_completion_tokens": raw_usage.get("completion_tokens") if isinstance(raw_usage, dict) else None,
    }
    return {
        "content": choice.message.content or "",
        "finish_reason": choice.finish_reason,
        "wall_seconds": wall,
        "usage": raw_usage,
        "prompt_tokens": raw_usage.get("prompt_tokens"),
        "completion_tokens": raw_usage.get("completion_tokens"),
        "reasoning_tokens": reasoning,
        "provider_performance": perf,
    }


def _parse_output(text: str) -> tuple[dict, list[str]]:
    from codatiel_i2.service import _parse_model_output
    return _parse_model_output(text)


def _autonomous_evidence_coverage(run_dir: Path,
                                  expected_findings: list[dict]) -> dict[str, Any]:
    import collections
    ev_path = run_dir / "evidence.jsonl"
    evs: list[dict] = []
    if ev_path.exists():
        for line in ev_path.read_text().splitlines():
            if line.strip():
                try:
                    evs.append(json.loads(line))
                except Exception:
                    pass
    out = []
    for exp in expected_findings or []:
        path = str(exp.get("path") or "")
        try:
            es = int(exp.get("line_start"))
            ee = int(exp.get("line_end") or es)
        except Exception:
            out.append({"expected_title": exp.get("title"), "covered": False})
            continue
        covered = False
        for ev in evs:
            if str(ev.get("path") or "") != path:
                continue
            if ev.get("tool") == "diff_window" or ev.get("kind") in ("diff_hunk", "diff_window"):
                ex = str(ev.get("excerpt") or "")
                for m in re.finditer(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", ex, re.M):
                    hs = int(m.group(1)); hc = int(m.group(2) or 1)
                    if not (hs + hc - 1 < es - 5 or hs > ee + 5):
                        covered = True
                        break
            ls = ev.get("line_start")
            le = ev.get("line_end") or ls
            if covered:
                break
            if ls is None:
                continue
            if not (int(le) < es - 5 or int(ls) > ee + 5):
                covered = True
                break
        out.append({"expected_title": exp.get("title"), "expected_path": path,
                    "line_start": es, "line_end": ee, "covered": covered})
    return {"items": out,
            "covered": sum(1 for x in out if x["covered"]),
            "total": len(out),
            "rate": (round(sum(1 for x in out if x["covered"]) / len(out), 4)
                     if out else None)}


def run_autonomous_case(case: dict[str, Any], model_spec: dict[str, Any],
                        config: dict[str, Any], out_root: Path,
                        *, repeat: int = 0) -> dict[str, Any]:
    from codatiel_i2 import service as S
    from agents.model_settings import ModelSettings
    model = _make_autonomous_model(model_spec)
    settings_kwargs: dict[str, Any] = {}
    extra = _extra_body(model_spec)
    max_tokens_field = model_spec.get("max_tokens_field") or "max_tokens"
    if config.get("max_tokens") is not None:
        if max_tokens_field == "max_completion_tokens":
            extra["max_completion_tokens"] = config["max_tokens"]
        else:
            settings_kwargs["max_tokens"] = config["max_tokens"]
    sampling = model_spec.get("sampling") or {}
    for key in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
        if sampling.get(key) is not None:
            settings_kwargs[key] = sampling[key]
    if extra:
        settings_kwargs["extra_body"] = extra
    settings = ModelSettings(**settings_kwargs) if settings_kwargs else None
    runs_root = out_root / "runs" / f"repeat-{repeat}"
    work_root = out_root / "work" / f"repeat-{repeat}"
    started = time.time()
    out = S.review_local(
        case["_repo_root"], case["base_sha"], case["head_sha"],
        model=model,
        model_name=f"{model_spec.get('name') or 'local'}:{model_spec.get('model')}",
        runs_root=runs_root, work_root=work_root,
        max_turns=int(config.get("max_turns", 11)),
        model_settings=settings,
        rate=config.get("rate") or {"input": 0.0, "output": 0.0},
        rate_status=config.get("rate_status", "local_zero_cost"),
        max_usd_per_review=config.get("max_usd_per_review", 1.0),
        tool_budget=int(config.get("tool_budget", 40)),
        inventory_strategy=config.get("inventory_strategy", "bundle-0.1"),
        enable_final=bool(config.get("enable_final", True)),
        finalization_context_chars=config.get("finalization_context_chars"),
    )
    wall = _now_wall(started)
    run_dir = Path(out.get("run_dir")) if out.get("run_dir") else None
    parsed: dict[str, Any] = {"status": "unresolved", "findings": []}
    parse_errors: list[str] = []
    metrics: dict[str, Any] = {}
    if run_dir is not None:
        mo_path = run_dir / "model_output.json"
        if mo_path.exists():
            mo = json.loads(mo_path.read_text())
            parsed = mo.get("parsed") or parsed
            parse_errors = list(mo.get("parse_errors") or [])
        metrics = json.loads((run_dir / "metrics.json").read_text()) if (run_dir / "metrics.json").exists() else {}
    status = out.get("status") or metrics.get("status")
    review_status = parsed.get("status")
    completed = status == "complete" and review_status in ("finding", "silence")
    findings = parsed.get("findings") if (completed and review_status == "finding") else []
    stage = out.get("stage") or metrics.get("stage")
    outcome_class = metrics.get("outcome_class") or out.get("outcome_class")
    error_class = metrics.get("error_class") or out.get("error_class")
    if not outcome_class:
        if (status == "budget_refused" or "budget" in str(stage or "")):
            outcome_class = "budget_ceiling" if ("ceiling" in str(stage) or status == "budget_refused") else "investigation_budget_exhausted"
        elif status == "failed" or status == "error" or status is None:
            outcome_class = "infrastructure_error"
            error_class = error_class or "infrastructure_error"
    spend = metrics.get("spend") or {}
    usage = spend.get("usage") or {}
    fin = metrics.get("finalization") or {}
    completion_mode = ("forced" if fin.get("validation_ok") else
                       ("natural" if status in ("complete", "inconclusive") else "not_completed"))
    redundant = None
    coverage = _autonomous_evidence_coverage(
        run_dir, case.get("expected_findings") or []) if run_dir else {"items": [], "covered": 0, "total": 0, "rate": None}
    rec = {
        "benchmark_version": BENCHMARK_VERSION,
        "track": "autonomous",
        "case_id": case.get("id"),
        "repeat": repeat,
        "run_dir": str(run_dir) if run_dir else None,
        "status": status,
        "outcome_class": outcome_class,
        "error_class": error_class,
        "review_status": review_status,
        "completed": completed,
        "completion_mode": completion_mode,
        "natural_completion": completion_mode == "natural",
        "forced_completion": completion_mode == "forced",
        "findings": findings or [],
        "parse_errors": parse_errors,
        "parser_repaired": any(any(tag in str(e) for tag in (
            "lenient_control_chars", "repaired_trailing_json", "fence_strip"))
            for e in parse_errors),
        "prompt_version": metrics.get("instructions_version") or "canonical-minimal-0.1 + explicit budget guidance",
        "finalization": fin,
        "provider_finish_reasons": metrics.get("provider_finish_reasons") or [],
        "provider_performance": metrics.get("provider_performance"),
        "prompt_tokens": usage.get("input_tokens"),
        "generated_tokens": usage.get("output_tokens"),
        "reasoning_tokens": (spend.get("reasoning_output_tokens")
                             if spend.get("reasoning_output_tokens") is not None
                             else (metrics.get("provider_performance") or {}).get("reasoning_tokens_total")),
        "requests": usage.get("requests"),
        "tool_calls": metrics.get("tool_calls"),
        "wall_seconds": metrics.get("wall_seconds", wall),
        "relevant_evidence_coverage": coverage,
        "model": model_metadata(model_spec),
        "config": dict(config),
    }
    scoring = score_case(case, findings or [], review_status=review_status,
                         complete=completed)
    rec["score"] = scoring
    return rec


def _focused_user(context_text: str) -> str:
    return (
        "Review the supplied evidence pack for the BASE..HEAD change and return "
        "the final JSON review described in the system instructions.\n\n"
        + context_text
    )


def run_focused_case(case: dict[str, Any], model_spec: dict[str, Any],
                     config: dict[str, Any], out_root: Path,
                     *, repeat: int = 0) -> dict[str, Any]:
    bundle = build_focused_context(
        case["_repo_root"], case["base_sha"], case["head_sha"],
        budget_chars=int(config.get("context_budget_chars", 120_000)),
        diff_context_lines=int(config.get("diff_context_lines", 25)))
    call = _direct_call(model_spec, FOCUSED_SYSTEM, _focused_user(bundle["text"]),
                        int(config.get("max_tokens", 8192)))
    parsed, parse_errors = _parse_output(call.get("content", ""))
    review_status = parsed.get("status")
    completed = review_status in ("finding", "silence")
    findings = parsed.get("findings") if (completed and review_status == "finding") else []
    coverage = expected_location_coverage(bundle, case.get("expected_findings") or [])
    out_dir = out_root / "artifacts" / f"repeat-{repeat}" / str(case.get("id"))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "focused_prompt.txt").write_text(bundle["text"])
    (out_dir / "response.json").write_text(json.dumps(call, indent=1))
    (out_dir / "context_manifest.json").write_text(json.dumps({
        "included": bundle["included"], "skipped": bundle["skipped"],
        "chars": bundle["chars"], "budget_chars": bundle["budget_chars"]}, indent=1))
    if completed:
        outcome_class, error_class = "complete", None
    else:
        error_class = "output_length_exhausted" if call.get("finish_reason") == "length" else "invalid_output"
        outcome_class = error_class
    rec = {
        "benchmark_version": BENCHMARK_VERSION,
        "track": "focused",
        "case_id": case.get("id"),
        "repeat": repeat,
        "artifacts": str(out_dir),
        "review_status": review_status,
        "outcome_class": outcome_class,
        "error_class": error_class,
        "completed": completed,
        "completion_mode": "natural" if completed else "not_completed",
        "natural_completion": completed,
        "forced_completion": False,
        "findings": findings or [],
        "parse_errors": parse_errors,
        "parser_repaired": any(any(tag in str(e) for tag in (
            "lenient_control_chars", "repaired_trailing_json", "fence_strip"))
            for e in parse_errors),
        "finish_reason": call.get("finish_reason"),
        "prompt_tokens": call.get("prompt_tokens"),
        "generated_tokens": call.get("completion_tokens"),
        "reasoning_tokens": call.get("reasoning_tokens"),
        "wall_seconds": call.get("wall_seconds"),
        "provider_performance": call.get("provider_performance"),
        "context_chars": bundle["chars"],
        "context_budget_chars": bundle["budget_chars"],
        "relevant_evidence_coverage": {
            "items": coverage,
            "covered": sum(1 for x in coverage if x["covered"]),
            "total": len(coverage),
            "rate": (round(sum(1 for x in coverage if x["covered"]) / len(coverage), 4)
                     if coverage else None),
        },
        "model": model_metadata(model_spec),
        "config": dict(config),
        "prompt_version": FOCUSED_PROMPT_VERSION,
    }
    rec["score"] = score_case(case, findings or [], review_status=review_status,
                              complete=completed)
    return rec


def _verification_user(context_text: str, candidates: list[dict[str, Any]]) -> str:
    rendered = []
    for c in candidates:
        f = c.get("finding") or {}
        rendered.append({
            "candidate_id": c.get("candidate_id"),
            "detector": f.get("detector"),
            "title": f.get("title"),
            "path": f.get("path"),
            "revision": f.get("revision", "head"),
            "line_start": f.get("line_start"),
            "line_end": f.get("line_end"),
            "claim": f.get("claim"),
        })
    return (
        "Verify EACH candidate finding below against the supplied evidence pack. "
        "Do not discover new findings. Return the decisions JSON object.\n\n"
        "## Candidate findings\n" + json.dumps(rendered, indent=1)
        + "\n\n## Evidence pack\n" + context_text
    )


def _parse_decisions(text: str) -> tuple[dict, list[str]]:
    raw = (text or "").strip()
    s = raw
    warnings: list[str] = []
    if s.startswith("```"):
        s = s.strip("`")
        if s.startswith("json"):
            s = s[4:].lstrip()
        warnings.append(f"fence_strip: removed ``` fences (raw length {len(raw)}, stripped length {len(s)})")
    parsed = None
    candidates = [s]
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        candidate = s[start:end + 1]
        if candidate != s:
            candidates.append(candidate)
    last_exc: Exception | None = None
    for ci, candidate in enumerate(candidates):
        try:
            parsed = json.loads(candidate)
            if ci > 0:
                warnings.append(
                    f"repaired_trailing_json: extracted valid JSON object from "
                    f"prose+JSON (raw length {len(s)}, json length {len(candidate)})")
            break
        except Exception as exc:
            last_exc = exc
            if "control character" in str(exc).lower():
                try:
                    parsed = json.loads(candidate, strict=False)
                    if ci > 0:
                        warnings.append(
                            f"repaired_trailing_json: extracted valid JSON object from "
                            f"prose+JSON (raw length {len(s)}, json length {len(candidate)})")
                    warnings.append(
                        "lenient_control_chars: accepted unescaped control "
                        "character(s) inside JSON string(s)")
                    break
                except Exception:
                    pass
    if parsed is None:
        return {"decisions": []}, [f"unparseable verification output: {last_exc}"]
    if not isinstance(parsed, dict):
        return {"decisions": []}, ["verification output not an object"]
    decisions = parsed.get("decisions")
    if not isinstance(decisions, list):
        return {"decisions": []}, ["verification output missing decisions list"]
    out = {"decisions": decisions}
    if warnings:
        out["parse_warnings"] = warnings
    return out, []


def run_verification_case(case: dict[str, Any], model_spec: dict[str, Any],
                          config: dict[str, Any], candidate_entry: dict[str, Any],
                          out_root: Path, *, repeat: int = 0) -> dict[str, Any]:
    bundle = build_focused_context(
        case["_repo_root"], case["base_sha"], case["head_sha"],
        budget_chars=int(config.get("context_budget_chars", 120_000)),
        diff_context_lines=int(config.get("diff_context_lines", 25)))
    candidates = candidate_entry.get("candidates") or []
    verification_user = _verification_user(bundle["text"], candidates)
    call = _direct_call(model_spec, VERIFICATION_SYSTEM,
                        verification_user,
                        int(config.get("max_tokens", 8192)))
    parsed, parse_errors = _parse_decisions(call.get("content", ""))
    decisions = parsed.get("decisions") or []
    by_id = {str(d.get("candidate_id")): d for d in decisions if isinstance(d, dict)}
    truth = {str(c.get("candidate_id")): c.get("truth") for c in candidates}
    missing_decisions = [cid for cid in truth if str(cid) not in by_id]
    invalid_verdicts = []
    for cid in truth:
        dec = by_id.get(str(cid))
        if dec is not None:
            raw_verdict = dec.get("verdict")
            norm = str(raw_verdict).strip().lower() if isinstance(raw_verdict, str) else ""
            if norm not in ("confirm", "reject"):
                invalid_verdicts.append(f"{cid}:{raw_verdict!r}")
    if missing_decisions:
        parse_errors = list(parse_errors) + [
            "missing_candidate_decisions: " + ",".join(missing_decisions)]
    if invalid_verdicts:
        parse_errors = list(parse_errors) + [
            "invalid_candidate_verdicts: " + ",".join(invalid_verdicts)]
    adjudicated = []
    for cid, true_label in truth.items():
        dec = by_id.get(str(cid))
        raw_verdict = (dec or {}).get("verdict")
        verdict = (str(raw_verdict).strip().lower()
                   if isinstance(raw_verdict, str) and raw_verdict.strip() else "missing")
        expected_verdict = "confirm" if true_label == "genuine" else "reject"
        adjudicated.append({
            "candidate_id": cid,
            "truth": true_label,
            "verdict": verdict,
            "expected_verdict": expected_verdict,
            "correct": verdict == expected_verdict,
            "rationale": (dec or {}).get("rationale"),
        })
    correct = sum(1 for x in adjudicated if x["correct"])
    coverage = expected_location_coverage(bundle, case.get("expected_findings") or [])
    out_dir = out_root / "artifacts" / f"repeat-{repeat}" / str(case.get("id"))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "verification_prompt.txt").write_text(
        VERIFICATION_SYSTEM + "\n\n" + verification_user)
    (out_dir / "context_manifest.json").write_text(json.dumps({
        "included": bundle["included"], "skipped": bundle["skipped"],
        "chars": bundle["chars"], "budget_chars": bundle["budget_chars"],
        "candidates": [{k: v for k, v in c.items() if k != "truth"}
                       for c in candidates]}, indent=1))
    (out_dir / "response.json").write_text(json.dumps(call, indent=1))
    completed = not parse_errors
    if completed:
        outcome_class, error_class = "complete", None
    else:
        error_class = "output_length_exhausted" if call.get("finish_reason") == "length" else "invalid_output"
        outcome_class = error_class
    rec = {
        "benchmark_version": BENCHMARK_VERSION,
        "track": "verification",
        "case_id": case.get("id"),
        "repeat": repeat,
        "artifacts": str(out_dir),
        "outcome_class": outcome_class,
        "error_class": error_class,
        "completed": completed,
        "parse_errors": parse_errors,
        "missing_decisions": missing_decisions,
        "invalid_verdicts": invalid_verdicts,
        "parse_warnings": parsed.get("parse_warnings") or [],
        "parser_repaired": any(any(tag in str(e) for tag in (
            "lenient_control_chars", "repaired_trailing_json", "fence_strip"))
            for e in (parsed.get("parse_warnings") or [])),
        "decisions": adjudicated,
        "correct_decisions": correct,
        "total_candidates": len(adjudicated),
        "accuracy": round(correct / len(adjudicated), 4) if adjudicated else None,
        "finish_reason": call.get("finish_reason"),
        "prompt_tokens": call.get("prompt_tokens"),
        "generated_tokens": call.get("completion_tokens"),
        "reasoning_tokens": call.get("reasoning_tokens"),
        "wall_seconds": call.get("wall_seconds"),
        "provider_performance": call.get("provider_performance"),
        "context_chars": bundle["chars"],
        "relevant_evidence_coverage": {
            "items": coverage,
            "covered": sum(1 for x in coverage if x["covered"]),
            "total": len(coverage),
            "rate": (round(sum(1 for x in coverage if x["covered"]) / len(coverage), 4)
                     if coverage else None),
        },
        "model": model_metadata(model_spec),
        "config": dict(config),
        "prompt_version": VERIFICATION_PROMPT_VERSION,
        "candidate_set_version": candidate_entry.get("version"),
    }
    return rec


def load_manifest(path: Path | str) -> dict[str, Any]:
    return json.loads(Path(path).read_text())  # NOSONAR - operator-supplied local benchmark manifest


def prepare_case(case: dict[str, Any], clones_root: Path | str) -> dict[str, Any]:
    out = dict(case)
    out["_repo_root"] = str(Path(clones_root) / case["repo"].replace("/", "__"))
    return out
