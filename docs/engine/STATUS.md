# Bridge data engine: project record

Turns a folder of messy files into a linked database that can be traced back to source cells. The engine is in
`apps/engine`, the app in `apps/studio` and the installers in `apps/desktop`. It is separate from the cloud dashboard code in
`apps/api` and `apps/web`. What was asked for and what proves it: [REQUIREMENTS.md](REQUIREMENTS.md).
For the people who use it: [USER_GUIDE.md](USER_GUIDE.md).

## Run it

```bash
cd apps/studio && pnpm install --ignore-workspace && pnpm build
cd ../engine && uv venv && uv pip install -e ".[dev]"
uv run peter serve                         # one person: http://localhost:8765
uv run peter organisation HOME NAME EMAIL  # several people: prints a link for the owner
uv run peter share HOME
uv run peter backup HOME COPY.zip           # and: peter restore COPY.zip HOME
uv run pytest                              # set PETER_TEST_PG and PETER_TEST_MYSQL to include real servers
```

The assistant is optional: `ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart`.
Another provider or a local model: set `PETER_AI_URL`, `PETER_AI_MODEL` and `PETER_AI_KEY`. Column names, samples and query
results that the assistant reads are sent to whichever is used.

## Design rules

- Originals are stored unchanged by content hash. A build is a pure function of originals and active decisions, written to a
  new file and swapped in. Undoing a decision and rebuilding restores the earlier result.
- Every non-empty source row ends as a record, held back, or set aside with a reason. Otherwise the build fails.
- Weak evidence produces a question, not a change.
- The assistant can propose decisions. Only a person can approve them.

## The folder challenge

Phase 2, section 22: a folder of unrelated files and no instructions. The files are Data Mill North's (councils, health,
transport, schools, maps, fire service, in CSV, Excel, JSON, XML, PDF, Word and zips), taken in an order fixed by a hash
before anyone looked at them: [folder-test-files.csv](folder-test-files.csv). The engine was changed after the first draw.
The second draw holds other datasets, and its first run is the fair one.

| | First draw, first run | First draw, now | Second draw, first run | Second draw, now |
|---|---|---|---|---|
| Files as downloaded / datasets | 509 / 154 | | 400 / 105 | |
| Files after unpacking | 816 | 816 | 484 | 484 |
| Source rows without an account | 0 | 0 | 0 | 0 |
| Records loaded | 3,716,708 | 3,785,878 | 1,454,278 | 1,454,188 |
| Tables | 574 | 601 | 263 | 254 |
| Questions that decide a result (urgent) | 19 | 9 | 4 | 4 |
| Questions that can wait | 107 | 33 | 22 | 23 |
| Urgent questions per 1,000 files | 23 | 11 | 8 | 8 |
| CSV cells that differ from the source | not measured | 0 | 0 | 0 |
| CSV cells set aside beside their own table | not measured | 0 | 414,611 | 685 |
| Time, peak memory | 225 s, 1.6 GB | 233 s, 1.8 GB | 109 s, 1.0 GB | not kept |

What the first runs got wrong:

- First draw: area codes such as E01010569 were read as numbers and 3,547 cells left empty. Lists of different places
  (salt bins, museums, caravan parks) shared a table because each has an address and a grid reference.
- Second draw: columns that are empty for the first rows of a long file were left beside the table (8 air sensors). An empty
  column cut two tables in half, so numbers lost the names they belong to. Four links joined months or nameless columns.

Loaded into PostgreSQL, the second draw gives 256 tables, each with a primary key, in 12 s. Links it found by itself include
penalty charge numbers, school numbers and traffic signal references. No answer key exists for these files, so the share of
correct tables and links is not known. Known to fall short: seven yearly lists of school agency spending have a column for
each supplier and stay seven tables, and stations named only in a heading each get a table of their own.

Not loaded, each with its reason: the outlines of maps (their attributes are), documents and PDFs without a table, .doc files.

## Reading: every cell against another reader

`python evals/cells.py FOLDER` reads each CSV with Python's own csv module and compares every cell with the database.

| Data | Files | Cells compared | Different |
|---|---|---|---|
| pydataset: 758 datasets from many fields | 724 CSV | 12,293,132 | 0 |
| 9 packages (statsmodels, libpysal, bokeh, vega and others) | 362 CSV | 11,248,484 | 0 |
| 14 packages (wooldridge, ISLP, faraway, linearmodels and others) | 297 CSV | 10,884,905 | 0 |
| Folder challenge, first draw | 427 CSV | 19,338,500 | 0 |
| Folder challenge, second draw | 262 CSV | 9,748,555 | 0 |

