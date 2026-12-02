"""The external-seam coverage ratchet.

Three fixes shipped GREEN and were inert, in one night, because each one's whole
purpose was to make an EXTERNAL system do something and each was validated only
against a mock of that system:

* **#353** — `review-clean-sha:<40-char sha>` is 57 characters; beads caps a label at 50
  and refuses the whole `br update`. The fake `_run` has no validator, so 1,650 tests
  passed while the pin could never be written and the card blocked.
* **#354** — `POST /check-runs` is GitHub-App-only and 403s under the board's PAT. The
  `gh` mock returned success, so the review verdict "published" to nothing, for a day.
* **#356** — `br update --claim` refuses a bead already assigned to somebody else, so a
  task assigned to a dispatch target livelocked. Again invisible to a fake `br`.

A mock proves the plugin's call SHAPE and its local branching. It cannot prove that a
real binary accepts the payload, that the configured credential holds the permission, or
that the provider behaves as assumed. For a function whose entire job is an external
effect, a mocked test is close to no test — and worse, it reports success.

This file does not create that coverage. It makes its ABSENCE impossible to add silently:

1. every function that shells an external system must be CLASSIFIED here, so a new
   external call site cannot land without someone stating how it is validated;
2. the UNCOVERED count is a RATCHET — it may fall, never rise. The lists below are a
   burndown, exactly like the `ignore_imports` contract in protoAgent core: remove from
   them, never add.

`REAL` means the function is exercised against the real binary/API in the integration
tier. `EXEMPT: <reason>` is for a seam where real coverage genuinely is not warranted —
state why. `UNCOVERED` is honest debt.

EXEMPT is not grantable by say-so: because it drops a seam from the ratchet, an exemption
is VERIFIED against the source. The only worktree seams that may be EXEMPT are the three
PR-lifecycle writes, and each must provably shell a fixture-destroying `gh pr` write
(`create` / `close` / `ready`) — a mutation that creates a new PR or consumes the pinned
permanently-open read fixture, so it needs a disposable sandbox repo to cover for real.
Symmetrically, no REAL seam may shell one of those writes. So a read cannot hide under
EXEMPT to dodge the ratchet, and a mock cannot pose as REAL while mutating real PR state.

And EXEMPT is not an escape FROM the ratchet either — it is a second, equally strict ratchet,
answering the exact review that flagged the UNCOVERED → EXEMPT move: dropping a seam from the
UNCOVERED count must not make its debt vanish. So `MAX_EXEMPT_WORKTREE` may only FALL (each
write flips to REAL the day a disposable sandbox repo is provisioned), never rise — a fourth
EXEMPT cannot be minted to dodge the uncovered-seam ratchet. And the exemption is backed by an
EXECUTABLE escape hatch: tests/test_worktree_pr_lifecycle_sandbox.py drives all three writes —
create, promote-draft, close — against a THROWAWAY sandbox repo through the real `gh`, dormant
(skipped) only until the operator sets PB_SANDBOX_REPO (with PB_REQUIRE_SANDBOX to enforce it).
So the gap the exemption records is one env var from closing, not a promise on paper, and a
regression that stops a seam issuing its `gh pr` write fails this contract now, not silently.
"""

from __future__ import annotations

import ast
import pathlib
import re

_ROOT = pathlib.Path(__file__).resolve().parent.parent

