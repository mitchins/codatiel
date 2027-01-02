"""FINAL-01: reserved tools-disabled final disposition.

The finalization turn is a continuation of the same review, not a fresh
ID-only quiz: it receives the original task, the chronological tool-call
history and the actual bounded evidence content collected during
investigation.  Context retention is deterministic and bounded so a review
cannot silently overflow the model context while trying to finalize.
"""

from __future__ import annotations

import json
import os
from typing import Any

DEFAULT_FINAL_CONTEXT_CHARS = 160_000
_MIN_EVIDENCE_SNIPPET_CHARS = 400


def final_context_budget(chars: int | None = None) -> int:
    """Resolve the finalization context budget in characters.

    Callers may pass an explicit value; otherwise
    ``CODATIEL_FINALIZATION_CONTEXT_CHARS`` overrides the documented default.
    """
    if chars is not None:
        return max(512, int(chars))
    raw = os.environ.get("CODATIEL_FINALIZATION_CONTEXT_CHARS")
    try:
        if raw:
            return max(512, int(raw))
    except ValueError:
        pass
    return DEFAULT_FINAL_CONTEXT_CHARS


def _available_ids(tool_evidence: list[dict] | None) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for e in tool_evidence or []:
        eid = e.get("evidence_id") if isinstance(e, dict) else None
        if eid and eid not in seen:
            seen.add(eid)
            ids.append(str(eid))
    return ids


def _evidence_block(entry: dict, *, max_excerpt_chars: int) -> str:
    eid = str(entry.get("evidence_id") or "ev_unspecified")
    path = entry.get("path") or "?"
    revision = entry.get("revision") or entry.get("revision_sha") or "?"
    start = entry.get("line_start")
    end = entry.get("line_end")
    lines = f"{start}-{end}" if end is not None and end != start else str(start)
    tool = entry.get("tool") or "?"
    kind = entry.get("kind") or "evidence"
    excerpt = entry.get("excerpt")
    if excerpt is None:
        excerpt = entry.get("fact")
    if excerpt is None:
        excerpt = json.dumps(entry, sort_keys=True, default=str)
    excerpt = str(excerpt)
    truncated = False
    if len(excerpt) > max_excerpt_chars:
        excerpt = excerpt[:max_excerpt_chars]
        truncated = True
    body = (
        f"### [{eid}] {kind} via {tool} — {path} @ {revision} lines {lines}\n"
        f"{excerpt}"
        + ("\n...[evidence excerpt truncated]" if truncated else "")
    )
    return body


def _history_text(history: list[dict] | None, cap: int) -> tuple[str, int, int]:
    entries = [h for h in (history or []) if isinstance(h, dict)]
    if not entries:
        return "No tool calls were recorded.\n", 0, 0
    lines: list[str] = []
    used = 0
    included = 0
    for i, h in enumerate(entries, 1):
        tool = h.get("tool") or "?"
        args = h.get("args") or {}
        try:
            args_s = json.dumps(args, sort_keys=True, default=str)
        except Exception:
            args_s = str(args)
        summary = h.get("summary") or {}
        eids = summary.get("evidence_ids") if isinstance(summary, dict) else None
        line = f"{i}. {tool}({args_s})"
        if eids:
            line += f" -> evidence {list(eids)}"
        line += "\n"
        if used + len(line) > cap:
            break
        lines.append(line)
        used += len(line)
        included += 1
    if included < len(entries):
        marker = f"...[{len(entries) - included} later tool call(s) omitted for context budget]\n"
        if used + len(marker) <= cap:
            lines.append(marker)
            used += len(marker)
    return "".join(lines), included, len(entries)


