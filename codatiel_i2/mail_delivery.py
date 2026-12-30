"""Recipient-level SMTP2GO acceptance journal for the event worker."""
from __future__ import annotations

import json

from codatiel_i2 import digest_model, event_store, scope
from codatiel_i2.event_pipeline import _finding_hash_from_row


def _items(run, record, model):
    """Ignore run IDs, evidence IDs, timings and cost when matching digests."""
    if model is None:
        return [scope.revision([record["subject"], record["body_sha256"]])], {}
    findings = [[f[k] for k in ("path", "line_start", "line_end", "title", "problem", "verification")]
                for f in model["findings"]]
    sem = scope.read(run / "semdup.json", {})
    reuse = {"reuse:" + key: key for key in
             (_finding_hash_from_row(row) for row in sem.get("published", []))}
    # A no-findings report is itself an outcome for this commit. Reuse
    # recommendations retain their established cross-commit identity.
    keys = []
    if findings or not reuse:
        keys.append(scope.revision([model["head_sha"], model["review_status"], sorted(findings, key=str)]))
    return keys, reuse


def _recipient_key(repo_id, pr, sender, address):
    """Keep imported receipts and live submissions in the same namespace."""
    return scope.revision([repo_id, pr, sender, address])


def _claim(cx, recipient, keys):
    """Caller commits only after preparing the exact message for this recipient."""
    prior = dict(cx.execute("SELECT item_key, receipt FROM email_acceptances "
                            "WHERE recipient_key=?", (recipient,)))
    if any(key in prior and prior[key] is None for key in keys):
        return None, prior
    fresh = [key for key in keys if key not in prior]
    cx.executemany("INSERT INTO email_acceptances(recipient_key,item_key) VALUES (?,?)",
                   [(recipient, key) for key in fresh])
    return fresh, prior


def _finish(cx, recipient, keys, proof, accepted):
    if accepted(proof):
        sql = "UPDATE email_acceptances SET receipt=?"
        args = [json.dumps(proof, sort_keys=True)]
    elif (isinstance(proof, dict) and proof.get("parsed") is True
          and proof.get("failed") == 1 and proof.get("succeeded") == 0):
        sql, args = "DELETE FROM email_acceptances", []
    else:
        return  # Uncertain transport outcome. Do not risk resending it.
    with cx:
        cx.execute("BEGIN IMMEDIATE")
        cx.executemany(sql + " WHERE recipient_key=? AND item_key=? AND receipt IS NULL",
                       [(*args, recipient, key) for key in keys])


def _legacy_proofs(existing, record, accepted):
    """Only import proven outcomes for the exact body, channel and address."""
    old = existing or {}
    if (not isinstance(old, dict) or any(old.get(k) != record[k] for k in
            ("transport", "sender", "subject", "body_sha256", "html_sha256"))):
        return {}
    to = old.get("to") or []
    receipt = old.get("transport_receipt") or {}
    proofs = receipt.get("per_recipient", []) if isinstance(receipt, dict) else []
    if len(to) == 1:
        proofs = [receipt]
    return {a: {**r, "previously_accepted": True} for a, r in zip(to, proofs) if accepted(r)}