# ── the registry ────────────────────────────────────────────────────────────────────
# worktree.py — shells `gh` and `git`. The 11 LOCAL-git seams (no network, no credential)
# are exercised against a real git repo in tests/test_worktree_git.py — a temporary bare origin
# plus a clone, so `origin/<base>` and PR-branch resume resolve exactly as in production (#361,
# slice 1); #405's `unpublished_work`, `preserve_worktree` and their helpers the same way, in
# tests/test_stranded_work_405.py, and #427's `commits_ahead` and `own_worktree` in
# tests/test_salvage_427.py.
# The 12 read-dominant `gh`/GitHub seams are now exercised against a PINNED,
# permanently-open PR in tests/test_worktree_gh.py (#361, slice 2): CI sets PB_REQUIRE_GH=1 so an
# absent/unusable credential FAILS instead of skipping — the same posture that made the real-`br`
# tier catch #353/#356, applied to the read seams a mocked `_gh` was blind to (how #354 shipped).
#
# The 3 WRITE-lifecycle seams (open_pr / close_pr / _promote_adopted_draft) are classified EXEMPT
# (#361, slice 3), NOT UNCOVERED. Each mutates real PR lifecycle state — create a PR, close a PR,
# promote an adopted draft to ready — so a REAL tier could only run by creating and tearing down
# real PRs against a DISPOSABLE SANDBOX repository, and the operator's decision is not to provision
# that sandbox now. This is an honest gap, deliberately recorded, not mock confidence: these paths
# run REPEATEDLY in normal board operation (every delivery opens a PR, closes stale ones, promotes
# adopted drafts), so they ARE exercised in production. The residual weakness is therefore the
# FEEDBACK CHANNEL — a regression here surfaces as a blocked card / operator signal rather than red
# CI — not an absence of runtime execution. They are NOT mocked into a false REAL, and NO CI job
# creates/closes/promotes a PR in a production repository.
#
# EXEMPT does not remove these three from accountability — that was the review finding on the
# UNCOVERED → EXEMPT move. Two things keep them honest: (1) MAX_EXEMPT_WORKTREE is a SECOND ratchet
# that may only fall (each flips to REAL when a disposable sandbox is provisioned), so debt cannot be
# dissolved by relabelling; and (2) their exemption is backed by an EXECUTABLE escape hatch —
# tests/test_worktree_pr_lifecycle_sandbox.py drives all three against a THROWAWAY sandbox repo for
# real, dormant only until the operator sets PB_SANDBOX_REPO. The escape hatch's presence + coverage
# of each seam is itself asserted below, so the exemption is one env var from closing, not paper.
WORKTREE_SEAMS: dict[str, str] = {
    # #854: create_worktree drives these against a real bare origin + clone in
    # tests/test_fix_round_foreign_index_854.py (staged/unstaged foreign paths,
    # retained recovery work, and a pending board merge).
    # #880: the per-worktree base-branch push guard, against a real bare origin + clone
    # (refused base pushes, feature push + board publish, a develop base, the execute-task
    # scratch tree, husky-style core.hooksPath passthrough) in tests/test_base_branch_push_guard_880.py.
    "_repo_hooks_dir": "REAL",
    "install_base_push_guard": "REAL",
    "_card_paths": "REAL",
    "_dirty_paths": "REAL",
    "clear_foreign_changes": "REAL",
    # Board-owned recovery histories: tests/test_conflict_recovery_contract.py.
    "prepare_integration": "REAL",
    "finish_integration": "REAL",
    "refresh_integration_context": "REAL",
    # Deleted/unavailable feature remotes and published recovery resume use real
    # git in tests/test_conflict_recovery_contract.py.
    "_fetch_feature": "REAL",
    "_guard_published_rewind": "REAL",  # Real remote rewinds with local edits/staging/commits in the contract tests.
    "_unpublished_recovery": "REAL",
    "preserved_recovery_progress": "REAL",  # Real-Git restart/publication cases in test_conflict_recovery_contract.py.
    "_create_stranded_ref": "REAL",
    # Real git recovery in tests/test_shutdown_resume_stranded.py.
    "_stranded_save_parent": "REAL",
    "resume_stranded_worktree": "REAL",
    "stranded_resume_tree": "REAL",
    # #475: the leftover-candidate-branch seams, against real git in
    # tests/test_stale_candidate_branch_475.py.
    "_checked_out_branches": "REAL",
    "reap_candidate_branches": "REAL",
    "_find_marked_comment": "REAL",
    "marked_pr_comment_created_at": "REAL",  # Durable summon timestamp: tests/test_worktree_gh.py.
    "_promote_adopted_draft": (
        "EXEMPT: promotes a real adopted draft PR to ready — REAL coverage would need a disposable "
        "sandbox repo to hold that PR lifecycle state (operator chose not to provision one now). "
        "Run on every adopted-draft delivery in production; residual risk is delayed feedback via a "
        "blocked card / operator signal, not absent execution."
    ),
    "base_checkout_dirt": "REAL",
    # #456 / #459: the preflight's per-commit cache key and the path-scoped solve oracle's
    # changed-file read, both against a real git repo in tests/test_preflight_oracle_456_459.py.
    "changed_paths": "REAL",
    "checkout_head_sha": "REAL",
    "close_pr": (
        "EXEMPT: closes a real PR — REAL coverage would need a disposable sandbox repo to open and "
        "tear down that PR (operator chose not to provision one now). Run routinely in production; "
        "residual risk is delayed feedback via a blocked card / operator signal, not absent execution."
    ),
    "commit_worktree": "REAL",
    "commits_ahead": "REAL",
    "create_worktree": "REAL",
    "delete_remote_branch": "REAL",
    "fix_round_unchanged": "REAL",  # #476: real git (bare origin + clone), tests/test_fix_round_no_change_476.py
    "merge_pr": "REAL",
    "merged_state_worktree": "REAL",
    "open_pr": (
        "EXEMPT: creates a real PR — REAL coverage would need a disposable sandbox repo to hold the "
        "created PR (operator chose not to provision one now). Run on every delivery in production; "
        "residual risk is delayed feedback via a blocked card / operator signal, not absent execution."
    ),
    "origin_github_slug": "REAL",  # #452: real git remotes in tests/test_managed_project_452.py
    "origin_head_sha": "REAL",
    "own_worktree": "REAL",
    "post_or_update_pr_comment": "REAL",
    "post_review_status": "REAL",
    "pr_ci_status": "REAL",
    "pr_diff": "REAL",
    "pr_head_branch": "REAL",  # #716: pinned PR headRefName in tests/test_worktree_gh.py.
    "pr_head_sha": "REAL",
    "pr_risk_facts": "REAL",  # Body and file change types against GitHub in test_worktree_gh.py.
    "pr_hold_facts": "REAL",  # Real GitHub hold facts in test_worktree_gh.py.
    "_gh_write": "REAL",  # Disposable PR-label round trip in test_worktree_gh.py.
    "pr_identity": "REAL",  # #402: the pinned PR, tests/test_attach_pr_gh_402.py (the real-gh CI job)
    "pr_merge_info": "REAL",
    "pr_review_state": "REAL",  # #473: the external QA panel's verdict read, tests/test_worktree_gh.py
    "pr_unresolved_threads": "REAL",  # #495: the PR's unresolved review threads (gh api graphql), tests/test_worktree_gh.py
    "pr_state": "REAL",
    "pr_url_for_branch": "REAL",
    "promote_worktree": "REAL",
    "restore_worktree_environment": "REAL",  # Real git/index checks in test_promoted_worktree_environment.py.
    "prune_stale_worktrees": "REAL",
    # #512: the back-compat `read_review_status` no longer shells `gh` itself — it delegates to
    # the tri-state `read_review_status_result`, which is the real seam (covered end-to-end against
    # the pinned PR in tests/test_worktree_gh.py). So the seam detected by AST is the `_result`
    # function; `read_review_status` is a pure in-process wrapper and is no longer a seam.
    "read_review_status_result": "REAL",
    "rebase_onto_base": "REAL",
    "refresh_base_checkout": "REAL",  # #452: real bare origin + clone in tests/test_base_refresh_452.py
    # bd-z4jw6: the off-base recovery sweep's three LOCAL-git seams — read the current branch,
    # gather the switch-safety facts, and switch a checkout back onto its base — all against a
    # real bare origin + clone in tests/test_preflight_off_base_checkout.py.
    "checkout_branch": "REAL",
    "off_base_checkout": "REAL",
    "switch_base_checkout": "REAL",
    "origin_branch_exists": "REAL",  # #790: real bare origin in tests/test_shared_base_checkout_790.py.
    "remove_worktree": "REAL",
    "repo_slug": "REAL",
    "preserve_worktree": "REAL",
    "stage_all": "REAL",
    "_tree_status": "REAL",
    "_unique_commits": "REAL",
    # The release-freeze reads (release_freeze.py): `remote_branches` against a real bare
    # origin (plain git), `open_pr_heads` / `active_workflow_runs` against real GitHub in the
    # real-gh job — all in tests/test_publish_gate_real.py.
    "active_workflow_runs": "REAL",
    "open_pr_heads": "REAL",
    "remote_branches": "REAL",
    "untagged_release_head": "REAL",
    # #487: rerun a red PR's failed Actions jobs once before a fix round — a real
    # `gh run rerun --failed` against the pinned, deliberately failed fixture run
    # (PB_GH_FIXTURE_FAILED_RUN) in tests/test_publish_gate_real.py.
    "rerun_failed_ci": "REAL",
}

