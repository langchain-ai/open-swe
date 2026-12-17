Start or recover the visual comparison checklist for one approved app in this run.

- `app`: the app id in the review instructions.
- `surfaces`: before browsing, list distinct titles in priority order, one per page, tab and state.
  Omit to recover the existing plan without resetting progress.

Returns `success`, the absolute `checklist` path (one JSON object per line), the relative screenshot `directory`, and remaining `primary_pairs` and `extra_pairs` budgets based on completed pairs and individual blockers.
Edit each row in place, preserving its title.
Append newly discovered states; never drop planned ones.
`save_app_document` reads the finished checklist and its files, not a separate list in the report.
