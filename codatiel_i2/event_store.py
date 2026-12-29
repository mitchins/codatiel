"""Event-driven incremental review state: SQLite-backed per-env store.

One file per environment (TEST / DEV have separate files, separate
ledgers). WAL mode, explicit transactions, fail-closed StoreError.

Tables:
  meta         schema_version, enabled_at (grandfather watermark),
               pipeline mode at enable time
  deliveries   one row per GitHub delivery ID: replay detection. A repeat
               delivery returns the stored decision and NEVER re-runs
               inference, including across worker restarts.
  checkpoints  one row per (repo, pr): the persistent per-PR review
               checkpoint. Keyed on content (SHAs, diff fingerprints),
               never on updated_at.
  spend        env spend ledger: settled USD, outstanding reservations,
               unknown-spend holds.

Concurrency: claim_for_review() performs check-and-set inside one
BEGIN IMMEDIATE transaction, so two workers racing on one PR serialize:
exactly one wins in_progress, the other queues.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "codatiel_i2.eventstore.v1"

_BEGIN = "BEGIN IMMEDIATE;"
_COMMIT = "COMMIT;"
_ROLLBACK = "ROLLBACK;"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    received_ts REAL NOT NULL,
    event_type TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    repo TEXT NOT NULL DEFAULT '',
    pr INTEGER NOT NULL DEFAULT 0,
    head_sha TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    cost_usd REAL,
    detail TEXT NOT NULL DEFAULT '{}',
    finished_ts REAL
);
CREATE TABLE IF NOT EXISTS checkpoints (
    repo TEXT NOT NULL,
    pr INTEGER NOT NULL,
    head_branch TEXT NOT NULL DEFAULT '',
    pr_created_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    baseline_head TEXT NOT NULL DEFAULT '',
    last_reviewed_head TEXT NOT NULL DEFAULT '',
    last_reviewed_base TEXT NOT NULL DEFAULT '',
    reviewed_diff_sha TEXT NOT NULL DEFAULT '',
    reviewed_files INTEGER NOT NULL DEFAULT 0,
    terra_findings INTEGER NOT NULL DEFAULT 0,
    luna_added INTEGER NOT NULL DEFAULT 0,
    last_cost_usd REAL,
    cost_unknown INTEGER NOT NULL DEFAULT 0,
    last_run_dir TEXT NOT NULL DEFAULT '',
    last_result TEXT NOT NULL DEFAULT '',
    queued_head TEXT NOT NULL DEFAULT '',
    queued_base TEXT NOT NULL DEFAULT '',
    in_progress_head TEXT NOT NULL DEFAULT '',
    in_progress_base TEXT NOT NULL DEFAULT '',
    in_progress_run TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    updated_ts REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, pr)
);
CREATE TABLE IF NOT EXISTS spend (
    key TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS reservations (
    holder TEXT PRIMARY KEY,
    repo TEXT NOT NULL DEFAULT '',
    pr INTEGER NOT NULL DEFAULT 0,
    head_sha TEXT NOT NULL DEFAULT '',
    delivery_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    run_dir TEXT NOT NULL DEFAULT '',
    amount_usd REAL NOT NULL DEFAULT 0,
    proven_usd REAL,
    held_unknown_usd REAL,
    state TEXT NOT NULL DEFAULT 'open',
    created_ts REAL NOT NULL DEFAULT 0,
    closed_ts REAL
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    pr INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    head_sha TEXT NOT NULL DEFAULT '',
    diff_sha TEXT NOT NULL DEFAULT '',
    files INTEGER NOT NULL DEFAULT 0,
    pipeline TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    terra_findings INTEGER NOT NULL DEFAULT 0,
    luna_added INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    cost_unknown INTEGER NOT NULL DEFAULT 0,
    run_dir TEXT NOT NULL DEFAULT '',
    finished_ts REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_reviews_repo_pr ON reviews(repo, pr);
CREATE INDEX IF NOT EXISTS idx_deliveries_repo_pr_head
    ON deliveries(repo, pr, head_sha);
CREATE TABLE IF NOT EXISTS publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    pr INTEGER NOT NULL,
    head_sha TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    comment_id TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL DEFAULT 0,
    UNIQUE(repo, pr, head_sha, run_id)
);
CREATE TABLE IF NOT EXISTS finding_deliveries (
    repo TEXT NOT NULL,
    pr INTEGER NOT NULL,
    finding_hash TEXT NOT NULL,
    channel TEXT NOT NULL,
    head_sha TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    created_ts REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, pr, finding_hash, channel)
);
"""


class StoreError(RuntimeError):
    """Any persistence problem: caller must refuse/stop, never default."""


_DELIVERY_KEYS = ("delivery_id", "received_ts", "event_type", "action",
                  "repo", "pr", "head_sha", "decision", "reason",
                  "cost_usd", "detail")

_DELIVERY_COLS = ("SELECT delivery_id, received_ts, event_type,"
                  " action, repo, pr, head_sha, decision, reason,"
                  " cost_usd, detail")


def _delivery_row(row: Any) -> dict | None:
    """Delivery row tuple to dict; None stays None."""
    if not row:
        return None
    return dict(zip(_DELIVERY_KEYS, row))


