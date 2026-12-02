- Coder PR summaries now request intent, one-way/two-way undo cost, cleanup status,
  and manual verification in a fixed order. A pure `summary_fields` helper parses
  these optional lines for future consumers; missing fields do not block PRs or
  change existing PR-body and control-marker handling.