def build_final_prompt(
    evidence: list[dict] | None,
    *,
    history: list[dict] | None = None,
    original_task: str = "",
    char_budget: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build a bounded tools-disabled finalization prompt from actual evidence.

    Returns ``(prompt, metadata)``.  ``metadata['retained_ids']`` lists the
    evidence IDs whose content was actually included; final findings may cite
    only these IDs.  Evidence content is ordered chronologically and truncated
    deterministically when the configured character budget is reached.
    """
    budget = final_context_budget(char_budget)
    header = (
        "Investigation budget exhausted. The investigation phase is over and "
        "no tools are available. Provide the final disposition based ONLY on "
        "the investigation history and evidence below. Do not invent evidence, "
        "file contents or new tool results.\n\n"
    )
    footer = (
        "\n\n## Final output required\n"
        "Respond with exactly one JSON object and no other text. A claim "
        "without evidence is not a finding. Cite only evidence IDs listed in "
        "the Retained evidence section. A silence with an empty findings list "
        "is a valid complete review.\n"
        '{"status":"finding"|"silence"|"inconclusive","summary":"...",'
        '"findings":[{"detector":"contracts|authorization|docs_code|'
        'operating_constraints|semantic_twins","title":"...",'
        '"path":"repo-relative path","revision":"base|head",'
        '"line_start":1,"line_end":1,"claim":"what changed and why it matters",'
        '"evidence_ids":["ev_..."]}],"reasons":["..."] if inconclusive}\n'
    )
    fixed = len(header) + len(footer)
    body_budget = max(0, budget - fixed)

    unique: list[dict] = []
    seen_ids: set[str] = set()
    duplicate_count = 0
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        eid = e.get("evidence_id")
        if eid and str(eid) in seen_ids:
            duplicate_count += 1
            continue
        if eid:
            seen_ids.add(str(eid))
        unique.append(e)

    task_text = str(original_task or "")
    task_cap = min(len(task_text), int(body_budget * 0.25))
    task_included = task_text[:task_cap]
    task_truncated = task_cap < len(task_text)
    if task_text:
        task_section = (
            "## Original review task and change bundle\n"
            + task_included
            + ("\n...[original task truncated]" if task_truncated else "")
            + "\n\n"
        )
    else:
        task_section = ""

    remaining_after_task = max(0, body_budget - len(task_section))
    hist_cap = min(max(0, int(remaining_after_task * 0.20)), body_budget)
    history_block, history_included, history_total = _history_text(history, hist_cap)
    history_section = (
        "## Investigation tool-call history (chronological)\n"
        + history_block
        + "\n"
    )
    remaining_after_hist = max(0, remaining_after_task - len(history_section))
    evidence_budget = remaining_after_hist

    evidence_parts: list[str] = []
    retained_ids: list[str] = []
    truncated_ids: list[str] = []
    omitted_ids: list[str] = []
    used = 0
    truncated_any = False
    evidence_heading = ("## Retained investigation evidence (actual tool outputs)\n")
    evidence_remaining = max(0, evidence_budget - len(evidence_heading))
    for entry in unique:
        eid = entry.get("evidence_id")
        header_line = (
            f"### [{eid or 'ev_unspecified'}] "
            f"{entry.get('kind') or 'evidence'} via {entry.get('tool') or '?'} — "
            f"{entry.get('path') or '?'} @ "
            f"{entry.get('revision') or entry.get('revision_sha') or '?'} lines "
            f"{entry.get('line_start')}-{entry.get('line_end')}\n"
        )
        if used + len(header_line) > evidence_remaining:
            if eid:
                omitted_ids.append(str(eid))
            continue
        remaining = evidence_remaining - used
        max_excerpt = max(0, remaining - len(header_line) - 80)
        if max_excerpt < _MIN_EVIDENCE_SNIPPET_CHARS:
            if eid:
                omitted_ids.append(str(eid))
            continue
        raw_excerpt = entry.get("excerpt")
        if raw_excerpt is None:
            raw_excerpt = entry.get("fact")
        if raw_excerpt is None:
            raw_excerpt = json.dumps(entry, sort_keys=True, default=str)
        raw_excerpt = str(raw_excerpt)
        snippet = raw_excerpt[:max_excerpt]
        was_truncated = len(snippet) < len(raw_excerpt)
        block = _evidence_block(entry, max_excerpt_chars=max_excerpt)
        # _evidence_block adds a truncation marker when clipped; keep within budget.
        if len(block) > remaining:
            block = block[:remaining]
        evidence_parts.append(block + "\n")
        used += len(block) + 1
        if eid:
            retained_ids.append(str(eid))
        if was_truncated or len(snippet) < len(raw_excerpt):
            truncated_any = True
            if eid:
                truncated_ids.append(str(eid))
        if was_truncated:
            # Budget is exhausted; later evidence is omitted and recorded.
            idx = unique.index(entry)
            for later in unique[idx + 1:]:
                leid = later.get("evidence_id") if isinstance(later, dict) else None
                if leid:
                    omitted_ids.append(str(leid))
            break

    if evidence_parts:
        evidence_section = evidence_heading + "".join(evidence_parts)
    else:
        evidence_section = evidence_heading + "No tool evidence content could be retained within the context budget.\n"

    prompt = header + task_section + history_section + evidence_section + footer
    budget_insufficient = len(prompt) > budget
    if budget_insufficient:
        # Never truncate the required schema/instructions; instead keep only the
        # fixed header/footer and explicitly mark the budget insufficient.
        prompt = header + footer
    meta = {
        "context_budget_chars": budget,
        "prompt_chars": len(prompt),
        "original_task_chars": len(task_text),
        "original_task_included_chars": len(task_included),
        "original_task_truncated": task_truncated,
        "history_calls_total": history_total,
        "history_calls_included": history_included,
        "evidence_total": len(unique),
        "evidence_retained": len(retained_ids),
        "duplicate_evidence_skipped": duplicate_count,
        "retained_ids": retained_ids,
        "truncated_evidence_ids": list(dict.fromkeys(truncated_ids)),
        "omitted_evidence_ids": list(dict.fromkeys(omitted_ids)),
        "truncated": bool(task_truncated or truncated_any or omitted_ids
                          or history_included < history_total),
        "budget_insufficient": budget_insufficient,
    }
    return prompt, meta


def final_prompt(avail: list[str], **kwargs: Any) -> str:
    """Backward-compatible helper when only legacy evidence IDs are available.

    Service paths use :func:`build_final_prompt` with actual evidence content.
    """
    if kwargs:
        prompt, _ = build_final_prompt(**kwargs)
        return prompt
    return build_final_prompt(
        [{"evidence_id": str(eid), "kind": "id_only", "tool": "unknown",
          "path": "?", "excerpt": "(legacy finalization supplied IDs only)"}
         for eid in (avail or [])],
    )[0]


def validate_final(f_parsed: dict, avail: list[str]) -> tuple[bool, str]:
    status = f_parsed.get("status") if isinstance(f_parsed, dict) else None
    if status not in ("finding", "silence", "inconclusive"):
        return False, "invalid_status"
    if status == "finding":
        if not isinstance(f_parsed.get("findings"), list) or not f_parsed.get("findings"):
            return False, "empty_findings"
        allowed = set(avail or [])
        for ff in f_parsed.get("findings", []) or []:
            if not isinstance(ff, dict):
                return False, "invalid_finding"
            cited = ff.get("evidence_ids")
            if not isinstance(cited, list) or not cited:
                return False, "missing_evidence"
            for eid in cited:
                if str(eid) not in allowed:
                    return False, "missing_evidence"
    return True, str(status)
