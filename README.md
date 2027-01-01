# <img src="docs/assets/logo/logo-badge.svg" alt="" width="40" height="40" align="absmiddle"> Codatiel I2

Codatiel reviews GitHub pull requests. Its OpenAI Agents SDK worker investigates
pinned revisions with source tools and validates cited evidence. Findings are
advisory. Review quality is still under evaluation.

## Start with a private beta installation

[Set up the Docker worker and dashboard](docs/CONSUMER_SETUP.md).
The dashboard opens at [Repositories](http://127.0.0.1:8487/repos). A fresh
installation discovers available repository names and starts with **None**.
Selecting repositories can send code to OpenAI and incur charges.

- **None** keeps GitHub connected. No pull requests are monitored.
- **Selected repositories** reviews a fixed selection. Select all current is a
  shortcut for ticking today's list. Clearing it leaves zero selected.
- **All in this organisation** also covers future repositories, including
  private ones. It requires an unrestricted installation and confirmation.

Publishing is separate. GitHub findings, status comments and email each need
permission for an individual repository and an enabled worker channel.
New repositories start without publishing permissions.

## Check what happened

[Overview](http://127.0.0.1:8487/overview) compares the last complete
open-PR scan with recorded reviews. Follow a commit link to check the exact
revision. A completed review of an older commit does not cover the current one.
Select a PR for its review history, costs, delivery decisions and publications.

[Spend](http://127.0.0.1:8487/spend) reports Codatiel's own ledger.
[Efficiency](http://127.0.0.1:8487/efficiency) reports measured reuse.
[Ops](http://127.0.0.1:8487/ops) shows historical events and retries.
[Settings](http://127.0.0.1:8487/settings) controls limits, pauses, model
profile and delivery destinations. The dashboard reads the event database in
read-only mode. It saves operator settings and repository permissions separately.
The worker enforces them.

The dashboard has no login. Keep its port on loopback. For a remote host use
an SSH tunnel such as `ssh -L 8487:127.0.0.1:8487 operator@codatiel-host`.
