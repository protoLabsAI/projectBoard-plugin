A task can no longer close to `done` silently (#880). When a task has an empty deliverable
and at least one open requirement, `mark_done` (and so `board_mark_done` and
`POST /features/{id}/done`) refuses unless a reason is given. The refusal names the empty
deliverable and the open requirement ids. With a reason, the reason is written to the card
as a comment before the close. If that comment fails, the card stays where it was instead of
closing with no trail. A merged PR that closes such a task records the PR URL and the open
requirement ids as a comment before the close. Deliver-then-verify, tasks with a
deliverable, and regular features are unchanged.