# gates.py — publish gates (`waits_for`). Two seams reach the outside: `_http_get_json`
# (the npm registry) and `_gh_json` (`gh api`). Every evaluator that calls one is REAL:
# tests/test_publish_gate_real.py drives each against the live registry / GitHub —
# `eval_npm` under PB_REQUIRE_NPM, `eval_release` / `eval_pr` under the real-gh tier's
# PB_REQUIRE_GH — in the CI job that has both (the `test (real gh)` job).
GATES_SEAMS: dict[str, str] = {
    "_anchor_sha": "REAL",  # a card's merged PR → merge commit (real gh, a merged plugin PR)
    "_pr_for_card_branch": "REAL",  # another board's card → its PR by feat/<fid>-* branch (real gh, #449)
    "_contains": "REAL",  # compare/<anchor>...<commit> (real protoContent tags, both directions)
    "_packument": "REAL",  # the live registry (is-number, @protolabsai/ui)
    "_release_versions": "REAL",  # every page of real releases (protoContent's per-package tags)
    "_tag_commit": "REAL",  # annotated changesets tag → commit (real protoContent)
    "eval_pr": "REAL",
    "eval_release": "REAL",
}
MAX_UNCOVERED_GATES = 0

# project_registry.py — writes the host's config through `HOST.apply_settings` (the board's
# own `project_board.projects` map and, since #452, the host's ADR 0095 `projects:` registry
# in the same patch). The plugin suite is HOST-FREE, so there is no real host to write to in
# CI: `_apply_registry` is exercised against `apply_like_host` (tests/test_project_registry.py),
# a fake that reproduces `graph.config_io.apply_updates_to_yaml`'s merge rules (member maps
# merge, `None` deletes, a top-level list is assigned wholesale) and is itself checked
# against the real host function by tests/test_host_apply_conformance.py when protoAgent is
# importable (skipped in CI). That is a fake at an external seam — the #408 shape — so it is
# classified UNCOVERED, honestly, and ratcheted like the others.
HOST_SEAMS: dict[str, str] = {
    "_apply_registry": "UNCOVERED",
}
MAX_UNCOVERED_HOST = 1

