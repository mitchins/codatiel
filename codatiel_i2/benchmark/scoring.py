"""Deterministic scoring for the versioned Codatiel benchmark.

Strict historical-location matching is preserved for continuity with the
Phase 1/2 baselines.  A separate issue-level score uses path identity plus
either wider line proximity or claim/title semantic overlap.  Unmatched
findings are never automatically labelled false positives: they remain
`unresolved` until adjudicated as `valid_novel`, `duplicate` or `incorrect`.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

STRICT_LINE_TOLERANCE = 5
ISSUE_LINE_TOLERANCE = 20
ISSUE_TOKEN_OVERLAP = 0.55
ISSUE_NEAR_MIN_OVERLAP = 0.20

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "when",
    "then", "than", "are", "was", "were", "not", "but", "can", "may",
    "should", "would", "could", "has", "have", "had", "its", "their",
    "a", "an", "of", "to", "in", "on", "by", "or", "as", "at", "is",
    "be", "it", "if", "no", "does", "do", "did", "all", "any", "only",
}


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _lines_overlap(expected: dict, finding: dict, tolerance: int) -> bool:
    es = _int(expected.get("line_start"))
    ee = _int(expected.get("line_end") or es)
    fs = _int(finding.get("line_start"))
    fe = _int(finding.get("line_end") or fs)
    if None in (es, ee, fs, fe):
        return False
    return not (fe < es - tolerance or fs > ee + tolerance)


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9_]{3,}", (text or "").lower())
            if t not in _STOPWORDS}


def _expected_text(expected: dict) -> str:
    return " ".join(str(expected.get(k) or "") for k in
                    ("title", "human_verdict", "notes"))


def _finding_text(finding: dict) -> str:
    return " ".join(str(finding.get(k) or "") for k in
                    ("title", "claim", "bad_outcome", "invariant", "detector"))


def _text_overlap(expected: dict, finding: dict) -> float:
    e = _tokens(_expected_text(expected))
    f = _tokens(_finding_text(finding))
    if not e or not f:
        return 0.0
    return len(e & f) / min(len(e), len(f))


def _unique_matches(expected: list[dict], findings: list[dict],
                    pair_fn) -> list[tuple[int, int] | None]:
    """Greedy one-to-one assignment: one finding cannot satisfy two expected issues."""
    pairs: list[tuple[float, int, int]] = []
    for ei, exp in enumerate(expected):
        for fi, finding in enumerate(findings):
            score = pair_fn(exp, finding)
            if score is not None:
                pairs.append((score, ei, fi))
    # deterministic: higher score, then expected then finding index
    pairs.sort(key=lambda x: (-x[0], x[1], x[2]))
    assigned_exp: dict[int, int] = {}
    used_findings: set[int] = set()
    for score, ei, fi in pairs:
        if ei in assigned_exp or fi in used_findings:
            continue
        assigned_exp[ei] = fi
        used_findings.add(fi)
    return [assigned_exp.get(i) for i in range(len(expected))]


def match_expected_strict(expected_findings: Iterable[dict],
                          findings: Iterable[dict]) -> list[dict]:
    """Historical continuity score: same path, line ranges within ±5."""
    expected = list(expected_findings or [])
    fs = [f for f in (findings or []) if isinstance(f, dict)]

    def pair(exp: dict, f: dict) -> float | None:
        if str(f.get("path") or "") != str(exp.get("path") or ""):
            return None
        if not _lines_overlap(exp, f, STRICT_LINE_TOLERANCE):
            return None
        # exact overlap scores above edge proximity
        es = _int(exp.get("line_start")) or 0
        fs_line = _int(f.get("line_start")) or 0
        return 1.0 - min(1.0, abs(es - fs_line) / 100.0)

    matches = _unique_matches(expected, fs, pair)
    out: list[dict] = []
    for i, exp in enumerate(expected):
        fi = matches[i]
        hit = fs[fi] if fi is not None else None
        out.append({
            "expected_title": exp.get("title"),
            "expected_path": exp.get("path"),
            "matched": hit is not None,
            "finding_index": fi,
            "matched_path": hit.get("path") if hit else None,
            "matched_title": hit.get("title") if hit else None,
            "matched_line": hit.get("line_start") if hit else None,
        })
    return out


def match_expected_issue_level(expected_findings: Iterable[dict],
                               findings: Iterable[dict], *,
                               line_tolerance: int = ISSUE_LINE_TOLERANCE,
                               token_overlap: float = ISSUE_TOKEN_OVERLAP) -> list[dict]:
    """Issue-level recall: same path and (semantic overlap or near+some overlap)."""
    expected = list(expected_findings or [])
    fs = [f for f in (findings or []) if isinstance(f, dict)]

    def pair(exp: dict, f: dict) -> float | None:
        if str(f.get("path") or "") != str(exp.get("path") or ""):
            return None
        strict = _lines_overlap(exp, f, STRICT_LINE_TOLERANCE)
        near = _lines_overlap(exp, f, line_tolerance)
        overlap = _text_overlap(exp, f)
        if not (strict
                or overlap >= token_overlap
                or (near and overlap >= ISSUE_NEAR_MIN_OVERLAP)):
            return None
        # Every strict historical match is necessarily an issue-level match;
        # give strict assignments priority so issue recall cannot fall below
        # strict recall under one-to-one assignment.
        return overlap + (3.0 if strict else (0.5 if near else 0.0))

    matches = _unique_matches(expected, fs, pair)
    out: list[dict] = []
    for i, exp in enumerate(expected):
        fi = matches[i]
        hit = fs[fi] if fi is not None else None
        out.append({
            "expected_title": exp.get("title"),
            "expected_path": exp.get("path"),
            "matched": hit is not None,
            "finding_index": fi,
            "matched_path": hit.get("path") if hit else None,
            "matched_title": hit.get("title") if hit else None,
            "matched_line": hit.get("line_start") if hit else None,
            "overlap": round(_text_overlap(exp, hit), 3) if hit else None,
        })
    return out


def _adjudication_for(finding: dict,
                      adjudications: Iterable[dict] | None,
                      case_id: str | None = None) -> dict | None:
    for adj in adjudications or []:
        if adj.get("case_id") and case_id is not None and str(adj.get("case_id")) != str(case_id):
            continue
        if adj.get("path") and str(adj.get("path")) != str(finding.get("path") or ""):
            continue
        if adj.get("line_start") is not None:
            if _int(adj.get("line_start")) != _int(finding.get("line_start")):
                continue
        title = (_tokens(str(finding.get("title") or "")))
        claim = (_tokens(str(finding.get("claim") or "")))
        if adj.get("title_contains"):
            needle = str(adj["title_contains"]).lower()
            if needle not in str(finding.get("title") or "").lower():
                continue
        if adj.get("claim_contains"):
            needle = str(adj["claim_contains"]).lower()
            if needle not in str(finding.get("claim") or "").lower():
                continue
        if adj.get("title_tokens"):
            if not set(adj["title_tokens"]).issubset(title):
                continue
        if adj.get("claim_tokens"):
            if not set(adj["claim_tokens"]).issubset(claim):
                continue
        return adj
    return None


def _issue_match_condition(exp: dict, f: dict) -> bool:
    if str(f.get("path") or "") != str(exp.get("path") or ""):
        return False
    strict = _lines_overlap(exp, f, STRICT_LINE_TOLERANCE)
    near = _lines_overlap(exp, f, ISSUE_LINE_TOLERANCE)
    overlap = _text_overlap(exp, f)
    return (strict or overlap >= ISSUE_TOKEN_OVERLAP
            or (near and overlap >= ISSUE_NEAR_MIN_OVERLAP))


def _matches_any_expectation(expected: list[dict], finding: dict) -> bool:
    return any(_issue_match_condition(e, finding) for e in expected)


def _matching_expected_indices(expected: list[dict], finding: dict) -> list[int]:
    return [i for i, e in enumerate(expected) if _issue_match_condition(e, finding)]


def classify_findings(expected_findings: Iterable[dict],
                      findings: Iterable[dict],
                      adjudications: Iterable[dict] | None = None,
                      case_id: str | None = None) -> list[dict]:
    """Classify every emitted finding without assuming unmatched=false-positive.

    Categories: expected, valid_novel, duplicate, incorrect, unresolved.
    """
    expected = list(expected_findings or [])
    fs = [f for f in (findings or []) if isinstance(f, dict)]
    strict = match_expected_strict(expected, fs)
    issue = match_expected_issue_level(expected, fs)
    per_finding: list[dict] = []
    seen_expected: set[int] = set()
    seen_keys: dict[str, int] = {}
    for idx, f in enumerate(fs):
        key = "{}|{}|{}".format(
            str(f.get("path") or ""),
            _int(f.get("line_start")),
            " ".join(sorted(_tokens(str(f.get("title") or ""))))[:160],
        )
        matched_exps = [i for i, m in enumerate(issue)
                        if m["matched"] and m["finding_index"] == idx]
        if matched_exps:
            if any(e in seen_expected for e in matched_exps):
                category = "duplicate"
                rationale = "duplicate of an already matched expected finding"
            else:
                category = "expected"
                seen_expected.update(matched_exps)
                rationale = f"matches expected finding(s) {matched_exps}"
        elif key in seen_keys:
            category = "duplicate"
            rationale = f"duplicate of emitted finding {seen_keys[key]}"
        elif _matches_any_expectation(expected, f):
            # A differently worded re-emission of an already-matched expected
            # issue is a duplicate, not a new unresolved finding.
            hit_exps = _matching_expected_indices(expected, f)
            if any(e in seen_expected for e in hit_exps):
                category = "duplicate"
                rationale = f"duplicate wording for already matched expected issue(s) {hit_exps}"
            else:
                category = "unresolved"
                rationale = "unmatched; requires adjudication"
        else:
            adj = _adjudication_for(f, adjudications, case_id=case_id)
            if adj is not None:
                status = str(adj.get("status") or "unresolved")
                if status in ("valid_novel", "incorrect", "duplicate"):
                    category = status
                elif status == "expected":
                    category = "expected"
                else:
                    category = "unresolved"
                rationale = adj.get("rationale")
            else:
                category = "unresolved"
                rationale = "unmatched; requires adjudication"
        seen_keys.setdefault(key, idx)
        per_finding.append({
            "finding_index": idx,
            "finding": f,
            "category": category,
            "rationale": rationale,
            "expected_matches_issue": matched_exps,
            "strict_expected": [i for i, m in enumerate(strict)
                                if m["matched"] and m["finding_index"] == idx],
        })
    return per_finding


def score_case(case: dict, findings: Iterable[dict],
               adjudications: Iterable[dict] | None = None, *,
               review_status: str | None = None,
               complete: bool = True) -> dict:
    expected = list(case.get("expected_findings") or [])
    fs = list(findings or [])
    strict = match_expected_strict(expected, fs)
    issue = match_expected_issue_level(expected, fs)
    classes = classify_findings(expected, fs, adjudications,
                                case_id=case.get("id"))
    counts = {c: sum(1 for x in classes if x["category"] == c)
              for c in ("expected", "valid_novel", "duplicate", "incorrect", "unresolved")}
    is_control = len(expected) == 0
    silence = review_status == "silence" and len(fs) == 0
    strict_hits = sum(1 for m in strict if m["matched"])
    issue_hits = sum(1 for m in issue if m["matched"])
    tp = counts["expected"] + counts["valid_novel"]
    denom = tp + counts["incorrect"]
    precision = None if denom == 0 else round(tp / denom, 4)
    return {
        "case_id": case.get("id"),
        "expected_total": len(expected),
        "finding_count": len(fs),
        "completed": bool(complete),
        "review_status": review_status,
        "strict_matches": strict,
        "issue_matches": issue,
        "strict_recall": {"hits": strict_hits, "total": len(expected)},
        "issue_recall": {"hits": issue_hits, "total": len(expected)},
        "strict_recall_rate": round(strict_hits / len(expected), 4) if expected else None,
        "issue_recall_rate": round(issue_hits / len(expected), 4) if expected else None,
        "is_silence_control": is_control,
        "silence_correct": (silence if is_control else None),
        "finding_classes": classes,
        "counts": counts,
        "adjudicated_precision": precision,
    }


def summarize_scores(case_scores: Iterable[dict]) -> dict:
    scores = list(case_scores)
    expected_total = sum(s["expected_total"] for s in scores)
    strict_hits = sum(s["strict_recall"]["hits"] for s in scores)
    issue_hits = sum(s["issue_recall"]["hits"] for s in scores)
    controls = [s for s in scores if s["is_silence_control"]]
    controls_ok = sum(1 for s in controls if s["silence_correct"])
    counts = {c: sum(s["counts"][c] for s in scores)
              for c in ("expected", "valid_novel", "duplicate", "incorrect", "unresolved")}
    tp = counts["expected"] + counts["valid_novel"]
    denom = tp + counts["incorrect"]
    return {
        "cases": len(scores),
        "completed": sum(1 for s in scores if s["completed"]),
        "natural_or_forced_completion_rate": round(
            sum(1 for s in scores if s["completed"]) / len(scores), 4) if scores else None,
        "expected_total": expected_total,
        "strict_recall_hits": strict_hits,
        "strict_recall_rate": round(strict_hits / expected_total, 4) if expected_total else None,
        "issue_recall_hits": issue_hits,
        "issue_recall_rate": round(issue_hits / expected_total, 4) if expected_total else None,
        "adjudicated_precision": None if denom == 0 else round(tp / denom, 4),
        "novel_valid_findings": counts["valid_novel"],
        "duplicate_findings": counts["duplicate"],
        "incorrect_findings": counts["incorrect"],
        "unresolved_findings": counts["unresolved"],
        "silence_controls_total": len(controls),
        "silence_controls_correct": controls_ok,
        "silence_control_accuracy": round(controls_ok / len(controls), 4) if controls else None,
        "category_counts": counts,
    }
