# Requirements and what proves them

One line per requirement of the original mandate (sections 1 to 32) and the second phase. States:

- **Verified**: built, and checked on data or by a method the engine's rules were not written from.
- **Tested**: built, and checked only by the project's own tests or on data it was tuned on.
- **Partial**: part of it is built. The line says which part is not.
- **Simulated**: works against a stand-in, never against the real service.
- **Missing**: not built.
- **Blocked**: needs something only the owner can give.

Test names are in `apps/engine/tests`. Measurements and how to repeat them are in [STATUS.md](STATUS.md).

## Original mandate

| § | Requirement | State | Evidence, or what is not there |
|---|---|---|---|
| 1 | Understand unfamiliar files without instructions | Verified | 309 files the engine had not met, from 14 packages: no row lost, 3 questions, 4 errors in what was read (see STATUS) |
| 2 | CSV, TSV, XLS, XLSX, XLSM, XLSB, JSON, JSONL | Verified | Cell by cell: 63 million CSV cells, 784 workbooks |
| 2 | Parquet, Avro, XML, HTML, Markdown, SQL dumps, dBase, GeoJSON, SQLite, DuckDB, ODS | Tested | `test_docx_and_avro`, `test_markup_formats`, `test_dbase_tables`, `test_mail_attachments_and_database_files`. dBase: 24,761 cells agree with another reader |
| 2 | PDF, scanned PDF, images | Verified | Section 6 |
| 2 | Word | Partial | Tables in .docx and .doc (`test_old_word_documents_and_protected_files`). Running text is not turned into fields |
| 2 | Plain text | Partial | Tables, including columns lined up with spaces. Prose is reported as unsupported |
| 2 | ZIP, nested archives, tar, gzip | Tested | `test_tar_gz_and_single_gz`, `test_zip_bomb_and_hostile_names` |
| 2 | Local folders, recurring imports | Tested | `test_folder_keeps_up_with_changes` |
| 2 | Object storage, PostgreSQL, MySQL as sources | Tested | Against real servers in CI |
| 2 | Google Drive, OneDrive, SharePoint | Simulated | `test_cloud_drives`. Needs accounts to try |
| 2 | SQL Server | Partial | Written, never run |
| 2 | Mailbox (IMAP) | Tested | `test_mailbox`, against a real server in CI |
| 2 | Email attachments (.eml, .msg, mbox) | Tested | 43 real Outlook messages opened. `test_messages_inside_outlook_messages` |
| 2 | External APIs | Partial | JSON at a web address. No sign-in, paging by link only |
| 2 | Nothing silently discarded | Verified | A build fails unless every non-empty row is a record, held back or set aside with a reason |
| 3 | File kinds, periods, identifiers, repeated structure, duplicates, outliers, unsupported content | Tested | Shown in Sources, Review and the pipeline |
| 3 | Potentially sensitive information | Tested | Pointed out by table and column. Card and identity numbers are hidden from the assistant. `test_personal_information_is_pointed_out_and_kept_from_the_assistant` |
| 4 | Group files that hold the same thing; keep unrelated ones apart | Partial | Blind key on 400 unseen files: 1,011 of 1,011 joined pairs right, 70.2% of the pairs that belong together joined. The target is 98% |
| 4 | Headings in other languages | Missing | Kept under their own names, never matched to each other |
| 5 | Several tables to a sheet, tables anywhere, header rows, merged cells, repeated headers, hidden parts, totals, notes, damaged files | Verified | 784 workbooks from the Apache POI and other test sets, 1,203,565 of 1,203,569 cells |
| 5 | Formula results, errors, unsaved formulas | Tested | Values kept, formulas reported. The formula's text is not kept |
| 5 | Cell comments | Verified | 189 of 189 in 322 workbooks agree with another reader |
| 5 | Transposed and cross-tab tables | Partial | A column for every month becomes rows on request (`test_a_column_for_every_month_can_be_stood_up`). Transposed tables are loaded as they stand |
| 5 | Mixed currencies and units | Partial | The currency sign is removed from the number and stays in the original cell. Units are not converted |
| 5 | Never run macros | Tested | Files are parsed, never opened in an office program |
| 6 | Tables in digital, borderless, scanned, photographed, rotated and multi-page documents | Verified | Section 9 of phase 2 |
| 6 | Fields from invoices, forms and contracts | Missing | Only tables are read |
| 7 | Synonyms, sensitive to context | Verified | Councils: 44 of 47 and 56 of 58 columns agree with an independent reading. "Value" means money only in a payment list |
| 7 | Never merge on similar meaning alone | Tested | Such pairs are asked about |
| 8 | Tables, types, keys, links, constraints in PostgreSQL | Tested | `test_postgres`; links in section 11 |
| 8 | Autonomous, user-defined and collaborative modes | Tested | `test_user_defined_output`. The user-defined mode names columns; it does not read an existing database's schema |
| 9 | Spaces, encodings, missing values, dates, numbers, separators, negatives, duplicates | Verified | Cell by cell comparison |
| 9 | Phone numbers, email addresses, postal addresses, units | Missing | Kept as written |
| 9 | Original kept beside the result; nothing invented | Tested | `test_unconvertible_value_is_reported_not_lost`; every value opens its source cell |
| 10 | Companies: exact, previous names, numbers, similar names, split, undo | Verified | 99.53% and 99.71% of merged pairs right on two halves of 27,822 suppliers, target 99.5%. 42 to 45% of the pairs that could be merged are |
| 10 | People, products, places, addresses | Missing | Linked by key where files share one, never matched by likeness |
| 11 | Links between tables, stated and inferred, explained | Verified | TPC-DS 102 of 104, TPC-H 9 of 9, Lahman 22 of 22, Northwind 6 of 6 with 1 extra. Tuned on these; first runs in STATUS. On open data about half are found |
| 12 | Trace a value to file, sheet, row, cell, page and picture | Tested | `/api/trace`, `/api/evidence` |
| 13 | Missing months, duplicates, orphans, outliers, type conflicts, changed layouts | Tested | No accuracy measured for outliers |
| 13 | Quality measures for table, column and file | Partial | Counts and findings. No score |
| 14 | One review place with reason, evidence, effect, undo | Tested | Phase 2 §2 |
| 15 | Learning from decisions, reversible, kept apart per organisation | Tested | `test_payment_lists_with_other_columns_share_one_table`, `test_nothing_crosses_between_organisations` |
| 16 | New, late, revised, repeated files; what changed; go back | Tested | `test_what_changed_since_the_last_build`, `test_new_version_of_an_archive` |
| 17, 18 | Assistant that looks into data and proposes | Simulated | Never run against a live model. Blocked: key and budget |
| 19 | Data, records, links, lineage, query, saved queries, charts, history | Tested | Checked in a browser |
| 19 | Custom reports, comparing two datasets | Missing | |
| 20 | PostgreSQL, CSV, Excel, JSON, Parquet, DuckDB, SQL | Tested | `test_every_export_reads_back_the_same` opens each again and compares |
| 20 | Other databases, warehouses and APIs as destinations | Missing | |
| 21.1 | 20 councils, 200 files | Verified | 24 councils, 244 files: [council-files.csv](council-files.csv) |
| 21.2 | A month of Contracts Finder | Tested | 998,081 rows in 32.8 s |
| 21.3 | Companies House snapshot | Tested | 5,691,195 companies in 40.1 s |
| 21.4 | Enron or equivalent | Verified | Equivalent used: 784 public test workbooks. The Enron set was not reachable from here |
| 22 | One database that answers the listed questions | Partial | Built, 1,239,687 records. Payments to contracts: 67 possible, none confirmed |
| 23 | Other industries | Tested | Phase 2 §17 |
| 24 | Independent answer keys | Partial | Independent readers for cells and totals, published designs for links. No key made by a person |
| 25 | Targets | Partial | File classification has no measure |
| 26 | Screens for every task | Partial | No onboarding or first-run guide |
| 27 | Phone to desktop, light and dark, keyboard, command palette | Tested | Looked at in a browser |
| 27 | Resizable panels, inline editing | Missing | |
| 28 | Thousands of files, millions of records | Tested | Phase 2 §21 |
| 29 | Sign-in, roles, isolation, audit, retention, deletion | Tested | `test_shared.py` |
| 29 | Hostile files and instructions inside documents | Tested | The assistant can only propose; the bombs and names in the tests are refused |
| 29 | Backup and restore | Tested | `test_backup_and_restore` |
| 29 | Encryption at rest | Missing | Relies on the disk's own encryption |
| 30 | Whole lifecycle works for each feature | Partial | Follows from the lines above |
| 31, 32 | Records and reports | Partial | This file, STATUS with its readiness table, the architecture, the backlog and the user guide |