def adopt_history(store, repo, repo_id):
    """Link verified beta history without granting review or publication."""
    from codatiel_i2 import review_identity, service
    state = store.path.parent
    with scope.locked(state):
        known = json.loads(store.meta_get("known_repo_ids") or "{}")
        if (not repo or not repo_id or repo in known or repo_id in known.values()
                or (state / "inventory.error").exists()
                or not any(r.get("legacy") and r["name"] == repo and r["id"] == repo_id
                           for g in scope.groups(state) for r in g["repos"])):
            raise ValueError("Select a held beta repository and verify its GitHub ID")
        proofs = []
        imported = skipped = 0
        for row in store.reviews_list():
            if row["repo"] != repo or not row["run_dir"]:
                continue
            try:
                run = scope.checked_run(state, state / row["run_dir"])
                record = scope.read(run / "delivery.json")
                if not record:
                    continue
                ident = review_identity.require_bound(run, None)
                receipt = record.get("transport_receipt")
                addresses = record.get("to") or []
                if (not ident or ident != record.get("identity")
                        or ident["repo_slug"] != repo or ident["pr_number"] != row["pr"]
                        or ident["base_sha"] != row["base_sha"] or ident["head_sha"] != row["head_sha"]
                        or record.get("transport", "smtp2go") != "smtp2go"
                        or not service._receipt_delivered(receipt, len(addresses))):
                    skipped += 1
                    continue
                digest, reuse = _items(run, record, digest_model.build_review_model(run))
                for address in addresses:
                    key = _recipient_key(repo_id, row["pr"], record["sender"], address)
                    proofs.extend((key, item, json.dumps({"parsed": True, "succeeded": 1,
                                  "failed": 0, "legacy": True})) for item in [*digest, *reuse])
                imported += 1
            except (OSError, KeyError, ValueError, TypeError):
                skipped += 1
        with store.cx:
            store.cx.execute("BEGIN IMMEDIATE")
            store.cx.executemany("INSERT OR IGNORE INTO email_acceptances VALUES (?,?,?)", proofs)
            store.cx.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('known_repo_ids',?)",
                             (json.dumps({**known, repo: repo_id}),))
        return {"status": "ok", "receipts_imported": imported, "unverified": skipped,
                "note": "History linked. Restart the worker and check repository permissions."}


def _submit(send, address, subject, text, html):
    from codatiel_i2.delivery.smtp2go import NotSubmitted
    try:
        return send([address], subject, text, html)
    except NotSubmitted as exc:
        return {"parsed": True, "succeeded": 0, "failed": 1, "error": str(exc)}
    except (OSError, RuntimeError, ValueError):
        # A timeout after acceptance is possible. Do not release this
        # recipient's hold, but still attempt the other addresses.
        return {"parsed": False, "error": "Unknown SMTP2GO outcome. Check the provider receipt."}


def deliver(state, run, ident, record, send, accepted, context, model, existing,
            save_variant, save_recipient):
    recipients, sender = record["to"], record["sender"]
    prior = _legacy_proofs(existing, record, accepted)
    receipts = []

    def remember(address, proof):
        receipts.append(proof)
        if len(recipients) > 1:
            save_recipient(address, receipts)

    if not state:
        for address in recipients:
            proof = prior.get(address)
            if proof is None:
                proof = _submit(send, address, record["subject"], record["body"], record["html_body"])
            remember(address, proof)
        return receipts

    repo, pr = ident["repo_slug"], ident["pr_number"]
    expected = scope.grant(state, repo)
    digest, reuse = _items(run, record, model)
    keys = [*digest, *reuse]
    store = event_store.Store(state / "events.sqlite")
    try:
        for address in recipients:
            if (not expected or not scope.live_pr(state, repo, pr, ident["head_sha"])
                    or not scope.permits(state, repo, "email", recipients=recipients, sender=sender)
                    or scope.grant(state, repo) != expected):
                raise ValueError("Cannot verify current PR or email consent")
            recipient = _recipient_key(expected[1], pr, sender, address)
            # Roll back unsent claims on any local failure. Commit before SMTP
            # so a crash during submission leaves a durable hold.
            with store.atomic():
                fresh, seen = _claim(store.cx, recipient, keys)
                if fresh is None:
                    receipts.append({"parsed": False, "error": "Email acceptance unknown. Reconcile with SMTP2GO."})
                    continue
                if not fresh:
                    proof = json.loads(seen[keys[0]])
                    remember(address, {**proof, "previously_accepted": True})
                    continue
                text, html = record["body"], record["html_body"]
                exclude = {v for k, v in reuse.items() if k in seen}
                if exclude:
                    filtered = digest_model.build_review_model(run, context, exclude_reuse=exclude)
                    text, html = digest_model.render_text(filtered), digest_model.render_html(filtered)
                    save_variant(address, text, html)
                if scope.grant(state, repo) != expected or not scope.permits(
                        state, repo, "email", recipients=recipients, sender=sender):
                    raise ValueError("Email permission changed")
            proof = prior.get(address)
            if proof is None:
                proof = _submit(send, address, record["subject"], text, html)
            _finish(store.cx, recipient, fresh, proof, accepted)
            remember(address, proof)
    finally:
        store.close()
    return receipts
