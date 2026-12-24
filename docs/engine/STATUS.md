# Bridge data engine: project record

Turns a folder of messy files into a linked database that can be traced back to source cells. The engine is in
`apps/engine`, the app in `apps/studio` and the installers in `apps/desktop`. It is separate from the cloud dashboard code in
`apps/api` and `apps/web`. What was asked for and what proves it: [REQUIREMENTS.md](REQUIREMENTS.md).
How it is built: [ARCHITECTURE.md](ARCHITECTURE.md). For the people who use it: [USER_GUIDE.md](USER_GUIDE.md).
What is left to do: [BACKLOG.md](../../BACKLOG.md).

## Run it

```bash
cd apps/studio && pnpm install --ignore-workspace && pnpm build
cd ../engine && uv venv && uv pip install -e ".[dev]"
uv run peter serve                         # one person: http://localhost:8765
uv run peter organisation HOME NAME EMAIL  # several people: prints a link for the owner
uv run peter share HOME
uv run peter backup HOME COPY.zip           # and: peter restore COPY.zip HOME
uv run pytest                              # PETER_TEST_PG, PETER_TEST_MYSQL and PETER_TEST_MAIL include real servers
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
penalty charge numbers, school numbers and traffic signal references. Known to fall short: stations named only in a
heading each get a table of their own.

One question covers all tables with a column for each month, year or supplier. Seven yearly lists of school agency spending
with 66 to 128 columns become one table of 6,084 payments that way. Checked against the files: six years agree in number
and sum. In the seventh the check itself had skipped a payment of £715 without a school's name, which the table holds.

Not loaded, each with its reason: the outlines of maps (their attributes are), and documents
and PDFs without a table.

### Which files belong in one table

Two answer keys were written by a separate reviewer who saw the files and not the engine or its results
(`evals/keys`, scored by `evals/grouping.py`). A third draw of 409 unseen files served for improving the engine. The key for
the second draw was scored a few times along the way but only ever seen as totals, and grouping was never tuned to it,
so its grouping figures are the ones to trust. Its links were opened in the end, as told below.

| | Third draw, first run | Third draw, now | Second draw, before | Second draw, now |
|---|---|---|---|---|
| Files and sheets with data | 389 | 389 | 396 | 396 |
| Pairs joined that belong together | 469 of 486 (96.5%) | 609 of 626 (97.3%) | 918 of 918 (100%) | 1,011 of 1,011 (100%) |
| Pairs that belong together and were joined | 469 of 811 (57.8%) | 609 of 811 (75.1%) | 918 of 1,441 (63.7%) | 1,011 of 1,441 (70.2%) |
| Lists kept in one table | 20 of 55 | 33 of 55 | 33 of 61 | 39 of 61 |
| Links in the key that were found | 5 of 30 | 19 of 30 | 2 of 20 | 11 of 20 |

So what is joined can be relied on, and three in ten pairs that belong together still stand apart, many of them offered as a
question.
The 17 wrong pairs are fines issued and fines paid (one table, with a column that says which) and community and leisure centres.

What changed: headings that were renamed, shortened, given a prefix or put in another order are now matched one by one, by
name and by what the columns hold, within one publisher's folder. Each such join is listed and can be undone. Amounts with
and without tax are never matched. Doing this also uncovered 4,403 payments that had been counted twice, from a PDF and a
CSV of one month.

Links: most in the keys run between lists in which a shared code, such as a fleet or school number, repeats on both sides.
Those are now found and called shared codes. They match rows, but are never exported as a foreign key. This was first built on
the third draw, where it raised 8 links to 19. On the second draw it changed nothing: still 2 of 20. Only after its links
were looked at, and numbers under different names were compared, did it reach 11. So **no figure for links here is from unseen
data**, and a new draw is needed to have one. The keys do not count wrong links. Reading the shared links of the
three draws one by one showed two kinds of mistake, row counters and map coordinates, which are now left out.

## Learning: files that arrive in four deliveries

Each list's files are sorted by the date in their names and handed over a quarter at a time. After each delivery every open
question gets its first answer. These are the decisions a person would have made:

| | 1st | 2nd | 3rd | 4th | Asked again |
|---|---|---|---|---|---|
| Council payments, 244 files | 5 | 3 | 0 | 1 | 0 |
| Folder challenge, second draw, 400 files | 10 | 8 | 6 | 3 | 0 |
| The same before the changes below | 14 | 8 | 10 | 4 | 0 |

The first try showed two faults. An answer about two similar column names held for one layout only, so the next delivery
asked again. The question about a column for each period stayed open after it was answered. Both are fixed. A list whose
change of layout a person approved is now joined again when it changes no more than that; each time is listed and can be
undone. Giving the first answer every time is a simplification: a person would sometimes say no.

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
Word 97 to 2003 documents: compared with LibreOffice on 38 of Apache POI's test files that hold tables, 28 agree in every
cell. The others differ by a space, by tables inside tables or text boxes that LibreOffice lists twice, or are damaged.
Of 1,192 Office files made to break readers, none crashed or hung the engine.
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

The same 15,243 spellings against the whole register of 5,691,195 companies. "Same" means the company whose number the
buyer gave. A confirmed link is made. A probable one is shown and not used.

| How the buyer wrote the name | Confirmed, same | Confirmed, other | Probable, same | Probable, other | No match |
|---|---|---|---|---|---|
| As registered | 10,757 | 0 | 428 | 8 | 50 |
| Without Ltd, or with another legal form | 0 | 3 | 936 | 3 | 161 |
| Words left out or added | 2 | 46 | 1 | 68 | 882 |
| Misspelt or cut short | 0 | 15 | 3 | 23 | 823 |
| A previous name | 0 | 0 | 238 | 43 | 7 |
| Another name altogether, or a wrong number | 7 | 88 | 2 | 73 | 576 |

Of 10,918 confirmed links, 98.6% go to the company whose number the buyer gave. In 88 of the 152 others the name is that of
an unrelated company, so the number may be the mistake. A name that another company used to have was confirmed until this
table showed that buyers often still mean the other one: 89% right, against 97% for other registered names. It is now only
probable. Trading names are not in the register. All of this takes a person two questions, both of which can wait.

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

Generated TPC-H again at 103,905,107 records, 13 GB of CSV: 462 s, 8.8 GB, no row lost and all 9 links found. The first try ran
out of memory. Reading and building were timed in two runs.

## Data used

None of it is in this repository.

| Data | Source | Licence |
|---|---|---|
| 244 files of 24 councils | [council-files.csv](council-files.csv) | Open Government Licence where recorded; the first 138 files carry no recorded licence |
| Companies House company snapshot | download.companieshouse.gov.uk | Free public data |
| Contracts Finder, one month | data.open-contracting.org | Open Government Licence |
| Test workbooks | Public test sets of Apache POI and others | Apache 2.0 and as published |
| Datasets inside Python and npm packages, fetched 24 December 2026 | PyPI, npm | That of each package |
| 1,318 files of 389 datasets | [folder-test-files.csv](folder-test-files.csv), Data Mill North | Open Government Licence 3.0 |
| TPC-H, TPC-DS | Generated by DuckDB | Generated |

Councils that refuse automated downloads, or disallow them in robots.txt, were left out.

Fields covered: public spending, procurement, company registers, retail sales, wages and employment, housing, banking and
stock prices, air travel, health and survival studies, education, crime, sport, energy and weather, maps.
No real accounting ledgers, invoices, manufacturing or human resources files were found under an open licence.

## Readiness

| Area | State | What stands in the way |
|---|---|---|
| Reading files and keeping every row | Ready | Handwriting, map outlines and pages drawn by scripts are listed, not read |
| Grouping files into tables | Ready for supervised use | Joins are right; 3 in 10 pairs that belong together are not joined |
| Links between tables | Ready for supervised use | Good on databases. On open data about half are found, not yet confirmed on unseen files |
| Supplier names | Ready | 42 to 45% of the names of one company are joined; the rest are suggested |
| Questions and learning | Ready | 4 urgent questions for 484 unseen files |
| Exports, PostgreSQL | Ready | |
| Tracing, undo, backup | Ready | |
| Accounts and roles | Ready for a trusted network | No outside security review. Encryption relies on the disk |
| Folders, databases, object storage, mailboxes | Ready | SQL Server never run |
| Google Drive, Microsoft 365 | Simulated | Test accounts |
| Assistant | Simulated | Key and budget |
| Installers | Work, unsigned | Certificates |
| Cloud deployment | Held | The owner's go-ahead |

Since phase 2 began, on the first council set of 138 files: 985 questions became 9. New since then: the folder challenge, the
measured learning, the tables of supplier matches, mailboxes, Outlook and .doc files, accounts and roles, and installers.

## Needs the owner

| What | For |
|---|---|
| An AI key in the environment's settings, and a budget | Trying the assistant for real and measuring what it adds |
| An Apple Developer ID and a Windows signing certificate | Installers that open without a warning |
| Test accounts for Google Drive and Microsoft 365 | Trying those two connections |
| A yes to the terms of Microsoft's SQL Server image | Trying SQL Server |

## Next

See [BACKLOG.md](../../BACKLOG.md).