## Phase 2

| § | Requirement | State | Evidence, or what is not there |
|---|---|---|---|
| 1 | This document | Done | |
| 2 | At least 90% fewer questions | Verified | 985 to 9 on the first council set. On 484 unseen files: 4 urgent, 22 that can wait |
| 2 | No repeated question after a decision | Tested | `test_an_answer_about_two_columns_holds_for_later_layouts` and others. None asked again in 8 deliveries of real files |
| 2 | Entity precision of at least 99.5% | Verified | 99.53% and 99.71%. Without looking up differences in the register: 99.09% and 99.04% |
| 3 | Tell urgent uncertainty from uncertainty that can wait | Tested | Questions are marked now, later or for undo |
| 4 | Whole company register against real suppliers | Verified | 15,243 spellings by kind of match, in STATUS |
| 5 | Contracts Finder joined to the rest | Tested | Payments are linked to contracts only as possible |
| 6 | Unseen councils | Verified once | First unaided run on 6 unseen councils: 45 of 58 columns. 56 of 58 after work, so they no longer count as unseen |
| 7 | 20 source files checked record by record | Partial | 1,383 CSV files checked cell by cell by program. No set checked by a person |
| 8 | Spreadsheets measured by workbook, sheet, table, row and cell | Partial | By cell |
| 9 | Documents by category | Verified | Ruled, borderless and photographed: all. Scans: 22 of 23 |
| 9 | Handwriting | Missing | |
| 10 | Schema from nothing, from an outcome, onto a target | Tested | The target is a list of columns, not a database |
| 11 | Several AI providers and local models; works without | Simulated | `test_other_assistants_use_the_same_tools` |
| 12 | What AI adds, measured | Blocked | Needs a key and a budget |
| 13 | Improvement on the next month and on changed layouts, measured | Verified | Decisions over four deliveries: 5, 3, 0, 1 and 10, 8, 6, 3 |
| 14 | What changed between runs | Tested | `test_what_changed_since_the_last_build` |
| 15 | Pages drawn by scripts in a browser | Missing | Reported, not read |
| 16 | Every export opened again and compared | Tested | Also done on every export the user makes |
| 17 | Ten fields of work | Tested | See STATUS |
| 18 | Every screen looked at with large data | Partial | Looked at with 816 files and 601 tables, on desktop and phone sizes. The pipeline draws the 12 largest and finds the rest. Not with hundreds of columns |
| 19 | Accounts, organisations, roles, invitations, assignments, retention | Tested | Also driven in a browser |
| 20 | Installers | Tested | Mac (Apple, Intel) and Windows built, installed and run in CI. On Windows for ARM the x64 one runs. Blocked: signing certificates |
| 21 | 10,000 files, 25 million records | Tested | 103.9 million records in 462 s on 4 CPUs and 16 GB |
| 22 | The final folder challenge | Partial | Two draws of unseen files, 909 in all, no row lost, loaded into PostgreSQL. Second draw, first run: 4 urgent questions for 484 files. Against a blind key: all joins right, 70% of the pairs that belong together joined. Links: 2 of 20 blind, 11 of 20 after looking. The assistant's part needs a key |
| 23 | Reviewable work, one record | Done | Pull request 2 |
| 24 | Final report | Partial | Readiness table in STATUS. The product is not finished, so neither is the report |
