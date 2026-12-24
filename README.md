# Bridge

Drop in a folder of unrelated files and get one clean, linked database in which every value can be traced to its source cell.

| Folder | What it is |
|---|---|
| `apps/engine` | Data engine: reads, organises, links and exports. Python and DuckDB |
| `apps/studio` | Its app: pipeline, sources, data, review, query and assistant. React |
| `apps/desktop` | Installers for macOS and Windows |
| `apps/api`, `apps/web` | The earlier cloud dashboard project, described in `CLAUDE.md` |

```bash
cd apps/studio && pnpm install --ignore-workspace && pnpm build
cd ../engine && uv venv && uv pip install -e ".[dev]"
uv run peter serve     # http://localhost:8765
```

- [User guide](docs/engine/USER_GUIDE.md)
- [Architecture](docs/engine/ARCHITECTURE.md)
- [Status and measurements](docs/engine/STATUS.md)
- [Requirements and evidence](docs/engine/REQUIREMENTS.md)
- [Backlog](BACKLOG.md)
