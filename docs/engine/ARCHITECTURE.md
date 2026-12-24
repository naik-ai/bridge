# How the engine is built

One program, no services to run. The engine is Python with DuckDB for the data and SQLite for the catalogue. The app is
React, served by the engine. Several people can share one engine; one person needs nothing but the installer.

## From files to database

```
files, folders, databases, buckets, drives, mail, web pages
   │  store.py    copied unchanged, named by content hash
   │  readers.py  each file to grids of raw text, in helper processes (intake.py)
   │  regions.py  the tables inside each grid; every other row gets a reason
   ▼
build.py: a pure function of the originals and the active decisions
   1. find tables      2. type columns (typing_.py)      3. group layouts (semantics.py)
   4. load records     5. hold back revisions            6. match organisations, find links (entities.py)
   7. check quality    8. account for every source row, or fail
   ▼
builds/build_NNNNN.duckdb, swapped in when complete → query.py, export.py, api.py → apps/studio
```

A decision is an entry in a log, not an edit to data. Undoing one and building again gives the earlier result.

## Modules in `apps/engine/peter_engine`

| Module | Does |
|---|---|
| `store` | Workspace: originals, parsed grids, decision log |
| `readers`, `markup`, `mail`, `olddoc`, `layout`, `web` | Turn each kind of file into raw text. No cleaning, no macros, no page scripts |
| `intake` | Reads in parallel, so a file that crashes its reader costs only itself |
| `places` | Folders, databases, buckets, drives and mailboxes that are read again and again |
| `regions`, `typing_` | Tables inside a grid; types of columns |
| `semantics`, `naming` | What a column means, which layouts match, what names say about links |
| `entities`, `register`, `contracts` | Organisations, company register, links |
| `quality`, `personal`, `changes` | Findings, personal information, differences from the last build |
| `build` | Runs the steps above |
| `query`, `export` | Reading with limits; output that is reopened and compared |
| `agent`, `compatible` | The assistant on Claude or another model. It proposes; a person approves |
| `api`, `shared`, `accounts`, `backup`, `cli`, `desktop` | Ways in, people and rights, copies |

## Inside a built database

Each data row has `_file`, `_sheet`, `_row` and `_part`, which lead to its source cell. The schema `_meta` holds the rest:
`parts` (each table found, with counts), `mappings` (source column to target column, and why), `rejected_rows`, `held_rows`,
`cell_issues`, `reviews`, `relationships`, `columns`, `anomalies` and `outputs`.

`relationships.kind` is `explicit` (nested or resolved ids), `inferred` (the values point at a key) or `shared` (both lists
repeat the same codes). Only the first two can become foreign keys, and only when no row lacks a match.

## How files come to share a table

In this order. Joins that rest on more than equal headings are listed in Review and can be undone:

1. The same headings.
2. The same columns in the same places, with other headings.
3. The same folder, and columns that match one by one by name and by contents.
4. Enough of the same meanings. Fewer than that becomes a question.
5. The same kind of record, such as a payment, with columns kept apart where their meaning differs.

## Checking it

`uv run pytest` runs the tests. The programs in `apps/engine/evals` measure on real files: `cells` and `workbooks` (every
cell against another reader), `documents`, `links`, `organisations`, `score` (generated answer key) and `grouping` (answer
keys in `evals/keys`). CI also builds and starts the installers on macOS and Windows.