def _delivery_select(cx: Any, where: str, params: tuple,
                     err: str) -> dict | None:
    """One delivery row by filter; None when absent. Raises StoreError."""
    try:
        row = cx.execute(_DELIVERY_COLS + " FROM deliveries WHERE "
                         + where, params).fetchone()
    except Exception as exc:
        raise StoreError(f"{err}: {exc}")
    return _delivery_row(row)


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.cx = sqlite3.connect(str(self.path), timeout=30.0,
                                      isolation_level=None)
            self.cx.execute("PRAGMA journal_mode=WAL;")
            self.cx.execute("PRAGMA foreign_keys=ON;")
            self.cx.executescript(SCHEMA_SQL)
            try:
                self.cx.execute("ALTER TABLE deliveries "
                                "ADD COLUMN finished_ts REAL")
            except Exception as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        except Exception as exc:
            raise StoreError(f"cannot open event store {self.path}: "
                             f"{type(exc).__name__}: {exc}")
        try:
            got = self.meta_get("schema_version")
            if got is None:
                self.meta_set("schema_version", SCHEMA_VERSION)
            elif got != SCHEMA_VERSION:
                raise StoreError(
                    f"schema mismatch at {self.path}: have {got!r}, "
                    f"need {SCHEMA_VERSION!r}; refusing to run")
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(f"unreadable event store {self.path}: "
                             f"{type(exc).__name__}: {exc}")
        for key in ("settled_usd", "reserved_usd", "unknown_holds"):
            if self.spend_get(key) is None:
                self.spend_set(key, 0.0)

    def close(self) -> None:
        try:
            self.cx.close()
        except Exception:
            pass

    # -- meta -----------------------------------------------------------
    def meta_get(self, key: str) -> str | None:
        try:
            row = self.cx.execute(
                "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        except Exception as exc:
            raise StoreError(f"meta read failed: {exc}")
        return row[0] if row else None

    def meta_set(self, key: str, value: str) -> None:
        try:
            self.cx.execute(_BEGIN)
            self.cx.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"meta write failed: {exc}")

    def require_enabled(self) -> str:
        at = self.meta_get("enabled_at")
        if not at:
            raise StoreError("event pipeline not enabled: run "
                             "`events enable` first (grandfathers open PRs)")
        return at

    # -- deliveries (replay detection) ----------------------------------
    def delivery_get(self, delivery_id: str) -> dict | None:
        return _delivery_select(
            self.cx, "delivery_id=?", (delivery_id,),
            "delivery read failed")

    def delivery_get_completed(self, repo: str, pr: int,
                               head_sha: str) -> dict | None:
        """Latest completed delivery for (repo, PR, head), if any.

        Supports acknowledgement repair when the completed outcome
        lives under a different delivery ID than the gated event.
        ``head_sha`` may be a short prefix: history entries render
        short SHAs, and hex prefixes are effectively unique.
        Replay-wrapped completions count: delivery_mark_replay keeps
        the original decision and detail (run_id) on the row.
        """
        return _delivery_select(
            self.cx, "repo=? AND pr=? AND head_sha LIKE ?"
            " AND (decision='completed' OR (decision='skipped:replay'"
            " AND json_extract(detail, '$.original_decision')"
            "='completed')) ORDER BY rowid DESC LIMIT 1",
            (repo, int(pr), head_sha + "%"),
            "completed delivery read failed")

    def delivery_record(self, *, delivery_id: str, event_type: str,
                        action: str, repo: str, pr: int, head_sha: str,
                        decision: str, reason: str,
                        cost_usd: float | None,
                        detail: dict | None = None,
                        now: float | None = None) -> dict:
        """Insert-or-keep: the first decision for a delivery ID is final.

        Returns the stored row. A concurrent duplicate insert loses the
        race and the winner's row is returned, so replays always observe
        the original decision.
        """
        ts = time.time() if now is None else now
        blob = json.dumps(detail or {}, sort_keys=True)
        try:
            self.cx.execute(_BEGIN)
            self.cx.execute(
                "INSERT INTO deliveries(delivery_id, received_ts,"
                " event_type, action, repo, pr, head_sha, decision,"
                " reason, cost_usd, detail, finished_ts)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(delivery_id) DO NOTHING",
                (delivery_id, ts, event_type, action, repo, pr, head_sha,
                 decision, reason, cost_usd, blob,
                 ts if decision != "in_progress" else None))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"delivery record failed: {exc}")
        row = self.delivery_get(delivery_id)
        if row is None:
            raise StoreError("delivery record vanished after insert")
        return row

    def delivery_update_decision(self, delivery_id: str, decision: str,
                                 reason: str,
                                 cost_usd: float | None,
                                 now: float | None = None,
                                 detail: dict | None = None) -> None:
        """Narrow the in-progress placeholder to its final decision.

        Only the original claimant's placeholder may be narrowed: rows
        already holding a terminal decision are never overwritten.
        Stamps finished_ts so spend is attributed to the day it was
        incurred, not the day the delivery arrived.

        When `detail` is given it is merged into the existing JSON
        detail (stored detail wins on conflict for original_* keys).
        """
        ts = time.time() if now is None else now
        try:
            self.cx.execute(_BEGIN)
            if detail is not None:
                cur = self.cx.execute(
                    "SELECT detail FROM deliveries WHERE delivery_id=?",
                    (delivery_id,)).fetchone()
                try:
                    existing = json.loads((cur[0] if cur else None) or "{}")
                except Exception:
                    existing = {}
                # Preserve original_* if already present
                merged = dict(existing)
                for k, v in (detail or {}).items():
                    if k not in merged or not k.startswith("original_"):
                        merged[k] = v
                self.cx.execute(
                    "UPDATE deliveries SET decision=?, reason=?, cost_usd=?,"
                    " finished_ts=?, detail=? "
                    "WHERE delivery_id=? AND decision='in_progress'",
                    (decision, reason, cost_usd, ts,
                     json.dumps(merged, sort_keys=True), delivery_id))
            else:
                self.cx.execute(
                    "UPDATE deliveries SET decision=?, reason=?, cost_usd=?,"
                    " finished_ts=? "
                    "WHERE delivery_id=? AND decision='in_progress'",
                    (decision, reason, cost_usd, ts, delivery_id))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"delivery update failed: {exc}")

    def delivery_update_detail(self, delivery_id: str,
                               detail_patch: dict) -> None:
        """Merge detail_patch into delivery detail (best-effort)."""
        if not detail_patch:
            return
        try:
            self.cx.execute(_BEGIN)
            cur = self.cx.execute(
                "SELECT detail FROM deliveries WHERE delivery_id=?",
                (delivery_id,)).fetchone()
            try:
                existing = json.loads((cur[0] if cur else None) or "{}")
            except Exception:
                existing = {}
            merged = dict(existing)
            merged.update(detail_patch)
            self.cx.execute(
                "UPDATE deliveries SET detail=? WHERE delivery_id=?",
                (json.dumps(merged, sort_keys=True), delivery_id))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"delivery detail update failed: {exc}")

    # -- checkpoints ------------------------------------------------------
    def delivery_mark_replay(self, delivery_id: str,
                               original: dict) -> dict:
        """Record a duplicate delivery without any new work.

        The row keeps the original outcome in its reason; the decision
        becomes skipped:replay so dashboards count blocked replays. A
        repeat replay returns the row unchanged (no reason chaining).
        Rows already reclaimed to in_progress (an active claim or
        re-drive) are never overwritten: the current row is returned
        unchanged so a late duplicate cannot roll back live work.
        The original cost is preserved on the row (never zeroed): for
        superseded runs the delivery row is the sole spend record, and
        zeroing it would erase settled money from the daily ledger.
        """
        if original.get("decision") == "skipped:replay":
            row = self.delivery_get(delivery_id)
            if row is None:
                raise StoreError("delivery vanished")
            return row
        try:
            detail = json.loads(original.get("detail") or "{}")
        except Exception:
            detail = {}
        detail["original_decision"] = original.get("decision")
        detail["original_reason"] = original.get("reason")
        try:
            self.cx.execute(_BEGIN)
            self.cx.execute(
                "UPDATE deliveries SET decision='skipped:replay',"
                " reason=?, detail=? WHERE delivery_id=?"
                " AND decision<>'in_progress'",
                (f"duplicate delivery; original decision "
                 f"{original.get('decision')}: "
                 f"{original.get('reason') or ''}"[:500],
                 json.dumps(detail, sort_keys=True), delivery_id))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"replay mark failed: {exc}")
        row = self.delivery_get(delivery_id)
        if row is None:
            raise StoreError("delivery vanished after replay mark")
        return row

    def delivery_reopen_draft(self, delivery_id: str,
                              now: float | None = None) -> dict:
        """Reclaim a zero-cost draft or permission deferral after eligibility
        returns. Unwrap replays atomically. An empty result lost the race.
        """
        ts = time.time() if now is None else now
        try:
            self.cx.execute(_BEGIN)
            updated = self.cx.execute(
                "UPDATE deliveries SET decision='in_progress',"
                " reason='Eligibility restored', cost_usd=NULL, received_ts=?"
                " WHERE delivery_id=? AND COALESCE(cost_usd,0)=0 AND"
                " (CASE WHEN decision='skipped:replay' THEN"
                " json_extract(detail,'$.original_decision') ELSE decision END)"
                " IN ('skipped:draft','skipped:paused','skipped:not-allowlisted','skipped:unverified')",
                (ts, delivery_id))
            self.cx.execute(_COMMIT)
            if not updated.rowcount:
                return {}
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"delivery reopen failed: {exc}")
        row = self.delivery_get(delivery_id)
        if row is None:
            raise StoreError("delivery vanished after reopen")
        return row

    def delivery_reopen_budget(self, delivery_id: str, *,
                               attempt: int, max_attempts: int,
                               now: float | None = None
                               ) -> tuple[dict, bool]:
        """Supersede a pure budget refusal for a bounded retry re-drive.

        Narrow escape from replay protection, mirroring
        delivery_reopen_draft: only a terminal skipped:ceiling decision
        (or a skipped:replay wrapper preserving it as the original
        decision — verified by the caller) may be reclaimed to
        in_progress. Every other decision is left untouched.

        Returns (row, won): won is True only when THIS call's UPDATE
        matched exactly one row — i.e. this caller won the atomic
        compare-and-set. A concurrent loser gets won=False with the
        row untouched (still in_progress under the winner) and must
        fall back to replay, never process the delivery as new work.

        Boundedness is enforced compare-and-set in SQL: the row is only
        reclaimed when its recorded budget_retry_attempts equals
        attempt-1 and attempt does not exceed max_attempts, so a lost
        race or a double drive can never silently widen the retry
        budget. The attempt counter, the original refusal decision and
        its reason are preserved in detail (stored original_* and
        budget_retry_from_* keys win on conflict).
        """
        ts = time.time() if now is None else now
        try:
            self.cx.execute(_BEGIN)
            cur = self.cx.execute(
                "SELECT detail FROM deliveries WHERE delivery_id=?",
                (delivery_id,)).fetchone()
            try:
                existing = json.loads((cur[0] if cur else None) or "{}")
            except Exception:
                existing = {}
            merged = dict(existing)
            merged["budget_retry_attempts"] = int(attempt)
            merged.setdefault("budget_retry_from_decision",
                              existing.get("original_decision")
                              or "skipped:ceiling")
            merged.setdefault("budget_retry_from_reason",
                              existing.get("original_reason")
                              or existing.get("reason") or "")
            cursor = self.cx.execute(
                "UPDATE deliveries SET decision='in_progress',"
                " reason=?, cost_usd=NULL, received_ts=?, detail=?"
                " WHERE delivery_id=? AND (decision='skipped:ceiling'"
                " OR decision='skipped:replay')"
                " AND coalesce(json_extract(detail,"
                " '$.budget_retry_attempts'), 0) = ?"
                " AND ? <= ?",
                (f"budget retry re-claimed from ceiling refusal "
                 f"(attempt {int(attempt)} of {int(max_attempts)}); "
                 f"spend caps re-checked before any inference",
                 ts, json.dumps(merged, sort_keys=True), delivery_id,
                 int(attempt) - 1, int(attempt), int(max_attempts)))
            won = cursor.rowcount == 1
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"budget retry reopen failed: {exc}")
        row = self.delivery_get(delivery_id)
        if row is None:
            raise StoreError("delivery vanished after budget reopen")
        return row, won

    def checkpoint_get(self, repo: str, pr: int) -> dict | None:
        try:
            row = self.cx.execute(
                "SELECT repo, pr, head_branch, pr_created_at, status,"
                " baseline_head, last_reviewed_head, last_reviewed_base,"
                " reviewed_diff_sha, reviewed_files, terra_findings,"
                " luna_added, last_cost_usd, cost_unknown, last_run_dir,"
                " last_result, queued_head, queued_base, in_progress_head,"
                " in_progress_base, in_progress_run, note, updated_ts"
                " FROM checkpoints WHERE repo=? AND pr=?",
                (repo, pr)).fetchone()
        except Exception as exc:
            raise StoreError(f"checkpoint read failed: {exc}")
        if not row:
            return None
        keys = ("repo", "pr", "head_branch", "pr_created_at", "status",
                "baseline_head", "last_reviewed_head",
                "last_reviewed_base", "reviewed_diff_sha",
                "reviewed_files", "terra_findings", "luna_added",
                "last_cost_usd", "cost_unknown", "last_run_dir",
                "last_result", "queued_head", "queued_base",
                "in_progress_head", "in_progress_base", "in_progress_run",
                "note", "updated_ts")
        return dict(zip(keys, row))

    def checkpoint_upsert(self, row: dict, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        cols = ("repo", "pr", "head_branch", "pr_created_at", "status",
                "baseline_head", "last_reviewed_head",
                "last_reviewed_base", "reviewed_diff_sha",
                "reviewed_files", "terra_findings", "luna_added",
                "last_cost_usd", "cost_unknown", "last_run_dir",
                "last_result", "queued_head", "queued_base",
                "in_progress_head", "in_progress_base",
                "in_progress_run", "note")
        vals = [row.get(c, "") for c in cols]
        try:
            self.cx.execute(_BEGIN)
            self.cx.execute(
                "INSERT INTO checkpoints(" + ",".join(cols) +
                ", updated_ts) VALUES(" + ",".join("?" * len(cols)) +
                ", ?) ON CONFLICT(repo, pr) DO UPDATE SET " +
                ",".join(f"{c}=excluded.{c}" for c in cols if c not in
                          ("repo", "pr")) + ",updated_ts=excluded.updated_ts",
                (*vals, ts))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"checkpoint write failed: {exc}")

    def claim_for_review(self, repo: str, pr: int, *, base: str,
                          head: str, now: float | None = None) -> str:
        """Atomic per-PR claim: 'claimed' | 'queued' | 'already'.

        - no in_progress row -> set in_progress (caller owns the review).
        - in_progress with a different head -> record queued_head, caller
          must NOT run inference.
        - in_progress with the same head -> 'already' (retry of the same
          pinned review; caller must NOT run inference twice).

        A generation token (in_progress_run) is minted on every
        successful claim so a same-range replacement (recovery +
        reclaim with identical base/head) is distinguishable: the
        caller must present the exact token to seal or release. The
        deployment is single-worker; the token is a minimal
        discriminator that makes a hypothetical concurrent same-range
        worker fail closed without a concurrency framework.
        """
        ts = time.time() if now is None else now
        token = uuid.uuid4().hex[:16]
        try:
            self.cx.execute(_BEGIN)
            cur = self.cx.execute(
                "SELECT status, in_progress_head FROM checkpoints"
                " WHERE repo=? AND pr=?", (repo, pr)).fetchone()
            if cur is None:
                self.cx.execute(
                    "INSERT INTO checkpoints(repo, pr, status,"
                    " in_progress_base, in_progress_head, in_progress_run,"
                    " updated_ts)"
                    " VALUES(?, ?, 'in_progress', ?, ?, ?, ?)",
                    (repo, pr, base, head, token, ts))
                self.cx.execute(_COMMIT)
                return "claimed"
            status, iph = cur[0], cur[1]
            if status == "in_progress" and iph and iph != head:
                self.cx.execute(
                    "UPDATE checkpoints SET queued_base=?, queued_head=?,"
                    " updated_ts=? WHERE repo=? AND pr=?",
                    (base, head, ts, repo, pr))
                self.cx.execute(_COMMIT)
                return "queued"
            if status == "in_progress":
                self.cx.execute(_COMMIT)
                return "already"
            self.cx.execute(
                "UPDATE checkpoints SET status='in_progress',"
                " in_progress_base=?, in_progress_head=?,"
                " in_progress_run=?, updated_ts=? WHERE repo=? AND pr=?",
                (base, head, token, ts, repo, pr))
            self.cx.execute(_COMMIT)
            return "claimed"
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"claim failed: {exc}")

    def complete_review(self, repo: str, pr: int, *, base: str, head: str,
                         diff_sha: str, files: int, terra_findings: int,
                         luna_added: int, cost_usd: float | None,
                         cost_unknown: bool, run_dir: str, result: str,
                         now: float | None = None,
                         claim_base: str | None = None,
                         claim_head: str | None = None,
                         claim_run: str | None = None) -> dict:
        """Seal a finished review; drain any queued newer head.

        Returns {'queued': (base, head) | None, 'sealed': bool}: a
        queued delta the caller should review next (separate run,
        separate evidence), and whether this call sealed.

        When claim_base/claim_head are given, the seal is atomic: the
        checkpoint advances only if the pinned in_progress claim is
        still exactly the caller's (status, base, head, run token).
        A replaced claim (recovery + reclaim, even for the same
        head/base) seals nothing — the caller must stand down instead
        of clearing a newer worker's pin. Without them the historical
        unconditional seal applies (automatic pipeline path, gated by
        its own ownership checks).

        The deployment is single-worker; the run token is a minimal
        generation discriminator that makes a hypothetical concurrent
        same-range worker fail closed without a concurrency framework.
        """
        ts = time.time() if now is None else now
        try:
            self.cx.execute(_BEGIN)
            if claim_base is not None or claim_head is not None or claim_run is not None:
                if claim_run is not None:
                    changed = self.cx.execute(
                        "UPDATE checkpoints SET status='reviewed',"
                        " last_reviewed_base=?, last_reviewed_head=?,"
                        " reviewed_diff_sha=?, reviewed_files=?,"
                        " terra_findings=?, luna_added=?, last_cost_usd=?,"
                        " cost_unknown=?, last_run_dir=?, last_result=?,"
                        " in_progress_base='', in_progress_head='',"
                        " in_progress_run='', updated_ts=? "
                        "WHERE repo=? AND pr=? AND status='in_progress' "
                        "AND in_progress_base=? AND in_progress_head=? "
                        "AND in_progress_run=?",
                        (base, head, diff_sha, files, terra_findings,
                         luna_added, cost_usd, 1 if cost_unknown else 0,
                         run_dir, result, ts, repo, pr,
                         claim_base if claim_base is not None else base,
                         claim_head if claim_head is not None else head,
                         claim_run)
                        ).rowcount
                else:
                    changed = self.cx.execute(
                        "UPDATE checkpoints SET status='reviewed',"
                        " last_reviewed_base=?, last_reviewed_head=?,"
                        " reviewed_diff_sha=?, reviewed_files=?,"
                        " terra_findings=?, luna_added=?, last_cost_usd=?,"
                        " cost_unknown=?, last_run_dir=?, last_result=?,"
                        " in_progress_base='', in_progress_head='',"
                        " in_progress_run='', updated_ts=? "
                        "WHERE repo=? AND pr=? AND status='in_progress' "
                        "AND in_progress_base=? AND in_progress_head=?",
                        (base, head, diff_sha, files, terra_findings,
                         luna_added, cost_usd, 1 if cost_unknown else 0,
                         run_dir, result, ts, repo, pr,
                         claim_base if claim_base is not None else base,
                         claim_head if claim_head is not None else head)
                        ).rowcount
                if not changed:
                    self.cx.execute(_COMMIT)
                    return {"queued": None, "sealed": False}
            else:
                self.cx.execute(
                    "UPDATE checkpoints SET status='reviewed',"
                    " last_reviewed_base=?, last_reviewed_head=?,"
                    " reviewed_diff_sha=?, reviewed_files=?,"
                    " terra_findings=?, luna_added=?, last_cost_usd=?,"
                    " cost_unknown=?, last_run_dir=?, last_result=?,"
                    " in_progress_base='', in_progress_head='',"
                    " in_progress_run='', updated_ts=? "
                    "WHERE repo=? AND pr=?",
                    (base, head, diff_sha, files, terra_findings,
                     luna_added, cost_usd, 1 if cost_unknown else 0,
                     run_dir, result, ts, repo, pr))
            row = self.cx.execute(
                "SELECT queued_base, queued_head FROM checkpoints"
                " WHERE repo=? AND pr=?", (repo, pr)).fetchone()
            qb, qh = (row or ("", ""))
            if qh and qh != head:
                self.cx.execute(
                    "UPDATE checkpoints SET queued_base='', queued_head='',"
                    " updated_ts=? WHERE repo=? AND pr=?", (ts, repo, pr))
                self.cx.execute(_COMMIT)
                return {"queued": (qb, qh), "sealed": True}
            if qh and qh == head:
                # Queue entry already satisfied by this review (PROD-02:
                # a stale queue row equalling the reviewed head must not
                # survive to be drained backwards later). Drop it.
                self.cx.execute(
                    "UPDATE checkpoints SET queued_base='', queued_head='',"
                    " updated_ts=? WHERE repo=? AND pr=?", (ts, repo, pr))
                self.cx.execute(_COMMIT)
                return {"queued": None, "sealed": True}
            self.cx.execute(_COMMIT)
            return {"queued": None, "sealed": True}
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"complete failed: {exc}")

    def mark_interrupted(self, repo: str, pr: int,
                         note: str) -> None:
        """Stale in_progress (crash/restart): needs-attention, no retry.

        A restarted worker must never silently re-spend on an interrupted
        review; an operator explicitly re-drives it.
        """
        try:
            self.cx.execute(_BEGIN)
            self.cx.execute(
                "UPDATE checkpoints SET status='interrupted', note=?,"
                " in_progress_base='', in_progress_head='',"
                " in_progress_run='', updated_ts=? "
                "WHERE repo=? AND pr=? AND status='in_progress'",
                (note, time.time(), repo, pr))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"interrupt mark failed: {exc}")

    def release_claim(self, repo: str, pr: int, note: str, *,
                       base: str, head: str,
                       prior_status: str | None = None,
                       claim_run: str | None = None) -> bool:
        """Release exactly the held claim matching (base, head, run).

        Atomic ownership check: the UPDATE only clears a checkpoint
        whose pinned in_progress range and generation token are
        exactly the caller's. An expired or replaced worker —
        including one holding the same head/base from a different
        generation — cannot release a newer claim. Returns True when
        this caller's claim was released, False when nothing was held
        or the pinned claim belongs to someone else.

        The run token is optional: when None, only base/head are
        checked (backwards compatible). The caller should pass the
        token minted at claim time when available so a same-range
        replacement cannot be cleared.
        """
        try:
            self.cx.execute(_BEGIN)
            row = self.cx.execute(
                "SELECT status, last_reviewed_head, in_progress_base,"
                " in_progress_head, in_progress_run FROM checkpoints"
                " WHERE repo=? AND pr=?", (repo, pr)).fetchone()
            if row is None or row[0] != "in_progress":
                self.cx.execute(_COMMIT)
                return False
            if row[2] != base or row[3] != head:
                # A different (newer or older) run owns the pin.
                self.cx.execute(_COMMIT)
                return False
            if claim_run is not None and (row[4] or "") != claim_run:
                self.cx.execute(_COMMIT)
                return False
            if prior_status in ("reviewed", "draft", "deferred",
                                "grandfathered", "failed", "interrupted"):
                status = prior_status
            else:
                status = ("reviewed" if row[1] else "deferred")
            if claim_run is not None:
                changed = self.cx.execute(
                    "UPDATE checkpoints SET status=?, note=?,"
                    " in_progress_base='', in_progress_head='',"
                    " in_progress_run='', updated_ts=? "
                    "WHERE repo=? AND pr=? AND status='in_progress' "
                    "AND in_progress_base=? AND in_progress_head=? "
                    "AND in_progress_run=?",
                    (status, note, time.time(), repo, pr, base,
                     head, claim_run)).rowcount
            else:
                changed = self.cx.execute(
                    "UPDATE checkpoints SET status=?, note=?,"
                    " in_progress_base='', in_progress_head='',"
                    " in_progress_run='', updated_ts=? "
                    "WHERE repo=? AND pr=? AND status='in_progress' "
                    "AND in_progress_base=? AND in_progress_head=?",
                    (status, note, time.time(), repo, pr, base,
                     head)).rowcount
            self.cx.execute(_COMMIT)
            return bool(changed)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"claim release failed: {exc}")

    def clear_queued(self, repo: str, pr: int, *,
                     base: str, head: str) -> bool:
        """Drop a queued delta without reviewing it (PROD-02: the queued
        head proved stale against the live GitHub head).

        Atomic identity compare: only the exact captured (base, head)
        is cleared. A newer queued head arriving during stale-head
        verification survives. Returns True when the captured entry
        was cleared.
        """
        try:
            self.cx.execute(_BEGIN)
            changed = self.cx.execute(
                "UPDATE checkpoints SET queued_base='', queued_head='',"
                " updated_ts=? WHERE repo=? AND pr=?"
                " AND queued_base=? AND queued_head=?",
                (time.time(), repo, pr, base, head)).rowcount
            self.cx.execute(_COMMIT)
            return bool(changed)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"queued clear failed: {exc}")

    def list_checkpoints(self) -> list[dict]:
        try:
            rows = self.cx.execute(
                "SELECT repo, pr, head_branch, pr_created_at, status,"
                " baseline_head, last_reviewed_head, last_reviewed_base,"
                " reviewed_diff_sha, reviewed_files, terra_findings,"
                " luna_added, last_cost_usd, cost_unknown, last_run_dir,"
                " last_result, queued_head, queued_base, in_progress_head,"
                " in_progress_base, in_progress_run, note, updated_ts"
                " FROM checkpoints ORDER BY repo, pr").fetchall()
        except Exception as exc:
            raise StoreError(f"checkpoint list failed: {exc}")
        keys = ("repo", "pr", "head_branch", "pr_created_at", "status",
                "baseline_head", "last_reviewed_head",
                "last_reviewed_base", "reviewed_diff_sha",
                "reviewed_files", "terra_findings", "luna_added",
                "last_cost_usd", "cost_unknown", "last_run_dir",
                "last_result", "queued_head", "queued_base",
                "in_progress_head", "in_progress_base", "in_progress_run",
                "note", "updated_ts")
        return [dict(zip(keys, r)) for r in rows]

    # -- reviews ----------------------------------------------------------
    def review_record(self, *, repo: str, pr: int, kind: str,
                      base_sha: str, head_sha: str, diff_sha: str,
                      files: int, pipeline: str, status: str,
                      terra_findings: int, luna_added: int,
                      cost_usd: float | None, cost_unknown: bool,
                      run_dir: str,
                      now: float | None = None) -> int:
        import time as _t
        ts = _t.time() if now is None else now
        try:
            self.cx.execute(_BEGIN)
            cur = self.cx.execute(
                "INSERT INTO reviews(repo, pr, kind, base_sha, head_sha,"
                " diff_sha, files, pipeline, status, terra_findings,"
                " luna_added, cost_usd, cost_unknown, run_dir,"
                " finished_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (repo, pr, kind, base_sha, head_sha, diff_sha, files,
                 pipeline, status, terra_findings, luna_added, cost_usd,
                 1 if cost_unknown else 0, run_dir, ts))
            rowid = cur.lastrowid
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"review record failed: {exc}")
        return int(rowid or 0)

    def reviews_list(self) -> list[dict]:
        try:
            rows = self.cx.execute(
                "SELECT repo, pr, kind, base_sha, head_sha, diff_sha,"
                " files, pipeline, status, terra_findings, luna_added,"
                " cost_usd, cost_unknown, run_dir, finished_ts"
                " FROM reviews ORDER BY id").fetchall()
        except Exception as exc:
            raise StoreError(f"review list failed: {exc}")
        keys = ("repo", "pr", "kind", "base_sha", "head_sha", "diff_sha",
                "files", "pipeline", "status", "terra_findings",
                "luna_added", "cost_usd", "cost_unknown", "run_dir",
                "finished_ts")
        return [dict(zip(keys, r)) for r in rows]

    # -- spend ------------------------------------------------------------
    def spend_get(self, key: str) -> float | None:
        try:
            row = self.cx.execute(
                "SELECT value FROM spend WHERE key=?", (key,)).fetchone()
        except Exception as exc:
            raise StoreError(f"spend read failed: {exc}")
        return row[0] if row else None

    def spend_set(self, key: str, value: float) -> None:
        try:
            self.cx.execute(_BEGIN)
            self.cx.execute(
                "INSERT INTO spend(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, float(value)))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"spend write failed: {exc}")

    def spend_totals(self) -> dict[str, float]:
        return {
            "settled_usd": self.spend_get("settled_usd") or 0.0,
            "reserved_usd": self.spend_get("reserved_usd") or 0.0,
            "unknown_holds": self.spend_get("unknown_holds") or 0.0,
        }

    def reserve(self, amount: float, *, holder: str, repo: str,
                pr: int, head_sha: str, delivery_id: str,
                run_id: str = "", now: float | None = None) -> dict:
        """Hold a per-review reservation attributed to its claim.

        ``holder`` is the claim's generation token: every reservation
        is attributable, and settle/recover consume each holder exactly
        once. A duplicate holder is refused loudly (fail-closed).
        """
        if not holder:
            raise StoreError("reserve requires a holder token")
        ts = time.time() if now is None else now
        try:
            self.cx.execute(_BEGIN)
            if self.cx.execute(
                    "SELECT holder FROM reservations WHERE holder=?",
                    (holder,)).fetchone():
                raise StoreError(
                    f"reservation {holder!r} already held; refusing "
                    "double reserve")
            s = (self.cx.execute(
                "SELECT value FROM spend WHERE key='settled_usd'"
            ).fetchone() or (0.0,))[0]
            r = (self.cx.execute(
                "SELECT value FROM spend WHERE key='reserved_usd'"
            ).fetchone() or (0.0,))[0]
            self.cx.execute(
                "INSERT INTO spend(key, value) VALUES('reserved_usd', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (r + amount,))
            self.cx.execute(
                "INSERT INTO reservations(holder, repo, pr, head_sha,"
                " delivery_id, run_id, amount_usd, state, created_ts)"
                " VALUES(?, ?, ?, ?, ?, ?, ?, 'open', ?)",
                (holder, repo, int(pr), head_sha, delivery_id, run_id,
                 float(amount), ts))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            if isinstance(exc, StoreError):
                raise
            raise StoreError(f"reserve failed: {exc}")
        return {"settled_usd": s, "reserved_usd": r + amount}

    def settle(self, reserved: float, actual: float | None, *,
               holder: str) -> dict:
        """Release a reservation; settle actuals (None = unknown: hold).

        The holder must be open: a second settle for the same claim is
        refused instead of double-counting settled spend.
        """
        if not holder:
            raise StoreError("settle requires a holder token")
        try:
            self.cx.execute(_BEGIN)
            row = self.cx.execute(
                "SELECT state FROM reservations WHERE holder=?",
                (holder,)).fetchone()
            if row is None or row[0] != "open":
                raise StoreError(
                    f"reservation {holder!r} is not open; refusing "
                    "double settle")
            s = (self.cx.execute(
                "SELECT value FROM spend WHERE key='settled_usd'"
            ).fetchone() or (0.0,))[0]
            r = (self.cx.execute(
                "SELECT value FROM spend WHERE key='reserved_usd'"
            ).fetchone() or (0.0,))[0]
            u = (self.cx.execute(
                "SELECT value FROM spend WHERE key='unknown_holds'"
            ).fetchone() or (0.0,))[0]
            r = max(0.0, r - reserved)
            if actual is None:
                # Unknown true cost: keep the reservation value held as
                # spend so unknown usage keeps blocking the ceiling.
                s += reserved
                u += 1.0
            else:
                s += actual
            self.cx.execute(
                "INSERT INTO spend(key, value) VALUES('settled_usd', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (s,))
            self.cx.execute(
                "INSERT INTO spend(key, value) VALUES('reserved_usd', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (r,))
            self.cx.execute(
                "INSERT INTO spend(key, value) VALUES('unknown_holds', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (u,))
            self.cx.execute(
                "UPDATE reservations SET state='settled',"
                " proven_usd=?, held_unknown_usd=0, closed_ts=?"
                " WHERE holder=?", (float(actual or 0.0), time.time(),
                                    holder))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            if isinstance(exc, StoreError):
                raise
            raise StoreError(f"settle failed: {exc}")
        return {"settled_usd": s, "reserved_usd": r,
                "unknown_holds": u}

    def reservations_open(self) -> list[dict]:
        """All unsettled, unreleased reservations, oldest first."""
        try:
            rows = self.cx.execute(
                "SELECT holder, repo, pr, head_sha, delivery_id, run_id,"
                " amount_usd, created_ts FROM reservations"
                " WHERE state='open' ORDER BY created_ts").fetchall()
        except Exception as exc:
            raise StoreError(f"reservations list failed: {exc}")
        keys = ("holder", "repo", "pr", "head_sha", "delivery_id",
                "run_id", "amount_usd", "created_ts")
        return [dict(zip(keys, r)) for r in rows]

    def reservations_consumed_run_dirs(self) -> set[str]:
        """Run dirs already attributed by closed recoveries."""
        try:
            rows = self.cx.execute(
                "SELECT run_dir FROM reservations WHERE state='recovered'"
                " AND run_dir <> ''").fetchall()
        except Exception as exc:
            raise StoreError(f"reservations list failed: {exc}")
        return {str(r[0]) for r in rows if r and r[0]}

    def reservation_recover(self, holder: str, *, proven_usd: float,
                            started: bool,
                            run_dir: str = "") -> dict:
        """Settle proven usage for an orphaned reservation, idempotently.

        Proven spend settles exactly; when the run started, the
        unproven remainder is preserved as an explicit unknown hold
        (never silently recorded as $0). When it never started the
        full hold releases with no hold. The holder closes in the same
        transaction as its spend update, so a repeated recovery is a
        no-op and settled spend is never rewritten or double-counted.
        The attributing run dir is recorded, so a later recovery for
        another holder never re-attributes the same run.
        """
        try:
            self.cx.execute(_BEGIN)
            row = self.cx.execute(
                "SELECT amount_usd FROM reservations WHERE holder=?"
                " AND state='open'", (holder,)).fetchone()
            if row is None:
                self.cx.execute(_COMMIT)
                return {"recovered": False, "holder": holder}
            amount = float(row[0])
            proven = max(0.0, float(proven_usd or 0.0))
            s = (self.cx.execute(
                "SELECT value FROM spend WHERE key='settled_usd'"
            ).fetchone() or (0.0,))[0]
            r = (self.cx.execute(
                "SELECT value FROM spend WHERE key='reserved_usd'"
            ).fetchone() or (0.0,))[0]
            u = (self.cx.execute(
                "SELECT value FROM spend WHERE key='unknown_holds'"
            ).fetchone() or (0.0,))[0]
            if r < amount:
                raise StoreError(
                    f"reserve ledger {r} below holder {amount}; "
                    "refusing to rewrite spend")
            r -= amount
            s += proven
            held = 0.0
            if started:
                held = max(0.0, amount - proven)
                if held > 0:
                    s += held
                    u += 1.0
            self.cx.execute(
                "INSERT INTO spend(key, value) VALUES('settled_usd', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (s,))
            self.cx.execute(
                "INSERT INTO spend(key, value) VALUES('reserved_usd', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (r,))
            self.cx.execute(
                "INSERT INTO spend(key, value) VALUES('unknown_holds', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (u,))
            self.cx.execute(
                "UPDATE reservations SET state='recovered',"
                " proven_usd=?, held_unknown_usd=?, run_dir=?,"
                " closed_ts=? WHERE holder=? AND state='open'",
                (proven, held, run_dir, time.time(), holder))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            if isinstance(exc, StoreError):
                raise
            raise StoreError(f"reservation recovery failed: {exc}")
        return {"recovered": True, "holder": holder, "proven_usd": proven,
                "held_unknown_usd": held,
                "settled_usd": s, "reserved_usd": r,
                "unknown_holds": u}

    # -- publications (GitHub comment record; PROD-01 Track A) ---------------
    def publication_get(self, repo: str, pr: int, head_sha: str,
                        run_id: str) -> dict | None:
        try:
            row = self.cx.execute(
                "SELECT repo, pr, head_sha, run_id, comment_id, outcome,"
                " reason, created_ts FROM publications"
                " WHERE repo=? AND pr=? AND head_sha=? AND run_id=?",
                (repo, pr, head_sha, run_id)).fetchone()
        except Exception as exc:
            raise StoreError(f"publication read failed: {exc}")
        if not row:
            return None
        keys = ("repo", "pr", "head_sha", "run_id", "comment_id",
                "outcome", "reason", "created_ts")
        return dict(zip(keys, row))

    def publication_record(self, *, repo: str, pr: int, head_sha: str,
                           run_id: str, comment_id: str, outcome: str,
                           reason: str,
                           now: float | None = None) -> dict:
        """Insert-or-keep one publication row per (repo, PR, head, run).

        The first outcome for a review identity stands; a concurrent
        duplicate loses the race and the winner's row is returned, so
        retries observe the original post instead of double-posting.
        """
        ts = time.time() if now is None else now
        try:
            self.cx.execute(_BEGIN)
            self.cx.execute(
                "INSERT INTO publications(repo, pr, head_sha, run_id,"
                " comment_id, outcome, reason, created_ts)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(repo, pr, head_sha, run_id) DO NOTHING",
                (repo, pr, head_sha, run_id, comment_id, outcome,
                 reason, ts))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"publication record failed: {exc}")
        row = self.publication_get(repo, pr, head_sha, run_id)
        if row is None:
            raise StoreError("publication record vanished after insert")
        return row

    def publication_update(self, repo: str, pr: int, head_sha: str,
                           run_id: str, comment_id: str, outcome: str,
                           reason: str,
                           now: float | None = None) -> None:
        """Overwrite a publication row (repost after delete, refusal
        re-evaluation). Posted rows are never downgraded by callers —
        post_review_comment reconciles first and only upgrades.
        """
        ts = time.time() if now is None else now
        try:
            self.cx.execute(_BEGIN)
            self.cx.execute(
                "UPDATE publications SET comment_id=?, outcome=?,"
                " reason=?, created_ts=? WHERE repo=? AND pr=?"
                " AND head_sha=? AND run_id=?",
                (comment_id, outcome, reason, ts, repo, pr, head_sha,
                 run_id))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"publication update failed: {exc}")

    def publications_list(self, repo: str | None = None,
                          pr: int | None = None) -> list[dict]:
        try:
            if repo is not None and pr is not None:
                rows = self.cx.execute(
                    "SELECT repo, pr, head_sha, run_id, comment_id,"
                    " outcome, reason, created_ts FROM publications"
                    " WHERE repo=? AND pr=? ORDER BY created_ts",
                    (repo, pr)).fetchall()
            else:
                rows = self.cx.execute(
                    "SELECT repo, pr, head_sha, run_id, comment_id,"
                    " outcome, reason, created_ts FROM publications"
                    " ORDER BY created_ts").fetchall()
        except Exception as exc:
            raise StoreError(f"publication list failed: {exc}")
        keys = ("repo", "pr", "head_sha", "run_id", "comment_id",
                "outcome", "reason", "created_ts")
        return [dict(zip(keys, r)) for r in rows]

    def deliveries_by_decision(self) -> dict[str, int]:
        try:
            rows = self.cx.execute(
                "SELECT decision, COUNT(*) FROM deliveries GROUP BY decision"
            ).fetchall()
        except Exception as exc:
            raise StoreError(f"delivery stats failed: {exc}")
        return {d: n for d, n in rows}

    # -- finding deliveries (per-finding, per-channel, for cache) ----
    def finding_delivery_record(self, *, repo: str, pr: int, finding_hash: str,
                                channel: str, head_sha: str, run_id: str,
                                outcome: str, now: float | None = None) -> None:
        """Record that a finding was delivered (or attempted) to a channel.

        Insert-or-keep: first outcome for (repo,pr,finding,channel) wins.
        """
        ts = __import__("time").time() if now is None else now
        try:
            self.cx.execute(_BEGIN)
            self.cx.execute(
                "INSERT INTO finding_deliveries(repo, pr, finding_hash, channel, head_sha, run_id, outcome, created_ts)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(repo, pr, finding_hash, channel) DO NOTHING",
                (repo, pr, finding_hash, channel, head_sha, run_id, outcome, ts))
            self.cx.execute(_COMMIT)
        except Exception as exc:
            try:
                self.cx.execute(_ROLLBACK)
            except Exception:
                pass
            raise StoreError(f"finding delivery record failed: {exc}")

    def is_finding_delivered(self, repo: str, pr: int, finding_hash: str, channel: str) -> bool:
        """True if finding was already delivered successfully to channel."""
        try:
            row = self.cx.execute(
                "SELECT outcome FROM finding_deliveries WHERE repo=? AND pr=? AND finding_hash=? AND channel=?",
                (repo, pr, finding_hash, channel)).fetchone()
        except Exception as exc:
            raise StoreError(f"finding delivery check failed: {exc}")
        return bool(row and row[0] == "posted")
