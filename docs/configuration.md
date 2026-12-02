# Configuration reference

Every key the board reads, with its default and when a change takes effect.
`tests/test_docs_reference.py` fails if the code starts reading a key this file does not
list — so an undocumented knob cannot be added quietly.

## How a change takes effect

| Applies | Meaning |
|---|---|
| `live` | picked up by the running loop on the next tick, no restart |
| `reload` | read when the plugin reloads (a settings save reloads it) |
| **`restart`** | the loop reads it ONCE at start — the process must restart |

**`· YAML only`** marks a key the Settings UI cannot edit: it is absent from
`protoagent.plugin.yaml`'s schema, so `POST /api/settings` refuses it and the console
never renders it. **41 of 100 keys are in this state, including `coders` and `projects`** —
the two you must set for a multi-repo board. Edit
`~/.protoagent/<instance>/config/langgraph-config.yaml` directly, then restart.

> A restart knob edited by hand is invisible until the restart — `loop_cfg_stale` compares
> the routers' config against the loop's snapshot, and a hand edit updates neither. The
> board will report healthy while running the old value.

## Minimum viable board

```yaml
project_board:
  loop_enabled: true
  repo: /path/to/your/checkout
  base_branch: main
  coder: my-acp-delegate       # must be a declared `acp` delegate
  local_gate_cmd: make test    # run before a PR opens
```

That is enough to pull a `ready` card, build it in a worktree and open a PR. Everything
below tunes it.

## Getting it running

You cannot dispatch a card without these.

| Key | Default | Applies |
|---|---|---|
| `loop_enabled` | `False` | reload |
| `repo` | `"."` | **restart** |
| `base_branch` | `"main"` | **restart** |
| `coder` | `—` | live |
| `coders` | `—` | live |
| `difficulty_tiers` | `{small: standard, medium: standard, large: reasoning, architectural: advanced}` | reload |
| `db_path` | `—` | **restart** |
| `br_autofetch` | `True` | live |

## Multi-project

One board, several repos. Each entry carries its own repo, gate and ladder, so repo and gate can never drift apart.

| Key | Default | Applies |
|---|---|---|
| `projects` | `—` | reload **· YAML only** |
| `project` | `—` | **restart** |
| `default_project` | `—` | reload **· YAML only** |
| `repo_conventions` | `""` | reload **· YAML only** |
| `gate_files` | `—` | reload **· YAML only** |

`project` picks ONE entry out of the host's projects registry and layers it under the
board's own settings — it is a restart knob because the entry supplies `repo` and
`base_branch`, which the loop reads once at start. Naming an entry that the registry does
not have is a hard error, not a fallback.

`default_project` names the entry a card lands in when `board_create_feature` is called
without a `project`. Leave it unset with exactly one project configured and that one is
used; leave it unset with several and the caller must name one.

