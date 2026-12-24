# Using Bridge

Bridge turns a folder of files into one linked database. Your files are never changed. The work is done on your
computer. Data leaves it only if you use the assistant or send a result somewhere yourself.

## Start

Open the app you installed, or run `peter serve` and go to http://localhost:8765. The installers are not signed yet, so
macOS and Windows warn before the first start.

1. **Add data.** Choose files or a folder, or paste a web address. Zips are unpacked for you.
2. Wait for the build. A few hundred files take one to four minutes.
3. Open **Review** and answer what is under "Needs your answer". The rest can wait, and the data is usable meanwhile.
4. Press **Apply changes**. Your answers are remembered and used for later files too.
5. Take the result from **Data**: PostgreSQL, CSV, Excel, Parquet, DuckDB, JSON or SQL.

## The screens

| Screen | Use it to |
|---|---|
| Pipeline | See how files become tables. With many tables, the largest are shown and the box finds the others. Click a step for details. The panel on the right lists what was not loaded, and why |
| Sources | See every file and its state, connect a folder, database, bucket, drive or mailbox, and see what changed since the last build |
| Data | Browse, sort and search tables. Click a row to see the file, sheet, row and cell that each value came from |
| Outputs | Describe a table you want: name its columns and choose the tables that feed it |
| Review | Answer questions, see decisions in force and undo any of them |
| Query | Ask with SQL (reading only), chart the result and save the query |

Ctrl or ⌘ + K opens a list of every command and table.

## What the questions mean

| Question | What happens until you answer |
|---|---|
| Two versions of the same file | The second is held back, so nothing is counted twice |
| Day or month first? | Those dates stay empty. They can be read both ways |
| Possibly the same kind of data | The tables stay apart |
| Same meaning? | The columns stay apart |
| Treat near-identical spellings as one organisation? | The names stay apart |
| … was joined to an earlier layout of its list | Nothing to answer. It was joined although its headings changed, and you can undo it |
| A column for each period or organisation | The table stays as it is. Say yes to also get one row for each month, year or supplier |

## Good to know

- **Nothing disappears quietly.** A row is loaded, held back, or set aside with a reason. A cell that does not fit its column
  is left empty and listed with its original text.
- **Personal information** such as email addresses and card numbers is pointed out in Review. Card and identity numbers are
  hidden from the assistant.
- **Going back.** Undo a decision and apply, and the earlier result returns. Older databases are kept as well.
- **Back up** with `peter backup FOLDER COPY.zip`. `peter restore COPY.zip FOLDER` brings it back.
- **Working together.** `peter organisation` and `peter share` start a server with accounts and roles: viewer, reviewer,
  editor, admin and owner.
- **The assistant** can look things up and suggest changes. It cannot make one; you approve each.

## Not read

Handwriting, running text in documents, the outlines on maps, and pages that a browser has to draw. Files
like these are listed with the reason. A table laid out sideways is loaded as it stands.
