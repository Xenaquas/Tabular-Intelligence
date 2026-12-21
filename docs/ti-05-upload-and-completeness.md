# TI-05 - Robust uploads, resource bounds and result completeness

Date: 21 December 2026 (Asia/Kolkata). Agent: MiniMax Code (scoped test/UI slice).
Branch: `feat/ti-05-upload-completeness` (draft PR #4).
Base: `codex/ti-02a-integrity` at `3d9e188` (TI-02A draft PR #3), which stacks on
`feat/phase-0a-baseline` at `e2ab456` (PR #2, open and not merged).

## Scope

In: CSV/XLSX/XLS upload validation and error surfacing, content-identity
replacement, upload review (replacement, invalid format, rollback, sanitized
output), bounded fetch at the database boundary, result completeness (returned
rows versus total rows) in the UI, in the agent summary and in the audit log,
chart provenance, and the missing-discount ingestion crash.

Out: SQL execution policy (TI-03), session isolation (TI-04), header
normalization, real `.xls` fixture coverage, Oracle work, and any provider or
frontend change.

## Independent review of this slice

An independent adversarial review ran against the resource-bounds change set
and found one blocker and several smaller defects. All of them are fixed here
and covered by regression tests.

1. **Spearman correlation was broken for every table.** The average rank of a
   tied value was computed from a second, descending rank, which gives every
   row the same rank, so the coefficient was undefined and the tool answered
   "No correlation could be computed" for every input. The average rank is
   now the lower rank plus the number of rows up to and including the tie
   group, divided by two, which reproduces `scipy.stats.spearmanr` exactly.
2. **Every correlation pair was computed and listed twice.** The matrix loop
   walked all columns for every column. Each pair is now computed once.
3. **The rewritten statistics had no value assertions.** The Pearson matrix,
   the Spearman matrix, the significance and the kurtosis are now pinned
   against `pandas` and `scipy` in `tests/offline/test_statistics_values.py`.
4. **A chart could plot the previous result set under an empty table.** A
   table that exists but has no rows is now reported as empty instead of
   being filled with a stale result set.
5. **The chart could report the provenance of one row set while plotting
   another.** When the chart falls back to the previous result set, it now
   carries that result set's provenance.
6. **A `None` row limit could have been formatted as a number** in the chart
   message. The limit is only rendered when it is known.
7. The dead branch that could never report a known total for a truncated
   result was removed, and the unused complete-column wrapper and imports
   were removed from the statistics module. The budgeted complete-column read
   remains available at the engine level, where it is tested.

## Resource bounds at the database boundary

`execute_sql_detailed()` reads at most `max_rows` rows **while the result is
being read**: it asks the cursor for `max_rows + 1` rows, and the extra row is
what proves that more existed. The result is never materialized in full and
then cut down.

| Situation | `returned_rows` | `total_rows` | `truncated` |
|---|---|---|---|
| the result fits inside the limit | the row count | the row count (exact) | `False` |
| the result is larger than the limit | the limit | `None` (unknown) | `True` |
| the query failed | `0` | `None` | `False`, with an error |

The exact total of a cut result is **unknown**, and it is never computed by
reading the whole result. There is no unbounded path left in the engine:
`max_rows=None` means the default retrieval limit, not "fetch everything".
The engine also refuses an aggregate that does not collapse to a single row,
instead of using the first rows of a multi-row result as if they were the
aggregate.

The statistics tools were rewritten as **SQL pushdown** so that they no longer
need a complete-column read at all:

- counts, means, standard deviations, quantiles and outlier counts are
  computed by DuckDB over the complete table and returned as a single row;
- a correlation is computed per pair with `corr()` (or with `rank()` for
  Spearman) over the complete rows of the two columns, with a complete-case
  filter, and the significance is derived from the coefficient and the
  observation count;
- the only rows that are ever read in full are the three extreme values of an
  outlier report, and those are fetched with `LIMIT 3`.

`read_complete_column()` and `stream_rows()` remain available at the engine
level as an explicitly budgeted fallback (250,000 rows and 30 seconds by
default). They raise `ResourceBudgetExceeded` when the budget would be
exceeded, so a statistic fails safely instead of growing without bound. No
statistic needs it today, because every statistic is computed in the database;
it is the available mechanism for a statistic that cannot be pushed down.

### Peak memory evidence

`scripts/measure_bounded_rss.py` measures the peak resident set size of a
bounded read. Measurement platform: Linux (Debian 12), CPython 3.12.16, using
`resource.getrusage(RUSAGE_SELF).ru_maxrss` (kibibytes on Linux, bytes on
macOS; the script converts both to MiB). The value is a high-water mark for
the whole process, so the script reports the growth between a baseline taken
after the table was built and the peak taken after the read. The sandbox has
a ~4.9 GiB cgroup limit and no `psutil`; the numbers below are therefore a
lower bound on the memory the read needed, not a total-process figure.

| Mode | Table rows | Rows materialized | Peak RSS growth |
|---|---|---|---|
| bounded | 300,000 | 5,000 | 1.9 MiB |
| bounded | 2,000,000 | 5,000 | 2.1 MiB |
| bounded | 10,000,000 | 5,000 | 1.8 MiB |
| unbounded (the pattern PR #4 replaced) | 300,000 | 300,000 | 43.7 MiB |

The cost of a bounded read does not grow with the size of the table; the
pattern that PR #4 replaced grows with it. The unbounded row is only reported
at 300,000 rows on purpose: it is a measurement of the old behaviour, not a
stress test.

## Result completeness

`DatabaseEngine.execute_sql_detailed()` returns a `QueryResult` carrying
`returned_rows`, `total_rows` (only when the count is actually known),
`truncated`, `row_limit` and `is_complete`. `execute_sql()` keeps its previous
signature and behaviour for existing callers.

- The SQL tool states the honest scope: "more than 5,000 rows returned -
  retrieval limit 5,000; the returned row set is INCOMPLETE", followed by
  "The exact row count is unknown, because it was not obtained by reading the
  whole result." A number that was never measured is never rendered.
- The artifact store keeps the metadata of the displayed rows separate from the
  metadata of the last tool call, so a statistics call that runs after the SQL
  query cannot make a truncated row set look complete. The interface and the
  audit log read the metadata of the rows they actually show.
- The interface shows a warning whenever the last result was incomplete. The
  wording lives in `describe_result_completeness()`, which handles an unknown
  total instead of formatting it as a number.
- The statistics tools compute over the complete column, so a correlation or a
  distribution is never computed from a truncated preview. Their values are
  pinned against `pandas` and `scipy`: Pearson and Spearman coefficients,
  the significance and the skewness and kurtosis of a distribution. The
  kurtosis is the bias-corrected excess kurtosis that `pandas` reports, and
  the correlations use the complete rows of the two columns, with a
  complete-case filter.
- `query_history` records `returned_rows`, `total_rows` and `result_truncated`.
  The migration is additive: existing databases keep their rows and columns.
  An unknown total is stored as `NULL`, which is the honest value for it.

## Chart provenance

`generate_plotly_chart()` states where its rows came from.

| Path | Rows plotted | Total | Wording |
|---|---|---|---|
| custom `sql_query` | the query result | exact, or unknown when the query was cut | INCOMPLETE only when the query was cut |
| table sample | 2,000 rows | measured with `COUNT(*)` | "built from 2,000 of 2,001 rows (sample limit 2,000)" |
| table sample, count failed | 2,000 rows | unknown | "the size of the underlying table could not be measured" |
| last-result fallback | the displayed rows | the metadata of those rows | the provenance of the displayed rows |
| empty table | none | none | "Table 'x' has no rows to chart." |

A failed count never implies completeness: the chart is marked partial and the
size stays unknown. The sample limit in the message is the limit that actually
produced the rows, not the retrieval limit of the underlying query.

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
partial state survives and a later retry starts clean. This path is covered
end to end: a synthetic registration failure has to leave the previously loaded
dataset active and no `t_policies` table behind.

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
None of the three was silenced, loosened to a non-strict xfail, or skipped.

## Test evidence

Linux, Python 3.12.16, dependencies installed from the committed `uv.lock`.

| Command | Result | Exit |
|---|---|---|
| `pytest -q` on this branch | 145 passed, 2 skipped, 3 xfailed | 0 |
| `pytest -q` on base `3d9e188` | 47 passed, 2 skipped, 4 xfailed | 0 |
| `pytest --runxfail tests/offline/test_known_limitations.py` | 3 failed | 1 |
| `python scripts/check_baseline.py` | 48 sources compiled, 41 modules imported, sockets blocked | 0 |

New coverage: 25 upload-service tests, 10 upload-review tests, 10 Streamlit
AppTest upload tests, 11 chart-provenance tests, 9 resource-bound tests, 3
bounded-memory tests, 18 completeness tests and 10 statistics-value tests.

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
- The retrieval limit is still 5,000 rows for row-level evidence. What changed
  is that the limit is now applied while the result is read, and that a cut
  result reports an **unknown** total instead of a number that was never
  measured. The exact row count of a cut result stays unavailable, on purpose.
- The query time budget is detected after the read, not enforced inside
  DuckDB: a query that overruns is reported as an error and its rows are
  discarded, but DuckDB was not interrupted. DuckDB has no statement timeout
  in this version.
- The peak-RSS numbers come from a Linux sandbox with a ~4.9 GiB cgroup limit
  and no `psutil`. `ru_maxrss` is a process-wide high-water mark, so the
  reported growth isolates the read but is not a per-object measurement.
- Real model behavior is not tested: the offline suite mocks the model, and no
  paid provider call was made.
- SQL policy, session isolation and Oracle work are untouched.

## Rollback

Revert this branch. No database migration is involved beyond the additive
`query_history` columns, which the previous code ignores.

## Coordination

- `tests/offline/test_limitation_registry.py` belongs to Codex PR #3. The entry
  removal follows the procedure that file documents; Codex to confirm it or
  take the change over.
- `scripts/check_baseline.py` now reports 48 sources and 41 modules. The
  numbers quoted in `docs/phase-0a.md` need a refresh once this branch merges,
  and `docs/phase-0a.md` is Codex's to edit in PR #3.
- `core.upload_service` should be added to the guarded import list in
  `tests/offline/test_baseline.py`. This branch covers the new module with an
  equivalent subprocess check in `tests/offline/test_upload_service.py`.
- The completeness wording was placed in `core/tools/artifact_store.py`, which
  is already in the guarded import list, instead of in a new module. That keeps
  this branch out of `scripts/check_baseline.py`, which is shared with Codex.
- The canonical guide index and the README are Codex's to update in TI-02A. No
  README or guide file was touched here, to avoid concurrent edits.
- The Gemini TI-07 patch (`2ed4fa`, based on `7f1d4b3`) is not attached to
  this branch and was not applied. It would need to be re-checked against the
  current head before it is considered.