# store.py — shells `br`. This is the strong tier: CI runs a real pinned binary across
# a version matrix (0.1.23 / 0.2.16 / 0.7.6) with PB_REQUIRE_BR=1 so an absent binary
# FAILS rather than skips. #353 and #356 were both caught by adding to it.
STORE_SEAMS: dict[str, str] = {
    "_cancel_feature": "REAL",  # #717: guarded cancellation and audit reason, real br in test_idempotent_create_717.py.
    "_close_then_strip_stale": "REAL",  # Close with timeout re-read before terminal cleanup.
    "_strip_terminal_stale": "REAL",  # Best-effort terminal label cleanup.
    "_create": "UNCOVERED",
    "_create_feature": "REAL",  # create_feature's body, run under the hot-file chain lock; real `br` (test_card_authoring_455.py)
    "_find_by_external_ref": "UNCOVERED",
    "_open_blockers": "REAL",
    "_prepare_ready": "UNCOVERED",
    "_show_by_id": "REAL",  # #401: live_cards' detail reads, real `br` (test_work_snapshot_review_401.py)
    "add_dependency": "REAL",
    "_handle_export_conflict": "REAL",  # the post-upgrade re-export over a br 0.2.16 store fixture, real `br` (tests/test_integration.py)
    "archive_stale": "REAL",  # #793: age + count cap through real `br` (tests/test_store.py)
    "attach_pr": "REAL",  # #402: every shape through real `br` in tests/test_attach_pr_402.py
    "block_from_review": "REAL",  # #401 review: real `br` in tests/test_work_snapshot_review_401.py
    "bounce_ci_fail": "UNCOVERED",
    "claim": "REAL",
    "claim_next_ready": "REAL",
    "claim_task": "REAL",
    "clear_blocked": "REAL",  # #401: real `br` in tests/test_stale_blocked_class_401.py
    "clear_budgets": "REAL",
    "clear_verified_candidate": "UNCOVERED",
    "clear_stranded_work": "REAL",  # Real br in tests/test_shutdown_resume_stranded.py.
    "comment": "UNCOVERED",
    "create_from_plan": "UNCOVERED",
    "delete_feature": "UNCOVERED",
    "escalate": "REAL",
    "feature_comments": "UNCOVERED",
    "flag_blocked": "REAL",
    "get_feature": "REAL",
    "idempotency_rows": "REAL",  # #717: durable all-state key lookup, real br in test_idempotent_create_717.py.
    "list_features": "REAL",
    "live_cards": "REAL",  # #401 review: the snapshot's light read, real `br` (test_work_snapshot_review_401.py)
    "mark_designing": "UNCOVERED",
    "mark_ready": "REAL",
    "open_review": "REAL",
    "raw_features_with_comments": "REAL",
    "ready_queue": "REAL",
    "record_attempt": "UNCOVERED",
    "record_budget": "REAL",
    "record_delivery": "REAL",
    "record_fix_feedback_delivery": "REAL",  # Real br receipt + restart/no-replay in test_requeue_feedback_durable_757.py.
    "record_work_location": "REAL",  # #572: real beads restart roundtrip in tests/test_work_locations.py
    "record_gens_spent": "REAL",
    "record_merged_verified": "REAL",
    "record_pr_url": "REAL",  # #398: through real `br` in tests/test_requeue_under_drive_398.py
    "record_review_bounce": "REAL",  # #473: the head stamp + comment, real `br` in tests/test_external_review_473.py
    "record_ci_rerun": "REAL",  # #487: the rerun stamp, real `br` in tests/test_ci_rerun_487.py
    "record_external_result": "REAL",  # #767: the signed-result stamp, real `br` in tests/test_external_result_stamp_767.py
    "record_reviewed_head": "UNCOVERED",
    "record_gh_merge_hold": "REAL",  # Ownership marker round trip in test_integration.py.
    "record_board_draft": "REAL",  # #691: set/clear through real `br` in tests/test_draft_until_review_691.py
    "request_decomposition": "REAL",
    "record_verification": "REAL",
    "record_verified_candidate": "REAL",
    "record_stranded_work": "REAL",  # Real br in tests/test_shutdown_resume_stranded.py.
    "release_merge_hold": "REAL",  # #532: label drop + audit comment, real `br` in tests/test_integration.py
    "release_worktree_hold": "REAL",  # #754: label drop + audit comment, real `br` in tests/test_integration.py; ordering/no-op rules in tests/test_worktree_hold_store_754.py
    "remove_dependency": "UNCOVERED",
    "requeue": "REAL",
    "set_merge_hold": "REAL",  # #532: label add + audit comment, real `br` in tests/test_integration.py
    "set_worktree_hold": "REAL",  # #754: audit comment + label add, real `br` in tests/test_integration.py; ordering/no-op rules in tests/test_worktree_hold_store_754.py
    "record_branch_slug": "REAL",  # #716: durable, write-once labels through real br in test_branch_identity_716.py.
    "set_requirements": "UNCOVERED",
    "set_review_substate": "REAL",
    "update_feature": "REAL",
}

# The ratchet. These are the counts at the moment the contract was introduced; a change
# that raises either number fails this file. Lower them as coverage lands. worktree.py fell
# 15 → 3 when the 12 read-dominant `gh` seams landed real coverage (#361, slice 2), then 3 → 0
# when the last 3 write-lifecycle seams were classified EXEMPT (#361, slice 3): every worktree
# seam is now REAL or an honestly-recorded EXEMPT, so the worktree UNCOVERED floor is 0 and a
# newly-added UNCOVERED worktree seam fails this file outright.
MAX_UNCOVERED_WORKTREE = 0
MAX_UNCOVERED_STORE = 14

# The EXEMPT ratchet. An EXEMPT drops a seam from MAX_UNCOVERED_WORKTREE, so EXEMPT must itself be
# bounded or the label would let real debt vanish (the review finding on the UNCOVERED → EXEMPT
# move). Exactly the three PR-lifecycle writes are EXEMPT today; this floor may only FALL as each
# flips to REAL when a disposable sandbox repo is provisioned — never rise. A fourth EXEMPT fails
# this file just as loudly as a new UNCOVERED one would.
MAX_EXEMPT_WORKTREE = 3


