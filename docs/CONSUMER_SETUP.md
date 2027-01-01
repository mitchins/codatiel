# Running Codatiel with Docker Compose

Use this guide for the packaged event worker. Earlier watcher and cron
instructions describe different entry points. Run one worker per state
directory. Never connect a test instance to a live queue.

## Connect one installation

1. Install your GitHub App on the intended account. Allow reading metadata,
   repository contents and pull requests. Grant access to just the repositories
   you need, or to all repositories if you want the automatic future-repository
   option. Keep posting disabled for initial setup.
2. From the checkout, copy `docker/.env.example` to `docker/.env`.
   Set `GITHUB_APP_ID`, `GITHUB_INSTALLATION_ID`, `PEM_PATH` and
   `OPENAI_API_KEY`. Use an absolute PEM path outside this checkout, readable
   inside the worker as UID 1000. Protect both files. The dashboard receives
   no provider keys or PEM.
3. Check the budget. The defaults are USD 5 cumulative and USD 2 per review.
   A review needs enough headroom for the full configured review limit. Budget
   controls cover the local ledger only. Independent provider charges may differ.
4. From the checkout run the following commands.

```sh
cd docker
docker compose config --quiet
docker compose up -d --build
docker compose ps
docker compose logs --tail 30 worker
```

Open [Repositories](http://127.0.0.1:8487/). On the first successful scan
the picker shows active, accessible repositories. If it stays empty, check
the installation ID, PEM access, GitHub grants and worker logs. Archived and
disabled repositories are excluded. An optional comma-separated
`CODATIEL_DEV_REPOS` list limits what the picker can offer. Leaving that
environment variable blank lets the App supply the inventory. An empty
**selection** always monitors zero repositories.

The dashboard is an unauthenticated local administration interface. Keep the
published port on 127.0.0.1. The shared state volume contains private source,
review material, email bodies, consent and the spend ledger. Protect backups
accordingly. Use `docker compose stop` to stop both services without erasing
state.

## Choose scope and publishing

Keep **None** to verify the connection without fetching pull requests.
**Selected repositories** includes only the items ticked at save time.
**Select all current** is still a fixed list. **All in this organisation**
requires an unrestricted GitHub App installation and a second confirmation.
It includes newly accessible private repositories and can incur review costs.
Use the inline preview to check the effect before saving. A changed inventory
or destination invalidates a stale form. Reload and check it again.

The worker scans approximately every five minutes after the previous cycle
finishes. The worker records an unreviewed baseline only for an existing,
non-draft PR last updated before consent. GitHub can update this timestamp
for metadata changes as well as pushes. If a PR changed before the first
scan, the worker errs on the side of reviewing the full current PR.
Drafts wait for readiness. The first review after a baseline, interruption
on a previous head, inconclusive result or missing anchor covers the
full current PR. An incremental review displays its actual commit range.

Review history and retry decisions survive deselection. Revocation stops
new provider calls and outbound attempts. Work already submitted to a
provider can still incur cost. A message in transit cannot be recalled.
**Pause new reviews** prevents new claims. Active reviews may finish.
Deselect a repository to stop further requests for it during an active review.
**Pause all publishing** stops GitHub and email. **Pause GitHub comments**
affects only GitHub when the separate global switch has been saved.

To enable publishing, first enable the required worker channels in
`docker/.env`, run `docker compose up -d` from the docker directory and
check Settings for pauses. Then grant only the desired channels per repository.

- For GitHub comments, give the App the required pull request comment write
  permission and set `CODATIEL_GITHUB_COMMENTS=on`. Findings and status
  comments have separate checkboxes. PR readers can see these comments.
  An ineligible claim holds the consolidated findings comment.
- For email, set `CODATIEL_EVENTS_TRANSPORT=smtp2go`, `SMTP2GO_API_KEY`,
  `CODATIEL_DEV_SENDER` and `CODATIEL_DEV_TO`. Check the exact recipients
  in Repositories. Changing recipients or sender requires consent for that
  destination. A preview is local. A successful receipt indicates transport
  acceptance, without guaranteeing inbox delivery.

## Read the queue and recover

The current list comes from the last complete scan. Check its time and
coverage warnings. A blocked, queued or deferred PR can also have a stale
review. Compare the current and last completed commit links. A push to the
same target branch leaves the old review stale until another PR commit or
manual review. An inconclusive result stays labelled inconclusive.

Compose allocates the project ceiling between DEV and TEST. By default,
this standalone worker sets aside zero for TEST. If you share a project
with a TEST worker, set its actual allocation in `CODATIEL_TEST_SPEND_CAP_USD`.
The sum must fit within `CODATIEL_PROJECT_SPEND_CAP_USD`.

Daily limits reset at 00:00 UTC. The cumulative limit persists. The worker
rechecks open, ready, selected commits as budget becomes available. Waiting
with a closed budget does not use up retry attempts. After five unsuccessful
retries, inspect the ledger and the latest GitHub head before manually
requesting a review. A manual review can incur charges. It does not send a
digest or post findings. Run it while the automatic worker is stopped to
avoid overlapping reviews. From the docker directory, substitute the actual
repository, PR number and full head SHA.

```sh
docker compose stop worker
docker compose run --rm --no-deps worker events review --repo owner/repo --pr 123 --head FULL_40_CHARACTER_SHA
docker compose start worker
```

A lost connection after a paid review leaves a saved result awaiting
verification. The next scan can finish the same revision without another
model call. A changed base leaves the original range in history as
stale and suppresses publication. If a PR switches branches during recovery
and the base SHA changes, the next scan schedules a full review under the
usual consent and spending limits. When branch names are unavailable, a
changed base SHA during recovery also triggers this check. A moving target
during a budget hold retains the same retry limit. A changed repository or
consent invalidates the pending result. After a crash without a saved result,
check spend before an explicit retry of the interrupted head.

For uncertain delivery, inspect the provider receipts first. Do not repeat
a paid review to send a digest. The worker records acceptances by recipient
in the event database. Retrying from a different run directory for the
same commit skips confirmed recipients. A failure preparing a recipient’s
message before submission leaves it eligible for retry. An uncertain transport outcome
holds that delivery for reconciliation, even across restarts. No local
receipt can prove what happened during a crash between a remote acceptance
and the local write.

## Moving from the personal beta

Start with a fresh volume and leave the original state intact. There is no
automatic transfer of permissions from a token, an old repository list or a
watcher database. Choose the repositories and publishing grants explicitly.
For a planned cutover, stop the previous scheduler before enabling reviews
here. To retain event history, test an offline copy of the entire event state
and its run directories first. Preserve any absolute run paths. The worker
recognises the previous polling delivery ID only for the same repository, PR
and full head. History is keyed by repository name. A detected rename or
name reuse puts that repository on hold pending reconciliation. Preserve
the old ledger and run history.

If the picker reports beta history without a repository ID, verify the
numeric ID shown against GitHub and your historical records. Check for
transfers, renames and reused names. Leave uncertain records on hold.
For each verified match, stop the new worker and link the copied history.

```sh
docker compose stop worker
docker compose run --rm --no-deps worker events adopt-history --repo owner/repo --repo-id 123456
docker compose start worker
```

This links the repository and imports proven recipient acceptances from
bound runs. Check the command's unverified count. Missing, unbound and
ambiguous receipts require manual reconciliation. Linking grants no new
publishing permissions. Check the picker after the next inventory scan.
Do not delete individual rows to force a
retry. There is no automatic watcher conversion or rename migration.
