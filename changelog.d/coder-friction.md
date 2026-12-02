- **Coders report what made a card hard, and the loop files it as friction.** The coder
  prompt asks for an optional `## Friction` section (before `## Requirements` and
  `## Summary`): up to 3 bullets naming a concrete thing that slowed the work — a flaky or
  slow test, a missing script, misleading docs, context loaded but not needed — or `none`.
  After a drive opens or updates its PR, each bullet is recorded in the host friction
  ledger with the card id and PR url, keyed `coder-friction|<card>|<bullet>` so a retried
  drive does not file it twice. A missing or malformed section is ignored; it never blocks
  the PR and never appears in the PR body.