**Registering a project also makes it a managed project (#452).** `board_register_project`
and `PUT /projects/{name}` write the board entry AND, unless the repo is already one, a
READ-ONLY entry in the host's managed-projects registry (top-level `projects:`, ADR 0095):
`name`, `path`, `github` (from the checkout's `origin` remote), `default_branch` (the
board's `base_branch`) and `write: false`. That registry is what the agent's own filesystem
tools read through, so the agent can read the checkout its coders branch from. Both go in
one `apply_settings` call. When the instance carries an explicit `filesystem.projects`
override, the entry is mirrored there too, as `onboard_project` does. The board never turns
`filesystem.enabled` on; the reply says so when it is off.

The board entry records what it added as `managed_project: <name>` (plus `managed_fence:
true` for a fence mirror). A later save keeps that entry's `path`/`github`/`default_branch`
in step. Deleting the board project removes the managed entry **only** when all of these hold:
the board added it, it still points at the board's repo, it is still `write: false`, and no
other board project uses that checkout. When another board project does use it, ownership
passes to that project. An entry that already existed (from `onboard_project`, the operator,
or an explicit `filesystem.projects` entry for the same path) is never changed or removed, and
no second name is added for it. A name another path already uses is skipped and reported, not
overwritten. Running `onboard_project` on a checkout the board already registered changes
nothing, because the path is already in the registry. To make that checkout writable, set
`write: true` on its `projects:` entry; the board then leaves the entry in place when the
project is deleted.

The registry write is a read-modify-write of the host's whole `projects:` list. It runs
inside the host's config write lock, through the callable form of `HOST.apply_settings`
(protoAgent 0.164.0+; the plugin now requires 0.185.0 for sleep-aware coder timeouts, #472). Before it writes, it checks that
every existing entry is still in the new list, so a concurrent `onboard_project` can't be
dropped.

**Moving from the flat binding to `projects:` (#454).** A flat `repo` left set beside a
`projects:` map is flagged as the `legacy_binding` advisory on `GET /status` (under
`setup`), and the loudest case is a flat `repo` that is another clone of a project's own
GitHub remote. The rule it states: a card labeled with a registered project builds, gates and
passes the Ready gate in that project's repo (`projects.<name>.repo`). The flat `repo` is
read only by the Ready gate's path check for unlabeled cards and cards whose project is not
registered, while the loop builds those in the default project's repo. A flat
`local_gate_cmd` is still the gate for every project whose entry sets none. Remove the flat
`repo` once the projects are in place.

Cards created before the move carry project `default`, which no longer resolves. They are
flagged: `board_list` rows get `project_unresolved: true` and a `project_hint`, and the
health sweep lists them under `orphaned_cards` on `GET /status`. Re-home each one with
`board_update_feature(feature_id=…, project=<name>)`. That works while the card is backlog or
ready, has no PR and has never been dispatched, and is refused with the reason otherwise.

## The gate — the coder's fast slice of CI

Run before a PR opens, so a failure costs a fix round instead of a CI round-trip.

| Key | Default | Applies |
|---|---|---|
| `local_gate_cmd` | `""` | reload |
| `local_gate_max` | `2` | reload |
| `local_gate_output_chars` | `4000` | reload **· YAML only** |
| `format_cmd` | `""` | reload **· YAML only** |
| `setup_cmd` | `""` | reload **· YAML only** |
| `setup_timeout_s` | `600` | reload **· YAML only** |
| `preflight` | `True` | reload **· YAML only** |
| `preflight_timeout_s` | `self.local_gate_timeout` | reload **· YAML only** |
| `preflight_cmd` | `""` | reload **· YAML only** |

**`setup_cmd`** — installs a fresh worktree's own dependencies before its coder starts,
e.g. `npm ci --no-audit --no-fund --prefer-offline`. Runs in every worktree the board makes
for a build: the card's tree, each Max-Mode and ladder candidate, and the merged-state verify
tree. Without it, a tree borrows the repo checkout's installed `node_modules` through
symlinks, which is cheap but hands every card whatever that checkout last installed. Set it
per project (a `projects:` entry) or board-wide. Bounded by `setup_timeout_s`: a failed or
hung install is killed, logged, and the work goes ahead without it. The merged-state verify
is the exception: it skips its gate and retries next poll (see the lifecycle doc, "A broken
dependency tree is not a failed gate").

Promoted worktrees must rebuild path-dependent installed environments before validation.
If neither project nor board supplies `setup_cmd`, promotion uses `worktree.DEFAULT_SETUP_CMD`
from the worktree root:

- `uv.lock`: `uv sync --frozen --quiet --python 3.12`, followed by
  `uv pip install --python .venv/bin/python -r requirements-dev.txt` if that file exists.
- Otherwise, `requirements-dev.txt`: `uv venv --python 3.12 .venv`, then
  `uv pip install --python .venv/bin/python -r requirements-dev.txt`.
- Independently, `pnpm-lock.yaml`: `pnpm install --frozen-lockfile`; otherwise,
  `package-lock.json`: `npm ci --no-audit --no-fund --prefer-offline`.

An explicit setup command takes precedence. Promotion quarantines old environments in git
admin storage while setup runs. Failure, timeout, cancellation, or a successful command
that fails to recreate a required environment restores the originals and keeps promotion
pending; validation cannot proceed until a retry succeeds. Errors identify the command
and any missing required environments. Successful restoration deletes the quarantine
archives. Tracked environments and a worktree root that is itself a venv remain protected.
The fallback applies to promotion recovery; fresh-worktree setup behavior is unchanged.

**The gate preflight** smokes each project's check on its clean base checkout before any
of that project's cards dispatch (`preflight: true`, the default). A red result holds the
project's ready cards until the check passes again. How it runs:

- **One run per project at a time.** The tick and an on-demand `board_dispatch` both
  preflight before they claim. A second caller waits for the run already in flight
  instead of starting another gate in the same checkout (#456).
- **One verdict per commit.** A pass, or a run that timed out, stands for the commit the
  checkout was on. When the checkout moves, one re-check runs in the background while
  dispatch goes on under the old verdict. A red result holds the project from the next
  claim scan. A failed project is re-checked every minute or so, as before. "The
  commit" is the local checkout's `HEAD`, the tree the preflight actually runs in, not
  `origin/<base>`. A checkout that nobody pulls keeps its verdict however far the remote
  base moves.
- **A check slower than the timeout runs once.** A preflight cut off by
  `preflight_timeout_s` gives no verdict, and dispatch is allowed. It is not repeated
  until the checkout moves. It is logged once, and shown in `/status` under
  `preflight.slow` and in the setup advisories (`preflight_hint`). The duration also
  feeds the coder.solve() oracle guard below. A project already held for a failing gate
  stays held when a re-check times out: a timeout is no evidence that the gate recovered.

**`preflight_cmd`**: a cheap command for the preflight to smoke instead of the full
`local_gate_cmd`, such as `ruff check . && lint-imports`. The preflight asks "can this
environment run the repo's tools?", and lint plus an import check answers that in seconds.
A 12-minute test suite behind a 600 s timeout never answers it at all. Set it per project
in a `projects:` entry. The top-level value applies only to a project with no
`local_gate_cmd` of its own, so a check written for one repo never runs in another. Blank
means the preflight smokes `local_gate_cmd`, as before.

## Card authoring — the Ready gate

What `board_mark_ready` checks before a card can be pulled, and what `board_create_feature`
/ `board_update_feature` dry-run the moment a card is written (#455).

| Key | Default | Applies |
|---|---|---|
| `max_files_by_difficulty` | `—` | reload **· YAML only** |
| `breadth_exclude` | `DEFAULT_BREADTH_EXCLUDE` | reload **· YAML only** |
| `hot_files` | `[]` | reload **· YAML only** |
| `claim_file_lock` | `hot_only` | reload **· YAML only** |

**`max_files_by_difficulty`** — the breadth cap: the most COUNTED `files_to_modify` a card
of each difficulty may name (built-in `{small: 4, medium: 4, large: 6}`; `architectural`
is uncapped and answers to the design gate instead). A wider card times out before it
lands, so the gate asks for a split.

**`breadth_exclude`** — globs for files nobody authors, which stay in the card (the coder
brief still lists them; the PR must carry them) but do not count toward the cap. Without
it a one-token change in a changesets monorepo — `src/tokens.js`, the committed
`dist/tokens.css` and `dist/tokens.json`, and the mandatory `.changeset/*.md` — is four
files and already at the medium cap. The default list:

```
.changeset/**   pnpm-lock.yaml   package-lock.json   yarn.lock   uv.lock   poetry.lock
Cargo.lock   **/dist/**   *.generated.*   CHANGELOG.md   changelog.d/**
```

Globs read like `.gitignore` lines. A glob with no `/` (other than a trailing one) matches
at any depth, and a leading `/` anchors it at the repo root. `**` spans directories. A glob
that matches a directory covers everything under it, so a bare `dist` and `dist/` both
match `pkg/dist/x.js`. A `(new)` marker and a leading `./` on a path are ignored. A configured list REPLACES the default. Put the word `defaults` in it
to keep the built-in globs and add your own:

```yaml
projects:
  protoContent:
    repo: ~/dev/protoContent
    breadth_exclude: [defaults, "packages/*/src/generated/**"]
```

`[]` counts every file. Set it in a `projects:` entry, or at the top level as every
project's fallback.

**`hot_files`** — globs for files nearly every card in a repo touches (`package.json`, a
barrel `index.ts`), which would otherwise need a `depends_on` edge on every new card. When
`board_create_feature` creates a card naming a hot file, the board adds a `depends_on` edge
onto the open card at the end of that file's chain: among the cards created before it,
the one no other holder depends on, with the latest created breaking a tie. It notes the
edge on the card and reports it as `hot_file_chain`. Creates racing in one process are
serialised; a cycle across processes is refused by `br` and reported as the edge's
`error`.
Cards on one file then form a chain in creation order as they are written. Empty by default:
nothing is chained you didn't ask for. A batch `POST /features/batch` plan states its own
order and is not auto-chained. Per project, or top level as the fallback:

```yaml
projects:
  protoContent:
    repo: ~/dev/protoContent
    hot_files: ["packages/*/package.json", "packages/ui/src/index.ts"]
```

**`claim_file_lock`** — claim-time file overlap policy, per project or at top level as
an inherited fallback. `hot_only` (default) defers a ready card only when its
`files_to_modify` overlaps an in-flight build in the same project on a `hot_files`
glob. `all` restores strict locking of every listed path; `off` allows all overlaps.
The `parallel-ok` card label bypasses this guard in every mode. Allowed overlaps
remain visible in `claim_decision.overlaps` (candidate `fid`, owner IDs in `overlaps`,
and `files`), without a skip. Locked overlaps retain `reason: "hot-file"`.
These settings do not bypass dependencies, auto-chaining, or the ready-time shared-file
check below. Non-hot overlaps rely on rebase/conflict recovery. With no `hot_files`,
the default policy imposes no claim-time file locks. Invalid modes fall back to `hot_only`
with a warning. In YAML, quote `"off"` so it is not parsed as a boolean.

The shared-file check itself needs no config. Two open cards of one project naming the same
file must be ordered by a `depends_on` PATH, in either direction, through open cards: a
chain `C → B → A` orders A and C as well (#458). The refusal names every unserialised pair
and the fewest edges that fix them: a chain with the furthest-along card first, then
creation order.

## Dispatch and escalation

How a card becomes a build.

| Key | Default | Applies |
|---|---|---|
| `coder_timeout_s` | `1800` | reload |
| `empty_result_max` | `2` | reload **· YAML only** |
| `max_mode_n` | `1` | reload |
| `ready_skip_max` | `_READY_SKIP_MAX_DEFAULT` | reload **· YAML only** |
| `min_free_disk_gb` | `5` | reload **· YAML only** |

`min_free_disk_gb` is the free space, in GB, the board needs on the disk that holds a
project's checkout (where its worktrees are made) before it starts a card there. Below it,
no card on that disk is claimed (skip reason `host-disk`); cards whose project is on
another disk still start. A card that fails for disk space anyway goes back to ready
under a `host-disk` hold, provided the disk itself confirms it (its free space is under
the threshold, or it refuses a small test write for lack of room). An error that only
mentions a full disk blocks the card as before. You get one Needs-you page for the disk, listing the waiting
cards. When space is back, the board releases the cards and retires the page itself; there
is nothing to unblock. `0` switches the check off.

## coder.solve() search (ADR 0064)

Generate K candidate implementations and verify each against a real test command.

| Key | Default | Applies |
|---|---|---|
| `coder_solve` | `True` | reload |
| `coder_solve_k` | `3` | reload |
| `coder_solve_test_cmd` | `""` | reload |
| `coder_solve_test_timeout_s` | `300` | reload |
| `coder_solve_fusion_delegate` | `""` | reload **· YAML only** |
| `coder_solve_fusion_k` | `2` | reload **· YAML only** |
| `coder_solve_fusion_max_file_chars` | `coder_seam.FUSION_MAX_FILE…` | reload **· YAML only** |
| `coder_solve_fusion_max_total_chars` | `0` | reload |
| `coder_solve_test_paths` | `—` | reload **· YAML only** |
| `coder_solve_format_check_cmd` | `""` | reload **· YAML only** |
| `coder_solve_format_fix_cmd` | `""` | reload **· YAML only** |
| `coder_solve_format_repair_attempts` | `1` | reload **· YAML only** |

**The oracle.** Each candidate is judged by `coder_solve_test_cmd`. When that is blank, it
falls back to the project's `local_gate_cmd`. Two guards stop a slow oracle from failing
every card (#459):

- **An unwinnable fallback turns solve() off.** When the oracle is the gate fallback and
  the preflight measured the gate at longer than `coder_solve_test_timeout_s`, that
  project's cards take the plain coder path. The pre-PR gate still runs. The loop logs
  this once, and `/status` shows it under `preflight.unwinnable_oracle`. The check runs
  again on every card against the latest measurement and the current budget. So solve()
  turns back on by itself once a preflight measures the gate under budget or you raise
  `coder_solve_test_timeout_s`. Setting `coder_solve_test_cmd` or `coder_solve_test_paths`
  also turns it back on.
- **Timing out on the same command in two separate rounds blocks the card.** The class is
  `oracle-timeout`, and there is no tier climb. A timeout says nothing about the code, so
  another candidate or a stronger model would only time out again. The sweep never clears
  this class on its own. Fix the oracle, then unblock the card. When the command was the
  gate fallback, the project's later cards skip solve() as well, until the budget is raised
  or the gate measures under it.
  - Best-of-k verifies its `coder_solve_k` candidates at the same time, so k copies of a
    heavy test command compete for the machine. Timeouts from runs that overlapped count as
    ONE round. The card blocks only when the oracle also times out in a later run of its
    own.
  - A heavy oracle with a large `coder_solve_k` can still need a longer timeout than the
    command takes alone, or `max_concurrent_sessions: 1` to serialise candidates.

**`coder_solve_test_paths`**: judge each candidate by the tests for the files it
changed. The value maps path globs to commands, per project or board-wide:

```yaml
projects:
  protoAgent:
    coder_solve_test_paths:
      "apps/web/**": "npm ci --prefer-offline && (cd apps/web && npx tsc --noEmit) && npm run test:unit --workspace @protoagent/web"
      "docs/**": ""        # no test for docs-only changes
      "**": gate           # everything else: the project's local_gate_cmd
```

- Globs are fnmatch-style against the repo-relative path. `*` also crosses `/`, so
  `apps/web/*` and `apps/web/**` are the same.
- For each changed file, the **first** matching entry wins. The distinct commands picked
  run one after another, each in its own subshell, and the candidate passes only if all of
  them pass. They share ONE `coder_solve_test_timeout_s`, so size the budget for every
  command a candidate can pick together.
- `gate` means the project's `local_gate_cmd`. `""` (or `skip`) means no test for those
  files. A candidate whose every changed file hits a skip entry passes without a command.
  That pass is logged at WARNING, and the candidate's verdict says it ran no tests.
- A file no entry matches uses the ordinary oracle (`coder_solve_test_cmd`, else the
  gate). A candidate that changed nothing, or one whose files git can't list, also uses
  the ordinary oracle.
- "Changed" means changed against the point the candidate forked from `base_branch`:
  commits, uncommitted edits, new files and deletions. A rename counts as both paths, so
  moving `src/core.py` to `docs/` still runs the `src/**` command.
- A mapping keeps its order in YAML. A list of `[glob, command]` pairs also works.

**Changed test files (#729).** `coder_solve_test_cmd` and commands in
`coder_solve_test_paths` may contain `{changed_tests}`. For example:

```yaml
coder_solve_test_cmd: "uv run --no-project --python 3.12 --with-requirements requirements-dev.txt --with pytest-xdist python -m pytest -q -n 2 -p no:randomly {changed_tests}"
```

The board replaces the token with sorted, shell-quoted repo-relative changed paths
whose basename matches `test_*.py` or `*_test.py` and which still exist as files in
the candidate tree. This includes committed changes, uncommitted edits, and untracked
files; deleted tests are excluded. Run the command from the candidate root so these
paths resolve correctly.

When no changed test files remain, that entire command is skipped with the oracle
note `no changed test files → test run skipped`; if git cannot list changes, the note
is `changed files unknown → test run skipped`. It never runs pytest with an empty
test list. Other selected commands, such as lint, still run. If all commands skip,
the candidate passes without tests, with the existing warning and verdict note.
Commands without the token retain their existing behavior. The example limits pytest
to two workers; concurrent candidates still need to fit the operator's worker budget.

**The format stage (#719)**: repair a candidate whose only problem is formatting, instead
of building new ones. Set both commands, per project or board-wide:

```yaml
projects:
  protoAgent:
    coder_solve_format_check_cmd: "ruff format --check ."
    coder_solve_format_fix_cmd: "ruff format ."
    coder_solve_format_repair_attempts: 1   # 0 turns the repair off; at most 3
```

- The check runs in the candidate's worktree before the oracle. If it passes, the oracle
  runs as usual.
- If it fails, the fix command runs in the same worktree, then the check runs again, up to
  `coder_solve_format_repair_attempts` times. Once the check passes, the **full** oracle
  runs, behavioral tests included. A repair is not a generation, so it never spends
  `coder_solve_budget`. The live monitor shows the stage trail for each candidate, and the
  solve log line counts the repairs.
- The fix command may only change files the candidate already changed. If it touches any
  other file, if it fails, or if the check still fails after the last attempt, the
  candidate's files are put back exactly as the coder wrote them and the candidate fails.
  Its verdict says the behavioral tests did not run.
- A check or fix command the shell can't find stops the search like a missing oracle: the
  candidate is kept and no other generation is spent.
- Either command blank (the default) means no stage. A project that sets either command
  owns both, so one repo's check never runs with another repo's formatter.
- The oracle's own text is never parsed to find a format step. If your oracle also runs a
  format check, it simply passes after the repair.

## Review and merge

The gates between a green build and main.

| Key | Default | Applies |
|---|---|---|
| `review_gate` | `False` | reload |
| `review_dispatch` | `False` | reload |
| `reviewer` | `"quinn"` | reload |
| `merge_method` | `"squash"` | reload |
| `merge_poll` | `True` | reload |
| `auto_merge_max` | `3` | reload |
| `merged_verify_max` | `5` | reload |
| `ci_fix_max` | `2` | reload |
| `ci_rerun_max` | `1` | reload |
| `review_fix_max` | `2` | reload |
| `review_gate_timeout_s` | `1800` | reload |
| `review_model` | `"anthropic-oauth:claude-sonnet-5"` | reload |
| `draft_until_review` | `True` | reload |
| `reviewer_of_record_label` | `"reviewer-of-record:board"` | reload |
| `external_review` | `—` | reload **· YAML only** |
| `require_complete_review` | `False` | reload **· YAML only** |
| `review_summon_handle` | `"vera"` | reload **· YAML only** |
| `auto_merge` | `False` | live |
| `risk_hold` | `false` (hold one-way doors, sensitive paths and deletions for human merge) | live |
| `risk_paths` | `["**/auth/**", "**/*secret*", "**/*billing*", "**/migrations/**", "**/*migration*"]`; project override replaces this list | live |

`ci_rerun_max` is how many times a red PR's failed GitHub Actions jobs are rerun per PR head
before `ci_fix_max` spends a coder fix round on them (#487). A flaky job is not the coder's bug.
On the first red, the board runs `gh run rerun <id> --failed` for each failing Actions run,
stamps the bead `ci-rerun:<sha>:<n>` and spends nothing. If the rerun comes back green, it
logs one `CI flake` line naming the checks that failed and clears the stamp. If it is red again
at the same head, the card bounces into a fix round as before. A new push is a new head and
gets a fresh allowance. With no Actions run behind the red checks (only a non-Actions required
status failed), or when `gh` refuses the rerun, the card bounces at once. Rerunning needs the
board's `gh` token to hold `actions: write` on the repo. `0` turns reruns off.

`draft_until_review` (with `review_gate` on) opens the card's first PR as a draft and marks it
ready only when the gate's verdict is clean, or when the gate cannot judge at all. An external
review panel that skips drafts (the fleet QA panel does) then never reviews a head the gate is
about to send back for a fix round. Only a PR the loop drafted itself, recorded as the
`board-draft` label, is un-drafted; a draft you set by hand stays a draft. Turn it off only if
nothing external reviews the repo and you want the PR visible as ready while the gate runs.

`reviewer_of_record_label` (with `review_gate` on) is put on the card's PR when it is first opened.
The fleet QA panel, configured with a matching `pr_reviewer.reviewers_of_record` rule, then treats
the board's gate as the PR's reviewer of record. When `board/review-gate` is green at the head it
posts a PASS carrying that verdict and runs no panel. While the gate is pending or failed it posts
nothing. If no gate status ever appears on a head, it reviews that head itself. Set `""` to have
the panel review board PRs independently, as before.

`review_gate_timeout_s` is a hard cap on one review-gate model call: the host workflow run,
or the a2a reviewer fallback. The cap is the board's own, not the host model client's. That
client's `request_timeout` did not apply to a hung stream (protoAgent#3699), and one review
sat for 80 minutes. When the cap is hit, the board abandons the call and returns at once,
even if the call ignores its cancel. The card stays `review-pending` and the next poll retries
it. No second call starts for that card while the abandoned one is still running. A timeout
is **not** an unrunnable review: it does not spend `review_run_max`, so a slow local model
never blocks a card. There is no off switch, and `0` or a negative value means the default.

**`external_review`** (#473) — whose PR review the board treats as an external QA panel,
and how its verdict is spelled. When that panel FAILS the PR at its current head, the
reconcile bounces the card into a fix round on the same PR with the panel's findings. It
holds the card if the head was already bounced or the panel posted no findings, and it
never runs the merged-state gate or merges while the FAIL stands.
[The lifecycle](lifecycle.md#an-external-qa-panels-fail-at-the-head-473) has the rules. Unset
or `true` means the protoreview panel defaults below. `false` turns it off. A mapping
overrides any key. It may be set at the top level or in a `projects:` entry, and a project's
value wins:

```yaml
external_review:
  reviewers: ["protoreview[bot]"]   # whose reviews count; `[bot]` optional (GraphQL drops it)
  marker: protoagent-qa-review      # <!-- <marker> head=<sha> verdict=FAIL|PASS … --> in the review body
  check_runs: ["QA panel"]          # App CHECK RUNS whose failure at the head is a FAIL ([] = ignore)
  statuses: []                      # commit STATUSES whose failure at the head is a FAIL (none by default)
  # enabled: false                  # same as `external_review: false`
```

`check_runs` matches check runs published by an App (the rollup names no app, so a check
run carrying a `workflowName` is an Actions job and is skipped). `statuses` matches statuses
only. Don't list `QA panel` under `statuses`: that is the board's own gate verdict (#354),
so the board would be reading itself. Don't list protoAgent's `Review at head` either: it is
`failure` on every head the panel has not reviewed *yet*, so every fresh push would be held.
Blocking marker verdicts are `FAIL`, `BLOCK` and `REJECT`, and a dismissed review never counts. The external fix rounds share `review_fix_max`, but they have their own
count (`budget:ext-review-fix`), which the gate's clean verdicts don't reset. The check costs
one `gh pr view` per in-review card per merge poll.

**`require_complete_review`** — off by default. When on, the auto-merge edge will not merge
while the external panel's pass at the PR's head is **incomplete**: the panel's `QA panel`
check run concluded `neutral` (its "Incomplete pass — not blocking", the panel's
`hold:incomplete-coverage`), or its marked review at the head carries `complete=false`. A
finder did not run, so the clear verdict covers only part of the diff. GitHub treats `neutral`
as passing, so without this setting an incomplete pass merges. The read is the same
`gh pr view` the FAIL edge uses, taken again right before the merge. Instead of merging, the
card stays `in_review` reading `awaiting complete review (panel pass was incomplete)` (a bead
comment records it once per head), and the board posts one PR comment,
`@<review_summon_handle> review — <reason>`, once per head. The comment carries a hidden
per-head marker, so neither a 30-second tick nor a restart posts it twice. If a new
completed review after that summon still has incomplete coverage at the same head, the
board blocks the card as `needs-review` and alerts the operator with the PR, exact head
and recovery action. Repeated polls, unfinished runs and unreadable timestamps do not
exhaust recovery. The operator repairs coverage, requests a complete review and unblocks
the card. When a complete
pass clears the head, or a push moves it, the normal merge path proceeds. An unreadable panel
holds that pass only. Set it in a `projects:` entry (a project's value wins) or at the top
level. It needs `external_review` on; with the panel check off there is nothing to read and
the setting does nothing. The panel only answers a summon from a repo admin, so the board's
`gh` identity must be one.

**`review_summon_handle`** — the handle the re-review comment mentions, `vera` by default. A
leading `@` is dropped, and blank means hold without posting anything.

## Publish gates and the release freeze

Two guards for cross-repo work. [Publish gates](publish-gates.md) has the full story and a
worked example.

| Key | Default | Applies |
|---|---|---|
| `release_freeze` | `—` | reload **· YAML only** |
| `npm_token` | `""` | **restart** |

**`release_freeze`** — before the auto-merge edge merges a PR, it asks the PR's repo
whether a release is in flight and, if so, holds the merge (the card stays `in_review`
reading `held: release freeze (<evidence>)`) until the freeze lifts. Set it in a
`projects:` entry (or top level, as every project's fallback):

- unset / `true` — the default patterns: an `origin` branch or an open PR head matching
  `prepare-release*`, an active run of `prepare-release.yml`, or base's head commit being
  a `chore: release v*` commit whose tag is not pushed yet (the window after the release
  PR merges — protoAgent deletes the branch at once). A repo with none of those is never
  frozen, so leaving it on costs four reads per otherwise-ready merge and nothing else.
- `false` — off. **Use it for a changesets repo such as protoContent**: its release is a
  bot-maintained "Version Packages" PR (`changeset-release/main`) that is open whenever any
  changeset is pending, and merging other PRs meanwhile just folds their changesets into
  it — a freeze on it would hold nearly every merge for nothing.
- a list — each item is a glob matched against remote branches AND open PR heads, except
  `workflow:<file>` items (or items ending `.yml`/`.yaml`), which name workflows whose
  active runs freeze, and `commit:<subject glob>` items, which name untagged release
  commits: `[release/*, workflow:release.yml, "commit:release v*"]`.
- a mapping — `{branches: [...], pr_heads: [...], workflows: [...], release_commits: [...]}`,
  each signal set separately (an absent key turns that signal off). Use it for a repo that
  KEEPS its release branches after merging, where a branch glob would freeze forever:
  `{pr_heads: [prepare-release*], workflows: [prepare-release.yml], release_commits: ["chore: release v*"]}`.

A signal the `gh` credential cannot read (HTTP 403 — e.g. a token without `Actions: read`)
is SKIPPED, not treated as frozen: the other signals still decide, the loop logs a named
warning once, and the setup status carries a `release_freeze` advisory naming it. Any other
freeze-check failure (GitHub down, rate limited) HOLDS the merge with the error as evidence
and retries next merge poll: a delayed merge costs one poll interval, a merge into a release
in flight costs the release's whole check run.

**`npm_token`** — a read token for `npm:` publish gates on PRIVATE packages. Blank reads
the public registry anonymously, which is all a public package (`@protolabsai/ui`) needs.
Stored in secrets.yaml; `PROJECT_BOARD_NPM_TOKEN`, then `NPM_TOKEN`, are read when it is
blank.

## Housekeeping

| Key | Default | Applies |
|---|---|---|
| `archive_after_days` | `7` | live |
| `archive_keep_done` | `100` | live |
| `purge_after_days` | `0` | live |
| `base_refresh` | `True` | **restart** |
| `task_stall_minutes` | `30` | **restart · YAML only** |
| `provider_stall_idle_s` | `600` | **restart · YAML only** |
| `provider_stall_max` | `2` | **restart · YAML only** |
| `decompose_after_timeouts` | `2` | **restart** |
| `decompose_after_timeouts_by_difficulty` | `{}` | **restart · YAML only** |
| `kg_lessons` | `True` | reload **· YAML only** |
| `kg_lessons_k` | `3` | reload **· YAML only** |
| `kg_lessons_domain` | `"loop-lessons"` | reload **· YAML only** |

`archive_keep_done` caps the newest done/cancelled cards retained after the health
sweep’s age-based archive pass. It is an integer, floored at 0; `0` disables the
count cap while age-based archival still runs. Cards without a parseable `closed_at`
are left visible and do not count toward the cap. Archival adds a label, never
deletes a card; archived cards remain available with `include_archived`. Set this
key in Settings → Maintenance; both archive controls apply live on the next health
sweep. Lower them when Done is too long to read. `archive_after_days` uses whole
days in Settings and on live reload, with a minimum of 1.

`purge_after_days` removes cards for good. On a health sweep, once at least 50 cards
are labeled `archived` and closed more than this many days ago, the board rebuilds its
store without them: it flushes the db to `issues.jsonl`, writes the kept records to a
staging `.beads/`, rebuilds a fresh db there with `br sync --import-only --rebuild`,
requires `PRAGMA integrity_check` to pass, appends every removed record to `archive.jsonl`
beside the db, and swaps the new db and JSONL in by rename. It holds the process `br` lock
throughout, and on any failure the live store is left as it was (a failed rebuild waits
six hours before it is tried again). Only feature and task cards are removed. It never uses
`br delete`: bulk `br delete --hard` corrupted the board db on br 0.2.16 (#872). A card
that a card still on the board depends on is kept, and so is a card carrying an
idempotency key (`idem:`), so create-or-get never mints a duplicate. `archive.jsonl` is
the only record of a removed card (one raw `issues.jsonl` record per line): `include_archived` and the board retro no longer see
it. `0` (the default) never removes anything. Use it when a long closed history makes every
`br` call slow: the store is re-read on nearly every board action, so its size is CPU on
every tick.

`task_stall_minutes` is how long a parked task — in progress with no drive behind it, waiting on a person, an unassigned slot or a name the board cannot dispatch — may sit with no activity (no comment, delivery or state change) before the health sweep flags it. The flag is one `task-stalled:` comment naming the minutes stalled, the assignee and the number of open cards that depend on it; it is written once per stall and never blocks or requeues the card. `0` turns the flag off.

A fresh-build coder timeout whose idle gap — the silence since its last tool/thought/plan/
answer event, measured from the live progress monitor — is at least `provider_stall_idle_s`
seconds retries on the same tier as `provider_stall`, without spending the too-wide timeout
budget. `provider_stall_max` bounds these retries using the persisted `budget:provider-stall`
counter (reset when the build reaches review). Once spent, the ordinary timeout policy
applies. An unreadable gap (an untapped host, an evicted buffer) and pre-model failures
retain the existing policy. Set `provider_stall_max: 0` to disable stall retries.

`decompose_after_timeouts` is the one that changes behaviour rather than tuning it. A coder
timeout on a fresh build is a **size** signal, not a capability one. It produces no diff and no
CI output, so a retry re-sends a near-identical prompt, and climbing the model ladder spends a
stronger model on a card that was never model-limited.

`decompose_after_timeouts` remains the global fallback (default `2`). The YAML-only
`decompose_after_timeouts_by_difficulty` mapping (default `{}`) overrides it for matching
card difficulties. Keys and card difficulties are trimmed and lower-cased; non-integer
values (including booleans) are ignored. Missing difficulties use the global fallback.
A per-difficulty `0` disables parking for that difficulty, retaining the ordinary timeout
path even when the global threshold is nonzero.

Recommended: split medium and large cards after their first fresh-build timeout:

```yaml
decompose_after_timeouts_by_difficulty: {medium: 1, large: 1}
```

Small cards still use the global threshold of `2` with this setting.

Only those timeouts count:

- A pre-first-token timeout is an infra fault that splitting would not fix. It never counts,
  and never asks.
- A timeout on a fix round doesn't count either: the card already has a PR, or the coder was
  fixing a kept worktree. A card that built in one dispatch is not too wide.
- The count clears when a build reaches review.

On the timeout that reaches this count, the loop parks the card (blocked class `too-wide`) and
files a `ready` task asking this agent to split it. The card does not climb another rung, and
the blocked sweep does not rebuild it, since that would only time out again, racing the split.
The operator is told once, and the block reason names the task, or says that none was filed.

The task gives the agent a fixed order, each step passing the gates the next one relies on:

1. Create the slices, left in backlog.
2. Re-point the card's dependents onto the slices they need.
3. Cancel the card.
4. Mark the slices ready.

The ask is made once per card. Unblocking a parked card resets its count, so a retry after
raising `coder_timeout_s` is a real attempt. Set `0` to switch the ask off and have the card
simply block, as it did before.

`base_refresh` keeps each board-owned project's MAIN checkout current (#452). Worktrees are
always cut from `origin/<base>`, but the checkout itself (the tree the agent reads, and the one
the gate preflight runs in) used to stay at whatever it was cloned at. Each health sweep now
starts a refresh pass as its own task, off the tick, so it never delays claims or
reconciles. The pass fetches the base of every owned checkout concurrently, under one
120-second budget for the whole pass, and runs `merge --ff-only --no-overwrite-ignore` on the
checkout. It does this only when the checkout is clean, on the base branch, and has no local
commits the remote lacks. The board never resets, stashes, rebases, deletes a branch, or
overwrites an ignored local file that upstream has started tracking. Any other checkout
is left exactly as it is and listed under `stale_base_checkouts` on `GET /status`, with the
reason. The refresh holds the checkout's registration gate-smoke lock, so the two never run
together.

**A checkout left on another branch is recovered or paged, never skipped silently** (bd-z4jw6).
A base checkout parked on another branch (an operator's `prepare-release/*` branch after a
release ship, say) is never fast-forwarded, so the gate preflight gets no verdict and the
project's ready cards sit unclaimed. The sweep counts the consecutive passes a checkout is off
its base branch, keyed on `(repo, branch)` and reset the moment it is back on base or its branch
changes. On the SECOND consecutive pass it acts: a clean, board-owned checkout whose branch
holds no commit a remote lacks is switched back with a plain `git switch <base>` (lossless — the
branch it leaves keeps every commit, and the next pass fast-forwards it), logged at WARNING;
anything else — not board-owned, dirty, or holding unpushed commits — is left untouched and the
operator is paged ONCE (naming the repo, branch, base and held cards). A git failure, whether
checking or switching, switches nothing and pages no one — it is retried on the next pass.

**Only board-owned checkouts are moved.** A checkout is board-owned when it sits under the
host's onboarding root (where onboarding and board registration clone), or when the board
registered it as a managed project. An operator's own checkout elsewhere (`~/dev/<repo>`, the
one they work in) is reported `skipped` and never touched. Set `base_refresh: true` on its
`projects:` entry to include it, or `base_refresh: false` on any entry to leave it out. The
top-level `base_refresh: false` turns off the whole pass, fetches included.

## Concurrency

How much the loop runs at once. The first three are **live** — the running loop picks them
up on its next tick, so you can throttle a board that is running hot without a restart.

| Key | Default | Applies |
|---|---|---|
| `max_concurrent` | `1` | live |
| `max_pending_reviews` | `5` | live |
| `max_concurrent_sessions` | `0` | live |
| `reconcile_concurrency` | `2` | reload |
| `claim_stall_ticks` | `10` | reload |

`max_concurrent` is the number of cards in flight at once (floor 1) — one per project is
the usual setting for a multi-repo board. `max_pending_reviews` caps how many cards may sit
in review before the loop stops claiming new ones (0 = no cap), which is what stops a
review backlog from starving the queue.

`max_concurrent_sessions` caps ACP sessions, and it is the one to reach for first when the
board overwhelms a local gateway. It is **0 = uncapped** by default, and the ceiling is not
`max_concurrent`: each dispatched card opens up to `coder_solve_k` candidate sessions, so
peak concurrency is `max_concurrent × coder_solve_k`. The loop says so at boot:

```
coder_solve_k=3: peak concurrent ACP sessions = max_concurrent × coder_solve_k = 6 × 3 = 18
(set max_concurrent_sessions to cap this)
```

Set it to `1` to serialise candidates within a card while still building several cards
in parallel.

`reconcile_concurrency` bounds the per-card PR work: the rebase, the merged-state gate, the
CI check, the review gate and auto-merge for each `in_review` card (floor 1). The claim scan
never waits on this work (#462). Each card's reconcile runs as its own task, as a drive does,
and a card whose last reconcile is still running is skipped on the next poll. The bound is
**across repos**: one repo's cards always reconcile one at a time, because two sibling PRs
merging concurrently could each pass on a merged-state stamp the other's merge had just made
stale (#131). A card that has to wait first settles a merged or closed PR without queueing,
and is re-read when its turn comes, so it never acts on a card a drive has since claimed. Before this, the
tick ran that work inline, ahead of the claim scan. One 600 s merged-state gate and one hung
review call kept a board with 32 ready cards and 0 in progress from claiming anything for four
hours.

`claim_stall_ticks` is the health signal for that shape. A board is flagged when all of these
hold:

- there are ready cards;
- a drive slot is free (`max_concurrent`);
- no claim scan has finished for this many ticks (`× loop_interval_s`, at least 60 s).

`/status` then carries a `claim_stall` line. The same line appears as the `setup.claim_stall_hint`
setup/health gap, which is also sent to the host's setup-gap warnings. The line names the tick
phase that is stuck and how long it has been there. A scan that finished and claimed nothing (every
card held, the review WIP limit) is a decision, not a stall. It is explained by `board_dispatch`.
A loop paused at its setup gate reports its own gap instead. `0` turns the signal off.

## Everything else

| Key | Default | Applies |
|---|---|---|
| `auto_rebase` | `self.merge_poll` | reload |
| `ci_poll` | `self.merge_poll` | reload |
| `coder_solve_budget` | `6` | reload |
| `coder_solve_tree_depth` | `2` | reload |
| `dep_gate` | `"merge"` | reload |
| `env_passthrough` | `—` | **restart** **· YAML only** |
| `goal_fix_max` | `2` | reload |
| `goal_verify` | `False` | reload |
| `health_sweep_interval_s` | `300` | reload |
| `local_gate_timeout_s` | `600` | reload |
| `loop_interval_s` | `30` | reload |
| `merge_hold_alert_s` | `3600` | reload |
| `wake_settle_gap_s` | `60` | **restart** **· YAML only** |
| `wake_settle_ticks` | `2` | **restart** **· YAML only** |
| `merge_poll_interval_s` | `60` | reload |
| `rebase_fix_max` | `1` | reload |
| `review_run_max` | `3` | reload |
| `review_workflow` | `"code-review"` | reload |
| `webhook_secret` | `—` | reload |
| `worktrees_root` | `".worktrees"` | reload |

When the wall-clock gap between ticks exceeds the monotonic gap by more than
`wake_settle_gap_s` seconds, the loop holds new claims for `wake_settle_ticks` ticks,
including the detecting tick. Reconcile, health, and preflight still run, and
`board_dispatch` reports `settling-after-wake`. Another detected sleep restarts the
window; setting `wake_settle_ticks` to `0` disables the hold.

`merge_hold_alert_s` is the sibling health signal for a different stuck shape: a PR GitHub
reads not-clean (UNSTABLE/BLOCKED) that the auto-merge edge correctly refuses, held for
hours while its `QA panel` check or an unresolved review thread never settles. Once a hold
has stood this long (default one hour), the reconcile pass lists the card on `/status` under
`merge_holds` with its hold text and age — like a claim stall, surfaced rather than left
reading `auto-merge pending`. The entry clears when the hold clears or the PR merges or
closes, the card leaves review or is deleted, or auto-merge is disabled. Leaving review
resets the hold age, so a card returning to review starts a new clock. `0` turns the health
entry off; the per-card next-action hold still shows.

Two of those carry security weight and are easy to skim past:

**`webhook_secret`** — the shared HMAC-SHA256 secret for the PUBLIC ingress routes
(`/webhook/pr` and the CI/review callbacks; GitHub supplies the signature, other callers
sign their exact JSON bytes). It falls back to `PROJECT_BOARD_WEBHOOK_SECRET` in the
environment. **Blank fails CLOSED** — those routes mutate board state, so they are refused
rather than opened just because the host happens to be reachable only on loopback.

**`env_passthrough`** — the whitelist of environment variables that gate, format and coder
child processes are allowed to see (#86). The board strips the host's identity/credential
block from every child environment; this is the escape hatch for a deployment that
genuinely needs one of them (a private index token, say). The whitelist WINS, so anything
named here is passed through — keep it as short as the build actually requires.

## The two that are easy to get wrong

**`coders`** — the capability ladder, tier → delegate. A rung may hold SEVERAL
interchangeable providers, and the board round-robins across them and fails over on a rate
limit or on a provider that can't serve its model:

```yaml
coders:
  standard: [codex, sonnet]   # small/medium/unset difficulty starts here
  reasoning: opus            # large starts here
  advanced: opus             # architectural starts here
```

The difficulty → starting-rung map is `{small: standard, medium: standard, large: reasoning,
architectural: advanced}` — Sonnet handles small and medium, Opus the larger cards whose
reasoning earns it. Override it per board with `difficulty_tiers`; an override may name only
the keys it changes (a missing key keeps the default), and an unknown difficulty or tier is
rejected at load:

```yaml
difficulty_tiers:
  small: standard
  medium: standard
  large: reasoning
  architectural: advanced
```

This changes only the STARTING rung; escalation is unchanged, so a medium card Sonnet can't
land still climbs standard → reasoning → advanced and reaches Opus.

**It applies on reload, not just at start.** `difficulty_tiers` is `reload`: a config reload
(`POST /api/config`, which a Settings save triggers) hands the new map to the running board in
place, and the NEXT card dispatched reads it. Changing which model a card size opens on needs
no restart and no plugin update. The Maintenance tab exposes the map as four pickers — one per
card size (small, medium, large, architectural) — whose choices are the ladder's rungs
(`standard` → `reasoning` → `advanced`); editing a picker writes this same `difficulty_tiers`
key.

**A project may override it.** A `projects:` entry may carry its own `difficulty_tiers`, which
wins over the board-level map for that project's cards (a project omits it to inherit the
board-level map). Like the board-level key, a per-project override is merged onto the default
(a missing difficulty falls back) and validated at load, and it too applies on reload:

```yaml
projects:
  web:
    repo: ~/dev/web
    difficulty_tiers: { medium: reasoning }   # this project opens medium cards on Opus
  api:
    repo: ~/dev/api                           # inherits the board-level map
```

**The order inside a rung is not a preference.** `[codex, sonnet]` and `[sonnet, codex]`
behave the same: each card opens on the sibling a per-process counter points at, and the
counter advances on every dispatch across all rungs. Siblings therefore split cards roughly
evenly, and order only decides which one goes first after a restart. To steer *which* sibling
a card opens on, use routing instead:

- `routing.headroom` / `prefer_sibling_at` move cards off a sibling that is near the end of
  its usage window (on by default, at 90% used). See
  [Headroom-aware sibling preference](#headroom-aware-sibling-preference).
- `routing.usage_policy` opens cards on a named sibling once another account passes a
  usage line. See [Usage policy](#usage-policy-keep-an-account-under-a-target-).
- `routing.exclusive` restricts dispatches (board-wide or per project) to an allowlist of
  delegates, which also removes the others as failover. See
  [Strict coder routing](#strict-coder-routing).

There is no "primary, then fallback" setting. To keep most work on one provider, list only
that provider on the rungs you care about (or in a project's own `coders`), and accept that a spent quota then blocks the
card (as `rate_limit`, which heals on its own) instead of rotating.

The Configure ▸ Coder routing tab shows, for each rung, which sibling the next card will open
on and why.

Climbing a rung means "a stronger model may succeed". Rotating within one means "this
model is fine, its provider is not" — a spent quota, or a provider that refuses the model
outright (retired, not offered on the account's plan, or needing a newer client; #420).
Only a coder DISPATCH failure counts; the same words in a reviewer's gap or a test's output
do not.

A provider that refuses its model is remembered for 30 minutes. Later cards start on a live
sibling instead of each paying a failed dispatch to rediscover it, and a quota failure on
the live sibling takes its ordinary backoff rather than rotating onto it. The mark is a
preference, not a verdict: once no live option is left — every other sibling has failed, or
the quota backoff is spent — a marked provider still gets its one real attempt before the
card blocks (the operator may have repointed it), and a dispatch it serves clears the mark. If every provider on the rung refused its model on this
card, the card blocks under `dispatch-infra` naming them, and does not climb: that is a
config problem, and a stronger rung would only hide it. If some were only rate-limited, it
blocks as `rate_limit`, which the sweep heals on its own.

Max-mode (`max_mode_n > 1`) follows the same rules. If every candidate raised, the loop takes
the edge of the most specific failure among them, exactly as it would for a single dispatch.
The precedence is:

1. a refused model, even beside a quota;
2. a quota;
3. a timeout;
4. a dispatch failure the loop does not retry;
5. a retryable one;
6. any other board error, as raised.

A raw error that is not a board error keeps the old "no diff" verdict. Only a fan-out where
at least one candidate ran and came back with nothing is guaranteed to be a capability failure
that climbs. A climb after a timeout is a fresh build, so the stronger rung fans out again.

A card's STARTING rung comes from its difficulty (`difficulty_tiers`): `small`/`medium` open
on `standard`, `large` on `reasoning`, `architectural` on `advanced`. A `large` card therefore
never touches rung 1, while a `medium` one starts there and only climbs if it fails.

Rotation needs escalation on, and escalation needs at least two DISTINCT rungs — a map with
a single rung (`coders: {standard: [codex, sonnet]}`) runs as a one-coder board using `coder`.

Legacy tier names `smart` and `opus` are still accepted as `standard` and `advanced`.
Canonical keys win conflicts; board config saves write the new names. Existing card
labels remain unchanged and are read through the same aliases.

**`projects`** — one board, several repos. Each entry carries that repo's own `repo`,
`base_branch`, `local_gate_cmd` and `coders`, so a card is built and gated against the
repo it belongs to. Without it, every card uses the top-level values.

### Strict coder routing

Set `routing.exclusive` inside `project_board` to restrict implement, CI-fix,
review-fix, and escalation dispatches to an explicit delegate allowlist:

```yaml
project_board:
  coder: sonnet
  routing:
    exclusive: [codex]
  coders:
    standard: [codex, sonnet]
    reasoning: sonnet
    advanced: codex
  projects:
    app:
      repo: /path/to/app
      routing:
        exclusive: [codex] # overrides the board value; [] disables strict mode here
```

Every rung is filtered before sibling selection. Empty or unavailable rungs are
skipped upward; if no eligible configured delegate remains, the card is blocked
with a reason naming the exclusive set. Strict mode never falls back to a weaker
rung or an unlisted base `coder`. Without a ladder, the base coder must be allowed.
A single-delegate `coders` map does not enable a ladder: difficulty remains
irrelevant, and strict mode does not add tier climbs or attempt labels.
An absent or empty allowlist preserves existing routing and fallback behavior.
Top-level `coders` and `routing` apply live on config reload. Malformed updates
retain the current policy and log a warning. In-flight drives keep their resolved route. Project entries inherit the board allowlist unless they specify their own
`routing.exclusive`, including an explicit empty list.

Not covered by routing.exclusive: review gate reviewer, review dispatch,
decompose, coder.solve offload, Max-Mode judge, and task-assignee delegates.
These paths retain their own delegate configuration; strict routing is not a
board-wide guarantee for helper or review calls. Setup check and `/status`
list these exclusions and flag allowlist names that are not configured delegates.


`board_routing_get()` and `GET /api/plugins/project_board/routing` return each
project's effective `coders` ladder (before exclusive filtering) and `exclusive` list.
`board_routing_set(coders=..., exclusive=..., project=...)` and
`PUT /api/plugins/project_board/routing` accept the same fields. Omit `project` to
edit board defaults; omit either policy field to preserve it. A supplied ladder
replaces the old ladder, and `exclusive: []` disables strict routing. All tier keys
and delegate names in supplied fields are validated before persistence; legacy tier aliases
are rewritten. Disabled delegates in untouched fields do not block repairs to other
scopes. Reload preserves legacy string allowlists and empty/null routing forms.
Unchanged legacy policy fields also remain valid during unrelated project or default-project
edits; changed policy fields are validated before the atomic swap. A host reload without
a `project_board` mapping is a no-op, while an explicitly empty mapping clears board routing.
Writes use the host config-save/reload path and append caller, UTC time, and old/new
routing to `routing-audit.jsonl` in the board data directory, plus a log entry.

HTTP writes inherit the operator bearer gate used by the project routes. The
`board_routing_set` and `board_concurrency_set` tools accept either of two
host-injected signals, and never a tool argument:

- the graph state's `operator_chat_turn` is `true` and it has no `subagent_fence`.
  protoAgent sets this on a chat turn that the authenticated operator sent
  interactively. The tool reads it through `InjectedState`, the same check core's
  `record_directive` makes. The audit records the actor as `operator`.
- `RunnableConfig.configurable.auth = {"tier": "operator", "subject": "<caller>"}`,
  for hosts and callers that inject it. The audit records the `subject`.

Anything else is refused, including subagent, scheduled, A2A and background turns.

### Headroom-aware sibling preference

When a capability rung lists several interchangeable delegates, the board can steer
which one a card opens on by each delegate's live subscription usage, read through the
host's `graph.sdk.provider_usage(delegate=…)`:

```yaml
project_board:
  routing:
    headroom: true          # default; false restores the prior round-robin behaviour
    prefer_sibling_at: 90    # default; prefer a higher-headroom sibling at ≥ this % used
  coders:
    standard: [codex, sonnet]
  projects:
    app:
      repo: /path/to/app
      routing:
        headroom: false          # overrides the board value for this project
        prefer_sibling_at: 85
```

- `routing.headroom` (default `true`) turns the steering on or off. `false` keeps the
  existing behaviour exactly: siblings are ordered only by the `#420` down-mark.
- `routing.prefer_sibling_at` (default `90`, clamped to `1`–`100`) is the used-% of the
  binding window at which a sibling is considered spent enough to move away from.

With steering on, a card opens on `current` unless that sibling is at or above
`prefer_sibling_at`% of its window used (headroom ≤ `100 − prefer_sibling_at`), or the
host reports it `usable: false` with a reset still in the future; then the card moves to
the eligible sibling with the most headroom. A sibling the host calls unusable is skipped
until its `resets_at`, and a provider failure rotates to the highest-headroom sibling
left. Steering only reorders within the already exclusive-filtered rung, so it never
selects a delegate outside `routing.exclusive`.

A sibling with no usage snapshot — the host lacks `provider_usage`, or the read failed —
is treated exactly as today: never preferred over, never penalised. When no sibling on a
rung has a snapshot, dispatch is byte-for-byte identical to the prior behaviour. Both
knobs are read live and apply on config reload, at board and project scope, like
`routing.exclusive`.

### Usage policy (keep an account under a target %)

`routing.usage_policy` is a list of rules that keep a named account's subscription usage
*under* a target percentage by opening matching cards on a specific delegate. It is the
lowest-precedence routing steer — a deliberate lever on top of the headroom preference
above, for when you want a particular account held below a line (cost control, a shared
quota, a reserved subscription) rather than just load-balanced:

```yaml
project_board:
  routing:
    usage_policy:
      - account: anthropic-oauth   # whose used-% to watch
        keep_under: 70             # when it is at/above this % used…
        prefer: codex              # …open on this delegate instead
        tiers: [standard]          # for cards at these tiers (omit ⇒ all tiers)
  coders:
    standard: [sonnet, codex]
  projects:
    app:
      repo: /path/to/app
      routing:
        usage_policy: []           # overrides the board value; [] disables it here
```

Each rule is `{account, keep_under, prefer, tiers}`. When a card's tier is in a rule's
`tiers` (a missing/empty `tiers` matches every tier) **and** the rule's `account` is at or
above `keep_under`% of its binding window used, the card opens on `prefer` instead of
today's choice — provided `prefer` is already in the rung (after exclusive filtering) and
eligible: not already spent this card, not down-marked, and not reported `usable: false`.
When headroom routing is enabled, `prefer` must also be below `routing.prefer_sibling_at`
(default 90% used) if its usage is known. This prevents a policy from moving back onto a
sibling the headroom preference just left. Unknown sibling usage does not disqualify it;
`routing.headroom: false` disables this threshold check, but keeps the eligibility checks above.
The first rule that fully applies wins. Account usage is read through the same
`graph.sdk.provider_usage` seam as the headroom preference. With `anthropic-oauth` at 75%
and the rule above, a standard card opens on `codex`; at 60% it uses today's choice.

**Precedence** (highest to lowest): `routing.exclusive` > publish gates > down/blocked
marks > headroom preference > `usage_policy`. A policy rule therefore never selects a
delegate outside `routing.exclusive` or outside the rung, never a down/blocked/spent
sibling, and never overrides exclusive mode or gates. An **unknown** account snapshot (the
host lacks `provider_usage`, or the read failed) means the rule does not fire, so dispatch
is byte-for-byte identical to the headroom behaviour above.

`usage_policy` is read live and applies on config reload at board and project scope, like
the other `routing` keys. A rule naming an unknown delegate or account, or a `keep_under`
outside `1`–`100`, is refused with a reason and leaves the current policy unchanged.