Cells that hold text in a column of numbers are listed as unreadable and count as neither: 90, 19, 0, 1,292 and 5,107 (4,767 of the last are #VALUE! in the source).
"Different" is after fixing what the first runs showed, so these files no longer count as unseen. The first runs found:

| Data, first run | Found |
|---|---|
| pydataset | 579 values rounded to four decimals. 162 useless questions. Unrelated lists put in one table because both had x and y |
| 9 packages | The build stopped on a table of 20,190 columns, and 400 columns took 29 s. 21,570 rows left out: single columns and columns lined up with spaces. One file with its headings one column off |
| 14 packages | 3 values wrong (the calling codes "76,77" read as 76.77). Dots that mean "missing" listed as unreadable (1,355). 65 rows of a one-column list left out. Prices of two indexes in one table with nothing to say which is which |

Workbooks: 1,203,565 of 1,203,569 cells in 784 files (`evals/workbooks.py`). dBase: 24,761 of 24,761 cells in 33 files.
Cell comments: 189 of 189 in 322 workbooks. Documents (`evals/documents.py`): all ruled, borderless and photographed tables, 22 of 23 scans.

## Understanding

| Check | Data | First unaided run | Now |
|---|---|---|---|
| Links between tables | TPC-H, TPC-DS, Lahman, Northwind | 0/9, 0/104, 22/22, 3/6 | 9/9, 102/104, 22/22, 6/6 and 1 extra |
| Column meaning | 6 councils kept back | 45/58 | 56/58 |
| Merged supplier names that are right (`evals/organisations.py`) | 27,822 suppliers on Contracts Finder, names only, two halves | 99.09%, 99.04% | 99.53%, 99.71% |
| Names of one company that are merged | Same | not kept | 45.0%, 41.9% |
| Questions | First council set, 138 files | 985 | 9 |
| Questions | 309 files, 14 packages | 5 | |
| Synthetic answer key (`evals/score.py`) | 1,242 records | 1,002 | 1,242 after one answer |

Merges are judged by the company numbers that buyers published. The first figure takes those numbers as they stand. The
second does not count a difference as an error where the register shows that a buyer gave the wrong number: one name, one
company that ever had it, and one of the two buyers gave that company. The engine's merges are the same in both.
The low share of names merged is deliberate: the rest are shown as possible matches, not joined.

## Speed

4 CPUs, 16 GB, first build including reading.

| Data | Time | Peak memory |
|---|---|---|
| 758 unrelated real datasets, 1,155,162 records | 82.6 s | 1.1 GB |
| 9 packages, 4,273,404 records | 68.7 s | 1.5 GB |
| 14 packages, 1,171,891 records | 49.8 s | 0.9 GB |
| 10,000 files, 594,676 real records | 92.1 s | 1.0 GB |
| Generated TPC-H, 34,636,634 records, 4.3 GB | 160.9 s | 8.0 GB |
| Companies House, 5,691,195 companies | 40.1 s | not kept |
| Contracts Finder, 998,081 rows | 32.8 s | not kept |
| Councils, contracts and register together, 1,239,687 records | 92.8 s | not kept |

100 million records has not been tried.

## Data used

None of it is in this repository.

| Data | Source | Licence |
|---|---|---|
| 244 files of 24 councils | [council-files.csv](council-files.csv) | Open Government Licence where recorded; the first 138 files carry no recorded licence |
| Companies House company snapshot | download.companieshouse.gov.uk | Free public data |
| Contracts Finder, one month | data.open-contracting.org | Open Government Licence |
| Test workbooks | Public test sets of Apache POI and others | Apache 2.0 and as published |
| Datasets inside Python and npm packages, fetched 24 December 2026 | PyPI, npm | That of each package |
| 909 files of 259 datasets | [folder-test-files.csv](folder-test-files.csv), Data Mill North | Open Government Licence 3.0 |
| TPC-H, TPC-DS | Generated by DuckDB | Generated |

Councils that refuse automated downloads, or disallow them in robots.txt, were left out.

Fields covered: public spending, procurement, company registers, retail sales, wages and employment, housing, banking and
stock prices, air travel, health and survival studies, education, crime, sport, energy and weather, maps.
No real accounting ledgers, invoices, manufacturing or human resources files were found under an open licence.

## Needs the owner

| What | For |
|---|---|
| An AI key in the environment's settings, and a budget | Trying the assistant for real and measuring what it adds |
| An Apple Developer ID and a Windows signing certificate | Installers that open without a warning |
| Test accounts for Google Drive and Microsoft 365 | Trying those two connections |
| A yes to the terms of Microsoft's SQL Server image | Trying SQL Server |

## Next

1. Tables with a column for each supplier or station, transposed tables, map outlines and .doc files.
2. An answer key for tables and links on unseen data, and measures for file classification and for learning over months.
3. The final report.
