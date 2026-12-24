# Local data engine: status

Turns a folder of messy files into a linked database you can trace back to source cells. Engine: `apps/engine`.
App: `apps/studio`. It runs on one machine and is separate from the cloud dashboard code in `apps/api` and `apps/web`.

## Run it

```bash
cd apps/studio && pnpm install --ignore-workspace && pnpm build
cd ../engine && uv venv && uv pip install -e ".[dev]"
uv run peter serve            # http://localhost:8765
uv run pytest                 # set PETER_TEST_PG to a PostgreSQL DSN to include the load test
uv run python evals/score.py  # accuracy
```

The assistant is optional: `ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart`.
Column names, samples and query results it reads are sent to the Claude API.

## Design rules

- Originals are stored unchanged by content hash. A build is a pure function of originals plus active decisions, written to
  a new file and swapped in. Undoing a decision and rebuilding restores the earlier result exactly.
- Every non-empty source row ends as a record, held back, or set aside with a reason. Otherwise the build fails.
- Weak evidence produces a question, not a change. Company names merge automatically only on a shared registration number or
  an identical name after normalising case, punctuation and Ltd/Limited.
- The assistant can propose decisions. Only a person can approve them.

## Measured

| Check | Data | Result |
|---|---|---|
| Records fully correct, no help | Synthetic, seeds 7, 8, 9 | 1002 of 1242 each. All 240 misses are one column headed only "Reference", kept under its own name |
| Records fully correct after one answer | Same | 1242 of 1242 each |
| Company links | Same | 28 of 28, 0 false merges |
| Table links found | nycflights13, real | 5 of 5, 0 extra |
| Records loaded | nycflights13, real | 367,687 of 367,687 |
| Build speed | 5,000,000 generated rows, 295 MB CSV, 4 CPUs | 19.7 s, 1.9 GB peak memory |
| Many small files, first build | 1,000 generated CSVs, 200,000 rows | about 40 s, 0.3 GB |
| Same workspace, rebuild | Same | about 20 s |
| Page of rows | Same | about 30 ms; first page of a sort 0.2 s; middle of a sort 1.8 s |

The synthetic files and the engine have the same author, so those scores show the engine does what was intended, not how it
copes with files nobody designed. That needs the public-data evaluation below, which has not been run.

## Coverage of the build mandate

| Area | State |
|---|---|
| CSV, TSV, Excel, JSON, JSONL, Parquet, zip, tar, gzip | Working, tested |
| HTML, Markdown and Word tables, XML, Avro, SQL dumps | Working. Tested on small written examples only |
| Web pages by address | Working, tested, tried on 5 live sites. Finds tables, repeated items, published schema.org data and articles (webxtract, MIT). Follows next-page links, obeys robots.txt, opens public addresses only. Pages built by scripts in the browser are reported, not read |
| Claude writing web extraction recipes | Tools and approval flow tested without Claude. Recipe quality not measured |
| PDF tables | Ruled tables with real text only. Scans and unruled layouts are reported, not read |
| Table finding, layout grouping, column naming, types | Working, tested |
| Payment lists from different publishers | Combined into `supplier_payments` when a layout has a supplier, an amount, a date or period and a spending category. Undo per layout in Review. Net, gross and plain amounts stay in separate columns |
| Review questions, decisions, undo | Working, tested in a browser |
| Company matching, table links | Working, tested. People and other entity types not built |
| Source tracing | Working, tested |
| Unusual amounts, possible duplicates, missing months | Working. No accuracy measured |
| PostgreSQL, CSV, Excel, Parquet, DuckDB export | PostgreSQL, CSV and Excel tested. Parquet and DuckDB not tested. PostgreSQL also works from the app |
| Data dictionary | Included with CSV and Parquet exports |
| Pipeline view, data grid, review, SQL | Working, checked in a browser in light, dark and phone width |
| Assistant | Loop tested against a local stand-in. Never run against Claude |
| UK public data: 20+ councils, held-out councils, Contracts Finder, Companies House, Enron | Started. 96 files from 8 councils for development, 42 from 4 other councils held out, first opened on 24 December 2026 with the engine at commit 8400e05: payment lists of 3 of 4 councils were combined unaided and the fourth after one answer. Totals matched an independent reading in all 36 CSV and Excel files; the 6 PDFs summed to the same total as the CSVs of the same months. That run counted those 6 months twice, which was fixed afterwards, so this set no longer counts as unseen. Several councils refuse automated downloads or disallow them in robots.txt, so they are left out. Companies House snapshot downloaded. On the development files, row counts and amount totals match an independent reading in 95 of 96 files; the other is a PDF with unruled pages, reported as unread |
| Final format described by the user | Working, tested. Name the columns wanted; the app finds sources, stacks tables and traces back to cells |
| Charts from query results, saved queries, command palette | Working, checked in a browser |
| Resizable panels, inline cell editing | Not built |
| Prose documents, images, OCR, cloud and database sources | Not built. Files are reported as unsupported |
| Incremental rebuild | Unchanged files are not read or typed again, but tables are rebuilt in full |
| More than 1,000 files in one workspace | Not measured |
| Accounts, organisations, encryption at rest | Not built. Single user on one machine |
| Desktop installer | Not built. Opens in a browser |
