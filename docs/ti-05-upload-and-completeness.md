# TI-05 - Robust uploads and result completeness

Date: 21 December 2026 (Asia/Kolkata). Agent: MiniMax Code (scoped test/UI slice).
Base: `codex/ti-02a-integrity` at `3d9e188` (TI-02A draft PR #3), which stacks on
`feat/phase-0a-baseline` at `e2ab456` (PR #2, open and not merged).

## Scope

In: CSV/XLSX/XLS upload validation and error surfacing, content-identity
replacement, result completeness (returned rows versus total rows) in the UI, in
the agent summary and in the audit log, and the missing-discount ingestion crash.

Out: SQL execution policy (TI-03), session isolation (TI-04), header
normalization, real `.xls` fixture coverage, Oracle work, and any provider or
frontend change.

## Upload behaviour

`core/upload_service.py` owns every upload decision; `app.py` only renders the
outcome. The service imports no Streamlit code, reads no credentials and makes
no network call, so the decisions are testable offline.

| Input | Outcome |
|---|---|
| unsupported extension | rejected, `unsupported_type` |
| empty file | rejected, `empty_file` |
| larger than 15 MB | rejected, `too_large` |
| invalid UTF-8 | rejected, `invalid_encoding` |
| malformed CSV | rejected, `malformed_csv` |
| unreadable workbook | rejected, `malformed_excel` |
| `.xls` without xlrd | rejected, `missing_xls_dependency` |
| header row only, or no columns | rejected, `empty_table` |
| identical bytes to the loaded file | skipped, nothing reprocessed |
| changed bytes under an identical filename | reloaded, dataset replaced |

Rejection messages are fixed, actionable strings. They never contain a
traceback, file content, a path, or an environment value. Uploaded filenames are
HTML-escaped and stripped of Markdown control characters before rendering, so a
crafted file name cannot inject markup into the interface.

### Failure handling

The content fingerprint describes the **active** dataset, not the last uploaded file.
Switching back to the built-in benchmark clears it, so re-uploading a file that is no
longer active loads it again instead of being skipped as already loaded.

A rejected or failed upload never registers a table. The semantic index is
built before any session state is written, and a failure during registration
drops the partially created table and clears the active dataset, so no stale or
partial state survives and a later retry starts clean.

## Result completeness

`DatabaseEngine.execute_sql_detailed()` returns a `QueryResult` carrying
`returned_rows`, `total_rows` (only when the count is actually known),
`truncated`, `row_limit` and `is_complete`. `execute_sql()` keeps its previous
signature and behaviour for existing callers.

- The SQL tool states "5,000 of 5,001 rows returned ... the returned row set is
  INCOMPLETE" and notes that aggregate values are computed over the complete
  table.
- The artifact store keeps the metadata of the displayed rows separate from the
  metadata of the last tool call, so a statistics call that runs after the SQL
  query cannot make a truncated row set look complete. The interface and the
  audit log read the metadata of the rows they actually show.
- The statistics tools fetch the complete column, so a correlation or a
  distribution is never computed from a truncated preview.
- The chart tool reports when the chart was built from a partial row set. When it
  falls back to its 2,000-row sample, it measures the real table size first, so a
  sample is never presented as a complete table.
- The interface shows a warning whenever the last result was incomplete.
- `query_history` records `returned_rows`, `total_rows` and `result_truncated`.
  The migration is additive: existing databases keep their rows and columns.

## Missing-discount ingestion repair

`register_dataframe` no longer calls `.astype()` on the scalar `0.0` when the
source has no `discount_pct` column. The strict expected failure
`test_revenue_without_discount_column` was converted into a real regression
test in `tests/offline/test_ingestion.py`, and its entry was removed from
`tests/offline/test_limitation_registry.py`, which is the removal procedure that
file documents: "Remove an entry only alongside its reviewed fix and a passing
regression test."

Remaining strict expected failures: unrestricted DDL (TI-03), process-global
session state (TI-04) and the 5,000-row truncation (still open in Phase 0C).

## Test evidence

Linux, Python 3.12.16, dependencies installed from the committed `uv.lock`.

| Command | Result | Exit |
|---|---|---|
| `pytest -q` on this branch | 93 passed, 2 skipped, 3 xfailed | 0 |
| `pytest -q` on base `3d9e188` | 47 passed, 2 skipped, 4 xfailed | 0 |
| `pytest --runxfail tests/offline/test_known_limitations.py` | 3 failed | 1 |
| `python scripts/check_baseline.py` | 42 sources compiled, 41 modules imported, sockets blocked | 0 |

New coverage: 25 upload-service tests, 12 completeness tests, 2 ingestion
regressions and 7 Streamlit AppTest upload tests.

The AppTest file lifts the socket guard for the duration of the test because
AppTest needs a local socket pair for its event loop. Every HTTP call and every
AWS client construction is blocked while the guard is lifted, so no live service
is reachable from those tests.

## Limitations

- No real `.xls` fixture: `xlrd` is import-checked and the friendly "install
  xlrd" path is tested, but no real legacy workbook is parsed here. `xlwt` is
  not a dependency and the lock file was not changed.
- The content fingerprint describes the **active** dataset, not a per-file
  registry: uploading a file whose bytes differ from the active dataset always loads
  it, and only identical bytes for the active dataset are skipped. Two different
  files that share a stem (`q1.csv` and `q1.xlsx`) share one table name, which is
  the pre-existing naming convention of the application.
- The retrieval limit itself is unchanged. Results above 5,000 rows are still
  truncated for row-level evidence; only the reporting is now honest.
- SQL policy, session isolation and Oracle work are untouched.

## Rollback

Revert this branch. No database migration is involved beyond the additive
`query_history` columns, which the previous code ignores.

## Coordination

- `tests/offline/test_limitation_registry.py` belongs to Codex PR #3. The entry
  removal follows the procedure that file documents; Codex to confirm it or
  take the change over.
- `scripts/check_baseline.py` now reports 42 sources and 41 modules. The numbers
  quoted in `docs/phase-0a.md` need a refresh once this branch merges, and
  `docs/phase-0a.md` is Codex's to edit in PR #3.
- `core.upload_service` should be added to the guarded import list in
  `tests/offline/test_baseline.py`. This branch covers the new module with an
  equivalent subprocess check in `tests/offline/test_upload_service.py`.
- The canonical guide index and the README are Codex's to update in TI-02A. No
  README or guide file was touched here, to avoid concurrent edits.