def _external_seams(path: str, callees: set[str], skip_prefix: tuple[str, ...] = ()) -> set[str]:
    """Every function in ``path`` that reaches an external system, by AST — not by name
    convention, so a seam cannot hide behind a rename."""
    tree = ast.parse((_ROOT / path).read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name in callees or node.name.startswith(skip_prefix):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                name = getattr(sub.func, "id", None) or getattr(sub.func, "attr", None)
                if name in callees:
                    found.add(node.name)
                    break
    return found


# The fixture-destroying `gh pr` write subcommands — the ones that either CREATE a brand-new PR
# or CONSUME / flip the pinned, permanently-open PR the real-`gh` read tier (#361, slice 2) runs
# against. They cannot be exercised against that shared read fixture the way `merge_pr` can: branch
# protection REFUSES `gh pr merge` on the pinned PR, so merge_pr runs for real and leaves the fixture
# intact (that is exactly why merge_pr stays REAL and `merge` is deliberately NOT in this set). These
# three are the only writes that would need a DISPOSABLE SANDBOX repo to cover for real — which is
# why they, and only they, are EXEMPT.
_FIXTURE_DESTROYING_PR_WRITES = {"create", "close", "ready"}


def _gh_pr_subcommands(func_name: str) -> set[str]:
    """Every ``gh pr <sub>`` subcommand ``worktree.<func_name>`` shells with LITERAL leading args,
    by AST. This ties an EXEMPT classification to what the code ACTUALLY does rather than to an
    author's comment: a seam cannot be dropped from the ratchet as EXEMPT unless its source really
    issues a PR-lifecycle write, and a seam kept REAL cannot quietly start issuing one."""
    tree = ast.parse((_ROOT / "worktree.py").read_text())
    subs: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name != func_name:
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            if (getattr(sub.func, "id", None) or getattr(sub.func, "attr", None)) != "_gh":
                continue
            literals = [a.value for a in sub.args if isinstance(a, ast.Constant)]
            if len(literals) >= 2 and literals[0] == "pr":
                subs.add(literals[1])
    return subs


def _classify(registry: dict[str, str], found: set[str], module: str) -> None:
    missing = sorted(found - set(registry))
    assert not missing, (
        f"{module}: {len(missing)} external seam(s) are not classified in the coverage "
        f"registry: {missing}. A function that shells an external system must declare how "
        f"it is validated — REAL (exercised against the real binary/API in the integration "
        f"tier), or 'EXEMPT: <why not>'. Marking it UNCOVERED is allowed and honest, but it "
        f"counts against the ratchet below, which may not rise."
    )
    stale = sorted(set(registry) - found)
    assert not stale, (
        f"{module}: the registry names {len(stale)} function(s) that no longer reach an "
        f"external system: {stale}. Drop them — a stale entry inflates the ratchet's "
        f"headroom and lets real debt in unnoticed."
    )


def test_every_worktree_external_seam_is_classified():
    _classify(WORKTREE_SEAMS, _external_seams("worktree.py", {"_gh", "_git"}, ("_git",)), "worktree.py")


def test_every_gates_external_seam_is_classified():
    _classify(GATES_SEAMS, _external_seams("gates.py", {"_http_get_json", "_gh_json"}), "gates.py")


def test_gates_seams_are_all_covered_and_the_real_tier_cannot_skip_in_ci():
    """The publish-gate evaluators exist ONLY to read npm / GitHub, so a mocked test is
    the #353 shape. None may be UNCOVERED, the real tier must be gated by env the CI job
    sets (an absent registry/credential FAILS there), and CI must run the file."""
    assert sum(1 for v in GATES_SEAMS.values() if v == "UNCOVERED") <= MAX_UNCOVERED_GATES == 0
    tier = (_ROOT / "tests" / "test_publish_gate_real.py").read_text()
    for name in GATES_SEAMS:
        assert f"gates.{name}(" in tier, f"{name} is REAL but the real tier never calls gates.{name}("
    for name in (
        "remote_branches",
        "open_pr_heads",
        "active_workflow_runs",
        "untagged_release_head",
        "rerun_failed_ci",
    ):
        assert f"worktree.{name}(" in tier, f"{name} is REAL but the real tier never calls worktree.{name}("
    assert "PB_REQUIRE_NPM" in tier and "PB_REQUIRE_GH" in tier
    ci = (_ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "tests/test_publish_gate_real.py" in ci and "PB_REQUIRE_NPM" in ci
    # #487: the rerun seam needs its pinned failed run and a token that may rerun it.
    assert "PB_GH_FIXTURE_FAILED_RUN" in tier and "PB_GH_ALLOW_WRITES" in tier
    assert "PB_GH_FIXTURE_FAILED_RUN: ${{ vars.PB_GH_FIXTURE_FAILED_RUN }}" in ci and "actions: write" in ci


def _host_config_writers(path: str) -> set[str]:
    """Every function in ``path`` that CALLS ``HOST.apply_settings`` — directly, or handed to
    ``asyncio.to_thread`` (the seam is heavy, so that is how it is called). A guard such as
    ``HOST.apply_settings is None`` is not a call and does not count."""
    found: set[str] = set()
    for node in ast.walk(ast.parse((_ROOT / path).read_text())):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            targets = [sub.func, *sub.args]
            if any(isinstance(t, ast.Attribute) and t.attr == "apply_settings" for t in targets):
                found.add(node.name)
                break
    return found


def test_every_host_config_seam_is_classified():
    _classify(HOST_SEAMS, _host_config_writers("project_registry.py"), "project_registry.py")


def test_every_store_external_seam_is_classified():
    _classify(STORE_SEAMS, _external_seams("store.py", {"_run"}), "store.py")


def test_uncovered_seams_never_increase():
    """The ratchet. Uncovered external seams are debt we can pay down but must not add to.

    If this fails on a change that ADDS a seam: give it real coverage, or justify an
    EXEMPT. If it fails because you covered one: lower the constant, that is the point."""
    w = sum(1 for v in WORKTREE_SEAMS.values() if v == "UNCOVERED")
    s = sum(1 for v in STORE_SEAMS.values() if v == "UNCOVERED")
    assert w <= MAX_UNCOVERED_WORKTREE, (
        f"worktree.py uncovered external seams rose to {w} (ratchet: {MAX_UNCOVERED_WORKTREE}). "
        "Every one of these is a function whose only job is an external effect, validated "
        "solely against a mock of that effect — the shape that shipped #353, #354 and #356."
    )
    assert s <= MAX_UNCOVERED_STORE, f"store.py uncovered external seams rose to {s} (ratchet: {MAX_UNCOVERED_STORE})"
    h = sum(1 for v in HOST_SEAMS.values() if v == "UNCOVERED")
    assert h <= MAX_UNCOVERED_HOST, (
        f"project_registry.py uncovered host-config seams rose to {h} (ratchet: {MAX_UNCOVERED_HOST})"
    )


def test_exempt_worktree_seams_are_a_ratchet_that_only_falls():
    """The direct answer to the review finding: reclassifying a seam UNCOVERED → EXEMPT drops it
    from ``MAX_UNCOVERED_WORKTREE``, so without a second bound the label would be a blank cheque
    that makes real debt vanish and lets a regression in opening/closing/promoting a PR pass green.

    EXEMPT is therefore itself ratcheted. The count may FALL — each PR-lifecycle write flips to REAL
    the day a disposable sandbox repo is provisioned — but NEVER rise: a fourth EXEMPT cannot be
    minted to escape the uncovered-seam ratchet, and fails this file exactly as a new UNCOVERED seam
    would."""
    e = sum(1 for v in WORKTREE_SEAMS.values() if v.startswith("EXEMPT: "))
    assert e <= MAX_EXEMPT_WORKTREE, (
        f"worktree.py EXEMPT external seams rose to {e} (ratchet: {MAX_EXEMPT_WORKTREE}). EXEMPT is "
        f"tracked debt, not a way out of the ratchet: it may only fall (a write flips to REAL when a "
        f"disposable sandbox repo is provisioned), never rise. Give the new seam REAL coverage."
    )


def test_worktree_coverage_contract_is_64_real_3_exempt_0_uncovered():
    """The worktree coverage contract after #854: 64 REAL, 3 EXEMPT, 0 UNCOVERED — 23 at
    #361; `pr_identity` joined REAL with #402; the 25th to 28th are #405's stranded-work seams
    (``preserve_worktree`` and the helpers ``unpublished_work`` reads through: ``_tree_status``,
    ``_unique_commits``, ``_create_stranded_ref``), exercised against real git in
    tests/test_stranded_work_405.py; and the 29th and 30th #427's ``commits_ahead`` and
    ``own_worktree``, in tests/test_salvage_427.py; the 31st to 34th the release-freeze reads
    (``remote_branches``, ``open_pr_heads``, ``active_workflow_runs``,
    ``untagged_release_head``), in tests/test_publish_gate_real.py; the 35th and 36th
    ``checkout_head_sha`` (#456) and ``changed_paths`` (#459), in
    tests/test_preflight_oracle_456_459.py; the 37th and 38th #452's
    ``origin_github_slug`` and ``refresh_base_checkout``, against real git remotes in
    tests/test_managed_project_452.py and tests/test_base_refresh_452.py; the 39th #473's
    ``pr_review_state`` (the external QA panel's verdict read), against the pinned PR in
    tests/test_worktree_gh.py; the 40th #476's ``fix_round_unchanged``, against real git in
    tests/test_fix_round_no_change_476.py; the 41st and 42nd #475's ``_checked_out_branches`` and
    ``reap_candidate_branches``, against real git in tests/test_stale_candidate_branch_475.py; the
    43rd #487's ``rerun_failed_ci``, a real ``gh run rerun --failed`` of the pinned failed fixture
    run in tests/test_publish_gate_real.py; the 44th #495's ``pr_unresolved_threads`` (the PR's
    unresolved review threads, a ``gh api graphql`` read), against the pinned PR in
    tests/test_worktree_gh.py.

    Every worktree seam is exercised against the real binary/API (REAL) EXCEPT the three PR-lifecycle
    WRITES — open_pr / close_pr / _promote_adopted_draft — which are honestly EXEMPT: each creates,
    closes or promotes a real PR, so making it REAL would require a disposable sandbox repository the
    operator has chosen not to provision now. That is a recorded gap, not mock confidence — these
    paths run on every delivery in production, so the residual risk is delayed feedback (a blocked
    card / operator signal) rather than red CI, NOT an absence of execution. No mocked test is
    relabeled REAL and no CI job creates/closes/promotes a PR in a production repo."""
    # The 45th–47th seams prepare, refresh, and finish real recovery histories in
    # tests/test_conflict_recovery_contract.py.
    # The 48th–49th fetch feature refs and detect unpublished
    # recovery against real git in that same test module.
    # The 50th guards published ancestry after real remote rewinds in that module.
    # The 51st proves preserved resolution progress against real PR history on restart.
    # The 52nd restores promoted environments with real Git index checks and setup commands.
    # The 53rd reads durable summon creation times against real GitHub in test_worktree_gh.py.
    # The 54th–56th are bd-z4jw6's off-base recovery seams — `checkout_branch`,
    # `off_base_checkout`, `switch_base_checkout` — all LOCAL git, exercised against a real
    # bare origin + clone in tests/test_preflight_off_base_checkout.py.
    # The 57th–59th recover stranded work against real git in test_shutdown_resume_stranded.py.
    # The 60th checks live origin branches in test_shared_base_checkout_790.py.
    # The 61st reads the PR head branch against real GitHub in test_worktree_gh.py (#716).
    # The 62nd–64th classify and clear foreign fix-round paths against real Git in
    # tests/test_fix_round_foreign_index_854.py.
    # The 67th–68th install and re-sync #880's base-branch push guard against a real bare
    # origin + clone in tests/test_base_branch_push_guard_880.py.
    # The 69th reads risk evidence against real GitHub in test_worktree_gh.py.
    real = sorted(k for k, v in WORKTREE_SEAMS.items() if v == "REAL")
    exempt = sorted(k for k, v in WORKTREE_SEAMS.items() if v.startswith("EXEMPT: "))
    uncovered = sorted(k for k, v in WORKTREE_SEAMS.items() if v == "UNCOVERED")

    assert exempt == ["_promote_adopted_draft", "close_pr", "open_pr"], (
        "the ONLY worktree seams that may be EXEMPT are the three PR-lifecycle writes "
        "(open_pr / close_pr / _promote_adopted_draft); every other worktree seam must be REAL. "
        f"Got EXEMPT={exempt}"
    )
    assert len(real) == 69, f"expected 69 REAL worktree seams, got {len(real)}: {real}"
    assert len(exempt) == 3, f"expected 3 EXEMPT worktree seams, got {len(exempt)}: {exempt}"
    assert uncovered == [], (
        f"no worktree seam may remain UNCOVERED after #361 S3 (MAX_UNCOVERED_WORKTREE=0): {uncovered}"
    )
    assert MAX_UNCOVERED_WORKTREE == 0
    assert MAX_EXEMPT_WORKTREE == 3

    # Each exemption must record WHY it cannot be REAL (a disposable sandbox repo for real PR state)
    # AND that the gap is feedback latency, not missing production execution — so the exemption stays
    # honest and can never be read as "this path is untested/unused".
    for name in exempt:
        reason = WORKTREE_SEAMS[name]
        assert "sandbox" in reason.lower(), (
            f"{name}: an EXEMPT PR-lifecycle write must state it needs a disposable sandbox "
            f"repository (it creates/changes real PR state); got {reason!r}"
        )
        assert "production" in reason.lower(), (
            f"{name}: the exemption must record that this path runs in production (the gap is "
            f"delayed feedback, not absent execution); got {reason!r}"
        )


def test_exempt_worktree_seams_really_perform_a_pr_lifecycle_write():
    """The exemption is verified against the SOURCE, not taken on the author's word.

    An EXEMPT classification drops a seam from the uncovered-seam ratchet, so it must not be
    grantable by assertion alone — that is precisely the reviewer's worry (a regression in a
    merely-asserted-exempt seam leaves the contract green). Here every EXEMPT worktree seam must
    provably shell a fixture-destroying `gh pr` write (create / close / ready): a mutation that
    creates a new PR or consumes the pinned permanently-open PR the real-`gh` read tier runs
    against, so it genuinely needs a disposable sandbox repo to cover for real. A plain read seam
    therefore CANNOT be mislabeled EXEMPT to dodge the ratchet — its source issues no such write
    and this test fails."""
    exempt = sorted(k for k, v in WORKTREE_SEAMS.items() if v.startswith("EXEMPT: "))
    assert exempt, "expected at least one EXEMPT worktree seam to verify"
    for name in exempt:
        writes = _gh_pr_subcommands(name) & _FIXTURE_DESTROYING_PR_WRITES
        assert writes, (
            f"{name} is classified EXEMPT but its source shells no fixture-destroying `gh pr` write "
            f"(create/close/ready). An EXEMPT that removes a seam from the ratchet must be a real "
            f"PR-lifecycle mutation needing a disposable sandbox repo — not a read hiding behind the "
            f"label. Give it REAL coverage or reclassify it honestly."
        )


def test_exempt_pr_writes_are_backed_by_an_executable_sandbox_lifecycle_test():
    """The review's remedy, made concrete and enforced. An EXEMPT PR-lifecycle write is honest only
    if the disposable-sandbox lifecycle test that WOULD cover it for real actually EXISTS and drives
    it — otherwise the exemption is a paper promise, and a regression in opening / closing / promoting
    a PR leaves the coverage contract green (the reviewer's exact worry).

    ``tests/test_worktree_pr_lifecycle_sandbox.py`` is that escape hatch: it shells the real `gh`
    against a THROWAWAY sandbox repo to create, promote and close real PRs through the three seams,
    dormant (skipped) only until the operator sets ``PB_SANDBOX_REPO`` (and enforces it with
    ``PB_REQUIRE_SANDBOX``) — the provisioning decision the exemption records. This test asserts the
    escape hatch is present, gates on those env vars, and exercises EACH EXEMPT seam BY NAME, so
    deleting or hollowing it fails the contract rather than silently re-opening the gap. Iterating
    over the live EXEMPT set (not a hard-coded list) keeps the two in lockstep automatically."""
    exempt = sorted(k for k, v in WORKTREE_SEAMS.items() if v.startswith("EXEMPT: "))
    assert exempt, "expected at least one EXEMPT worktree seam whose escape hatch to verify"
    src = (_ROOT / "tests" / "test_worktree_pr_lifecycle_sandbox.py").read_text()
    assert "PB_SANDBOX_REPO" in src and "PB_REQUIRE_SANDBOX" in src, (
        "the disposable-sandbox lifecycle tier must gate on PB_SANDBOX_REPO (provision) and "
        "PB_REQUIRE_SANDBOX (enforce) so it stays dormant until the operator provisions the sandbox — "
        "an EXEMPT must never quietly become a tier that mutates a live repo on every run"
    )
    for name in exempt:
        assert f"worktree.{name}(" in src, (
            f"{name} is EXEMPT but the disposable-sandbox lifecycle test does not exercise "
            f"worktree.{name}(). An exemption must be backed by the executable escape hatch that "
            f"covers it for real, not by its classification comment alone — add the seam to "
            f"tests/test_worktree_pr_lifecycle_sandbox.py or reclassify it honestly."
        )


def test_no_real_worktree_seam_creates_closes_or_promotes_a_pr():
    """The other half of the invariant, and the direct answer to the ratchet-goes-green risk: no
    seam classified REAL may shell a fixture-destroying `gh pr` write. If a REAL seam ever starts
    to create / close / ready a PR, one of two things is true — it now needs the sandbox (→ EXEMPT),
    or a mock is being passed off as REAL against real PR-lifecycle state (acceptance r4) — and both
    must fail LOUDLY here rather than leave the coverage contract green. `merge_pr` stays REAL
    precisely because branch protection REFUSES `gh pr merge` on the pinned fixture, so it runs for
    real without consuming it; `merge` is intentionally excluded from the fixture-destroying set."""
    for name, value in WORKTREE_SEAMS.items():
        if value != "REAL":
            continue
        writes = _gh_pr_subcommands(name) & _FIXTURE_DESTROYING_PR_WRITES
        assert not writes, (
            f"{name} is classified REAL but its source shells a fixture-destroying `gh pr` write "
            f"{sorted(writes)}, which cannot be covered against the shared real-`gh` read fixture. "
            f"Either it now needs a disposable sandbox repo (reclassify EXEMPT) or a mock is posing "
            f"as REAL — neither may leave this contract green."
        )


def test_registry_values_are_wellformed():
    for name, value in {**WORKTREE_SEAMS, **STORE_SEAMS, **GATES_SEAMS, **HOST_SEAMS}.items():
        assert value == "REAL" or value == "UNCOVERED" or value.startswith("EXEMPT: "), (
            f"{name}: {value!r} is not a valid classification. Use REAL, UNCOVERED, or "
            f"'EXEMPT: <reason>' — an exemption without a stated reason is not one."
        )


def test_the_real_tier_actually_runs_against_a_real_binary():
    """The registry's REAL entries are only worth anything if the integration tier is not
    silently skipped. CI sets PB_REQUIRE_BR=1 so an absent `br` FAILS the run (#136)."""
    integ = (_ROOT / "tests" / "test_integration.py").read_text()
    assert "PB_REQUIRE_BR" in integ
    assert re.search(r"requires_br\s*=\s*pytest\.mark\.skipif", integ)


def test_the_real_gh_tier_actually_runs_against_real_github():
    """The `gh`/GitHub REAL entries (#361, slice 2) carry the same guard as the `br` tier: the
    real-GitHub seam tests must be gated by a `requires_gh` skipif AND CI must set PB_REQUIRE_GH=1
    so an absent/unusable credential FAILS rather than silently skipping — the failure mode that
    let #354 (a PAT that cannot POST /check-runs) ship green. Without both, the 12 REAL `gh`
    classifications above would be as inert as the mock they replaced.

    The read seams must also run on EVERY CI path, not just same-repo PRs: the two writes gate on
    `requires_gh_write` / PB_GH_ALLOW_WRITES (set only where GITHUB_TOKEN is write-capable) so the
    read seams still run on fork PRs and pushes. Without that split the whole job had to be gated
    off wherever a write was impossible — which is how the tier was BYPASSED for fork PRs and
    unpinned pushes, leaving these REAL classifications uncovered on those paths."""
    tier = (_ROOT / "tests" / "test_worktree_gh.py").read_text()
    assert "PB_REQUIRE_GH" in tier
    assert re.search(r"requires_gh\s*=\s*pytest\.mark\.skipif", tier)
    # Reads run everywhere; only the writes gate on a write-capable token. This split is what lets
    # the CI job run unconditionally instead of being bypassed where writes are impossible.
    assert re.search(r"requires_gh_write\s*=\s*pytest\.mark\.skipif", tier), (
        "the two write seams must gate on a separate `requires_gh_write` skipif so the read seams "
        "still run on fork PRs / pushes (a read-only token) rather than bypassing the whole tier"
    )
    assert "PB_GH_ALLOW_WRITES" in tier
    ci = (_ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "PB_REQUIRE_GH" in ci, "CI must set PB_REQUIRE_GH=1 on the real-GitHub job (r2)"
    assert "PB_GH_ALLOW_WRITES" in ci, (
        "CI must gate the write seams behind PB_GH_ALLOW_WRITES so the read seams run on every path "
        "(fork PRs / pushes) instead of the whole real-GitHub job being bypassed there"
    )


def test_the_452_worktree_seams_are_exercised_against_real_git_by_name():
    """``origin_github_slug`` and ``refresh_base_checkout`` are REAL because their tier files
    drive them against real git (remotes; a bare origin + clone). Hollowing either file out
    must fail here rather than leave the classification standing on nothing."""
    for name, path in (
        ("origin_github_slug", "tests/test_managed_project_452.py"),
        ("refresh_base_checkout", "tests/test_base_refresh_452.py"),
    ):
        src = (_ROOT / path).read_text()
        assert f"worktree.{name}(" in src, f"{name} is REAL but {path} never calls worktree.{name}("
        assert "subprocess" in src and '"git"' in src, f"{path} must build its repos with real git"
