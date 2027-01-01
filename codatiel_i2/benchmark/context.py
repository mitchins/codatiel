"""Deterministic focused-context construction for the focused review track.

No historical finding labels, expected-defect locations or benchmark answers
are consulted.  Selection is driven only by BASE..HEAD diff structure:
expanded diff hunks, changed-file source context, directly referenced local
dependencies, changed/applicable tests and changed/referenced documentation.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path
from typing import Any, Iterable

DEFAULT_FOCUSED_BUDGET_CHARS = 120_000
_MAX_SMALL_FILE_LINES = 220
_MAX_SMALL_FILE_CHARS = 16_000
_MAX_DEP_CHARS = 18_000
_MAX_TEST_CHARS = 24_000
_MAX_DOC_CHARS = 20_000


def _git(repo: Path, *args: str, text: bool = True) -> str | bytes:
    proc = subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=text, check=False)
    if proc.returncode != 0:
        return "" if text else b""
    return proc.stdout


def _show(repo: Path, rev: str, path: str) -> str | None:
    proc = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{path}"],
                          capture_output=True, check=False)
    if proc.returncode != 0:
        return None
    data = proc.stdout
    if b"\x00" in data[:4096]:
        return None
    return data.decode("utf-8", "replace")


def _numbered(text: str, start_line: int = 1) -> str:
    return "\n".join(f"{i + start_line:5d} {line}"
                     for i, line in enumerate(text.splitlines()))


def _changed_files(repo: Path, base: str, head: str) -> list[str]:
    out = _git(repo, "diff", "--name-only", base, head)
    return [line for line in str(out).splitlines() if line.strip()]


def _file_diff(repo: Path, base: str, head: str, path: str,
               context: int = 25) -> str:
    return str(_git(repo, "diff", "--no-color", f"--unified={context}",
                    base, head, "--", path))


def _hunk_ranges(diff_text: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for m in re.finditer(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", diff_text, re.M):
        start = int(m.group(1))
        count = int(m.group(2) or 1)
        ranges.append((start, max(start, start + count - 1)))
    return ranges


def _is_test(path: str) -> bool:
    lower = path.lower()
    parts = lower.split("/")
    return ("test" in parts or "tests" in parts or any(
        part.endswith((".test.js", ".spec.js", ".test.ts", ".spec.ts"))
        for part in parts) or Path(path).name.startswith("test_"))


def _is_doc(path: str) -> bool:
    lower = path.lower()
    return (lower.endswith((".md", ".mdx", ".rst", ".txt")) or "docs/" in lower
            or Path(path).name.upper().startswith("README"))


def _is_contract_doc(path: str) -> bool:
    lower = path.lower()
    return (_is_doc(path) and any(k in lower for k in (
        "contract", "qualification", "runbook", "readme", "spec", "policy",
        "schema", "docs/", "migration")))


def _python_import_candidates(text: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(r"^\s*from\s+(\.+)?([A-Za-z_][\w.]*)\s+import\b", text, re.M):
        dots = len(m.group(1) or "")
        mod = m.group(2).replace(".", "/")
        if dots:
            prefix = "../" * max(0, dots - 1)
            out.append(f"{prefix}{mod}.py")
        else:
            out.append(f"{mod}.py")
    for m in re.finditer(r"^\s*import\s+([A-Za-z_][\w.]*)", text, re.M):
        out.append(m.group(1).replace(".", "/") + ".py")
    return out


def _js_import_candidates(text: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(r"""(?:from\s+|require\s*\(\s*)["'](\.{1,2}/[^"']+)["']""", text):
        spec = m.group(1)
        out.append(spec)
    return out


def _php_use_candidates(text: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(r"^\s*use\s+App\\([A-Za-z0-9_\\]+)", text, re.M):
        base = m.group(1)
        stem = base.rsplit("\\", 1)[-1]
        out.append("app/" + base.replace("\\", "/") + ".php")
        if stem:
            out.append("app/" + base.replace("\\", "/") + f"/{stem}.php")
    return out


def _resolve_dependency(repo: Path, head: str, source_path: str,
                       spec: str) -> str | None:
    spec = spec.strip()
    if not spec or spec.startswith("/"):
        return None
    source_dir = Path(source_path).parent
    candidates: list[str] = []
    if spec.startswith("."):
        candidates.append(str((source_dir / spec).as_posix()))
    else:
        candidates.append(spec)
    base = candidates[0]
    base = str(Path(base))
    expanded: list[str] = []
    if base.endswith((".py", ".php", ".js", ".ts", ".jsx", ".tsx", ".vue", ".mjs", ".cjs")):
        expanded.append(base)
    else:
        for suffix in (".py", ".php", ".js", ".ts", ".jsx", ".tsx", ".vue", ".mjs", ".cjs",
                       "/index.js", "/index.ts", "/__init__.py"):
            expanded.append(base + suffix)
    for cand in expanded:
        norm = str(Path(cand))
        while norm.startswith("./"):
            norm = norm[2:]
        while "/../" in norm:
            norm = re.sub(r"[^/]+/\.\./", "", norm, count=1)
        if norm.startswith("../"):
            continue
        if _show(repo, head, norm) is not None:
            return norm
    return None


def _surface_and_contexts(repo: Path, head: str, path: str,
                          diff_text: str) -> list[dict[str, Any]]:
    text = _show(repo, head, path)
    if text is None:
        return []
    lines = text.splitlines()
    entries: list[dict[str, Any]] = []
    if len(lines) <= _MAX_SMALL_FILE_LINES and len(text) <= _MAX_SMALL_FILE_CHARS:
        entries.append({"kind": "source_full" if not _is_test(path) and not _is_doc(path)
                        else ("test_full" if _is_test(path) else "doc_full"),
                        "path": path, "line_start": 1, "line_end": len(lines),
                        "text": text})
        return entries
    # Large file: surface imports/top-level definitions plus hunk windows.
    surface_n = min(80, len(lines))
    entries.append({"kind": "source_surface", "path": path, "line_start": 1,
                    "line_end": surface_n,
                    "text": "\n".join(lines[:surface_n])})
    windows: list[tuple[int, int]] = []
    for hs, he in _hunk_ranges(diff_text):
        ws = max(1, hs - 45)
        we = min(len(lines), he + 45)
        if windows and ws <= windows[-1][1] + 5:
            windows[-1] = (windows[-1][0], max(windows[-1][1], we))
        else:
            windows.append((ws, we))
    for ws, we in windows:
        entries.append({"kind": "source_context", "path": path,
                        "line_start": ws, "line_end": we,
                        "text": "\n".join(lines[ws - 1:we])})
    return entries


def build_focused_context(repo_root: Path | str, base_sha: str, head_sha: str,
                          *, budget_chars: int = DEFAULT_FOCUSED_BUDGET_CHARS,
                          diff_context_lines: int = 25) -> dict[str, Any]:
    """Deterministically assemble focused review evidence within a char budget."""
    repo = Path(repo_root)
    budget = max(4000, int(budget_chars))
    files = _changed_files(repo, base_sha, head_sha)
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int | None, int | None]] = set()

    def add(kind: str, path: str, text: str, *, line_start: int | None = None,
            line_end: int | None = None, priority: int = 5,
            max_chars: int | None = None, allow_truncate: bool = False) -> None:
        if not text:
            return
        if max_chars is not None and len(text) > max_chars:
            text = text[:max_chars] + "\n...[truncated for focused context budget]"
        key = (kind, path, line_start, line_end)
        if key in seen:
            return
        seen.add(key)
        entries.append({"kind": kind, "path": path, "line_start": line_start,
                        "line_end": line_end, "text": text,
                        "priority": priority, "allow_truncate": allow_truncate})

    changed_sources: list[str] = []
    changed_tests: list[str] = []
    changed_docs: list[str] = []
    diff_by_path: dict[str, str] = {}
    for path in files:
        diff_text = _file_diff(repo, base_sha, head_sha, path,
                               context=diff_context_lines)
        diff_by_path[path] = diff_text
        if _is_test(path):
            changed_tests.append(path)
        elif _is_doc(path):
            changed_docs.append(path)
        else:
            changed_sources.append(path)
        # Actual diff first; one entry per hunk gives precise coverage metadata.
        ranges = _hunk_ranges(diff_text)
        if ranges:
            add("diff", path, diff_text, line_start=ranges[0][0],
                line_end=ranges[0][1], priority=1,
                max_chars=max(2000, budget // 3), allow_truncate=True)
            if entries:
                entries[-1]["coverage_ranges"] = ranges
        else:
            add("diff", path, diff_text, priority=4, max_chars=4000,
                allow_truncate=True)

    # Source context for changed non-doc/non-test files.
    for path in changed_sources:
        for ent in _surface_and_contexts(repo, head_sha, path, diff_by_path.get(path, "")):
            add(ent["kind"], path, ent["text"], line_start=ent.get("line_start"),
                line_end=ent.get("line_end"), priority=2 if ent["kind"] == "source_context" else 3)

    # Changed tests and docs/contracts (full when reasonably small).
    for path in changed_tests:
        text = _show(repo, head_sha, path)
        if text is not None:
            add("test_changed", path, text, line_start=1,
                line_end=len(text.splitlines()), priority=2, max_chars=_MAX_TEST_CHARS,
                allow_truncate=True)
    for path in changed_docs:
        text = _show(repo, head_sha, path)
        if text is not None:
            add("contract_changed", path, text, line_start=1,
                line_end=len(text.splitlines()), priority=3, max_chars=_MAX_DOC_CHARS,
                allow_truncate=True)

    # Direct dependencies referenced from changed source files.
    for path in changed_sources:
        text = _show(repo, head_sha, path) or ""
        specs = _python_import_candidates(text) + _js_import_candidates(text) + _php_use_candidates(text)
        added_deps = 0
        for spec in specs:
            dep = _resolve_dependency(repo, head_sha, path, spec)
            if not dep or dep in files:
                continue
            dep_text = _show(repo, head_sha, dep)
            if dep_text is None:
                continue
            add("dependency", dep, dep_text, line_start=1,
                line_end=len(dep_text.splitlines()), priority=4,
                max_chars=_MAX_DEP_CHARS, allow_truncate=True)
            added_deps += 1
            if added_deps >= 4:
                break

    # Applicable tests not changed in the PR: find tests mentioning changed basenames.
    existing_tests: list[str] = []
    for path in changed_sources:
        basename = Path(path).stem if len(Path(path).stem) >= 3 else Path(path).name
        out = str(_git(repo, "grep", "-l", "-F", basename, head_sha, "--",
                       "tests", "*test*") or "")
        for line in out.splitlines():
            p = line.split(":", 1)[1] if ":" in line else line
            if p in files or p in existing_tests:
                continue
            if _is_test(p) and len(existing_tests) < 3:
                existing_tests.append(p)
    for path in existing_tests:
        text = _show(repo, head_sha, path)
        if text is not None:
            add("test_applicable", path, text, line_start=1,
                line_end=len(text.splitlines()), priority=5,
                max_chars=_MAX_TEST_CHARS, allow_truncate=True)

    # Referenced contract/docs not changed in the PR.
    referenced_docs: list[str] = []
    for path in changed_sources:
        basename = Path(path).stem if len(Path(path).stem) >= 3 else Path(path).name
        out = str(_git(repo, "grep", "-l", "-F", basename, head_sha, "--",
                       "docs", "README*") or "")
        for line in out.splitlines():
            p = line.split(":", 1)[1] if ":" in line else line
            if p in files or p in referenced_docs or not _is_contract_doc(p):
                continue
            if len(referenced_docs) < 2:
                referenced_docs.append(p)
    for path in referenced_docs:
        text = _show(repo, head_sha, path)
        if text is not None:
            add("contract_referenced", path, text, line_start=1,
                line_end=len(text.splitlines()), priority=6,
                max_chars=_MAX_DOC_CHARS, allow_truncate=True)

    # Greedy deterministic inclusion by priority then path/line.
    entries.sort(key=lambda e: (e["priority"], e["path"], e.get("line_start") or 0))
    header = (
        "FOCUSED REVIEW EVIDENCE PACK (deterministic context selection)\n"
        f"BASE {base_sha}\nHEAD {head_sha}\n"
        f"Changed files: {len(files)}\n"
        "Sections contain the actual diff, changed file context, directly referenced "
        "local dependencies, changed/applicable tests and changed/referenced docs.\n"
    )
    used = len(header)
    included: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for ent in entries:
        heading = (f"\n===== {ent['kind'].upper()} {ent['path']}"
                   + (f" lines {ent.get('line_start')}-{ent.get('line_end')}"
                      if ent.get("line_start") else "")
                   + " =====\n")
        body = ent["text"]
        block = heading + body + "\n"
        if used + len(block) > budget:
            remaining = budget - used
            if ent.get("allow_truncate") and remaining > len(heading) + 500:
                body = body[:remaining - len(heading) - 2] + "…"
                block = heading + body + "\n"
            else:
                skipped.append({"kind": ent["kind"], "path": ent["path"],
                                "line_start": ent.get("line_start"),
                                "line_end": ent.get("line_end")})
                continue
        inc_meta = {"kind": ent["kind"], "path": ent["path"],
                    "line_start": ent.get("line_start"),
                    "line_end": ent.get("line_end"), "chars": len(block),
                    "sha256": hashlib.sha256(body.encode()).hexdigest()}
        if ent.get("coverage_ranges"):
            inc_meta["coverage_ranges"] = ent["coverage_ranges"]
        included.append(inc_meta)
        used += len(block)
    # Reconstruct in deterministic included order.
    parts = [header]
    for ent in entries:
        meta = next((m for m in included if m["kind"] == ent["kind"]
                     and m["path"] == ent["path"]
                     and m["line_start"] == ent.get("line_start")
                     and m["line_end"] == ent.get("line_end")), None)
        if meta is None:
            continue
        heading = (f"\n===== {ent['kind'].upper()} {ent['path']}"
                   + (f" lines {ent.get('line_start')}-{ent.get('line_end')}"
                      if ent.get("line_start") else "")
                   + " =====\n")
        # Recover truncated body length from included chars.
        budget_for_body = meta["chars"] - len(heading) - 1
        body = ent["text"]
        if len(body) > budget_for_body:
            body = body[:max(0, budget_for_body)]
        parts.append(heading + body + "\n")
    text = "".join(parts)
    if len(text) > budget:
        text = text[:budget]
    return {
        "schema_version": "codatiel_i2.focused_context.v1",
        "base_sha": base_sha,
        "head_sha": head_sha,
        "changed_files": files,
        "text": text,
        "chars": len(text),
        "budget_chars": budget,
        "included": included,
        "skipped": skipped,
        "truncated": bool(skipped),
    }


def expected_location_coverage(bundle: dict[str, Any],
                               expected_findings: Iterable[dict],
                               *, tolerance: int = 5) -> list[dict[str, Any]]:
    """Check whether focused-context sections cover expected path/line ranges."""
    included = bundle.get("included") or []
    out: list[dict[str, Any]] = []
    for exp in expected_findings or []:
        path = str(exp.get("path") or "")
        try:
            es = int(exp.get("line_start"))
            ee = int(exp.get("line_end") or es)
        except Exception:
            out.append({"expected_title": exp.get("title"), "covered": False})
            continue
        covered = False
        for item in included:
            if item.get("path") != path:
                continue
            ls = item.get("line_start")
            le = item.get("line_end") or ls
            if ls is None:
                continue
            ranges = item.get("coverage_ranges") or [(ls, le)]
            for a, b in ranges:
                if not (int(b) < es - tolerance or int(a) > ee + tolerance):
                    covered = True
                    break
            if covered:
                break
        out.append({"expected_title": exp.get("title"), "expected_path": path,
                    "line_start": es, "line_end": ee, "covered": covered})
    return out
