# reporting-system-api

Reporting API for runs, published editions and board downloads.

## Development

Use Python 3.14 and uv. Source lives in `src/reporting_system_api` and tests live in `tests`.

```sh
uv sync --locked
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked pytest
uv build
```

Run `uv lock` after changing dependencies and commit the updated lockfile. CI also installs the built wheel in a clean environment and checks the package can be imported.
