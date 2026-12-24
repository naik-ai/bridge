# Backlog

What is left of the Bridge data engine, as of 24 December 2026. Evidence for what is done:
[REQUIREMENTS](docs/engine/REQUIREMENTS.md) and [STATUS](docs/engine/STATUS.md).

## Waiting for the owner

| Needed | Unblocks |
|---|---|
| Claude API key in the environment's settings, and a budget | Running the assistant live for the first time, and measuring what it adds |
| Apple Developer ID and a Windows signing certificate | Installers that open without a warning |
| Test accounts for Google Drive and Microsoft 365 | Trying connections that have only met stand-ins |
| A yes to the terms of Microsoft's SQL Server image | First run of the SQL Server source |
| A go-ahead | Production deployment |

## First: accuracy

| Work | Today | Done when |
|---|---|---|
| New unseen draw with a blind answer key | The keys used so far have been opened | Links and grouping are scored on it once, before any change |
| Join more of the files that belong together | 70.2% on the blind key | 98%, with joined pairs still at least 99% right |
| Find more links on open data | 11 of 20 and 19 of 30, both on keys used for tuning | A figure on unseen data, and wrong links counted too |
| At least 5 more unseen councils | The first 6 have since been tuned on | First run recorded before any change |
| 20 source files checked by a person, record by record | Checked by program only | Signed-off answer keys in `evals/keys` |
| Measure file classification | No measure | Scored against a key, target 98% |
| Score spreadsheets by workbook, sheet and table | By cell only | All five levels reported |
| Accuracy of outlier findings | Not measured | Precision reported |

## Then: reading

- Fields from invoices, forms and contracts, and running text in Word and text files
- Pages that need a browser to draw
- Handwriting
- Tables laid out sideways, and names given only in a heading, such as air quality stations
- Outlines on maps
- Headings in other languages
- Web APIs with sign-in and other kinds of paging

## Then: cleaning and matching

- Phone numbers, email addresses, postal addresses, units and mixed currencies in one form, with the original kept
- People, products and places matched the way companies are
- Organisation names in tables that were stood up from columns
- Loading onto the schema of an existing database, not only a list of columns
- More of the names of one company joined: 42 to 45% today at 99.5% right

## Then: product

- First-run guide, custom reports, comparing two datasets, resizable panels, inline editing
- A quality score for each table and file
- Other databases, warehouses and APIs as destinations
- Look at every screen with hundreds of columns, with comments and with a large Sources list

## Before others rely on it

- Outside security review
- Encryption at rest. It relies on the disk today
- Final acceptance report, once the lines above are settled

## Elsewhere in this repository

`apps/web` depends on `@radix-ui/react-sheet`, which npm does not have, so a workspace install fails. `apps/studio` stays
outside the workspace until that is fixed.
