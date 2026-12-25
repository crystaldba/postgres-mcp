# AGENTS.md — postgres-mcp

Instructions for AI agents (and humans) contributing to this project: safety rules, checks to run,
project layout, conventions and testing. For product scope and the gaps being worked on, see `SPEC.md`.

## Safety guardrails

**Hard rule: every tool MUST get its SQL driver from `get_sql_driver()` in `server.py`.** That is the
only place the server's access mode is enforced. Creating a `SqlDriver` directly silently turns off
restricted mode.

- **Unrestricted mode**: full read/write SQL. Meant for development.
- **Restricted mode**: `get_sql_driver()` returns a `SafeSqlDriver` with read-only transactions and a
  30-second statement timeout. `SafeSqlDriver` parses each statement with `pglast` and accepts only an
  allowlist of statement types, functions and extensions. Anything else is rejected, including
  transaction control such as `COMMIT` and `ROLLBACK`.
- `execute_sql` is registered in `main()`, not with a decorator, so it can carry different MCP
  annotations per access mode. Follow that pattern for any new tool whose behavior depends on the mode.
- The `sse` and `streamable-http` transports have no authentication. Keep the Host header allowlist
  (`allowed_hosts.py`) and the startup warning for non-loopback binds (`network_exposure.py`) in place.

## Checks to run

These are the checks in `.github/workflows/build.yml`. Run them before you push:

```bash
uv sync                         # install dependencies
uv run ruff format --check .    # format
uv run ruff check .             # lint
uv run pyright                  # type check
PG_TEST_STRICT=1 PG_TEST_VERSIONS=15,19 uv run pytest -m "not dta"   # what PR CI runs
```

## Project structure

```
src/postgres_mcp/
  server.py           # MCP server entry point: tool definitions and main()
  sql/                # SqlDriver, SafeSqlDriver, parameterized queries, extension helpers
  index/              # Index tuning: DTA algorithm (default) and experimental LLM optimizer
  explain/            # EXPLAIN plan analysis
  database_health/    # Health checks: index, connection, vacuum, sequence, replication, buffer, constraint
  top_queries/        # pg_stat_statements analysis
  allowed_hosts.py    # Host header allowlist for HTTP transports
  network_exposure.py # Warning when an HTTP transport listens beyond loopback
  artifacts.py        # Response types (ExplainPlanArtifact, ErrorResult)

tests/
  unit/               # Mostly no database; some use the Docker Postgres fixture
  integration/        # Real Postgres in Docker; dta/ holds the index advisor tests
  conftest.py         # Shared fixtures, Postgres version selection, strict mode
  utils.py            # Docker image build and container helpers, HypoPG pin
```

## Code conventions

`pyproject.toml` holds the full ruff and pyright configuration. The main points:

- **Async throughout.** Tool handlers and SQL operations are `async`; `await` database calls.
- **Line length** 150, double quotes (ruff format).
- **Imports**: one per line (`force-single-line`), enforced by ruff's isort rules.
- **Types**: pyright in standard mode on Python 3.12. Ruff lints with a Python 3.9 target.
- **Lint rules**: E, F, I, B, W, N, UP, RUF, with the ignores listed in `pyproject.toml`.
- Declare tool parameters with pydantic `Field(description=..., default=...)`.
- Tool handlers return `ResponseType`, built with `format_text_response()` or `format_error_response()`.
- Parameterized queries go through `SafeSqlDriver.execute_param_query(driver, sql, params)` with `{}`
  placeholders, not `%s` or `$1`.

### Adding a tool

1. Define it in `server.py` with `@mcp.tool`.
2. Get the driver from `get_sql_driver()` (see the hard rule above).
3. Add unit tests in `tests/unit/` and, where it touches the database, integration tests in
   `tests/integration/`.
4. Check its behavior in both unrestricted and restricted mode.

## Testing

- `uv run pytest` runs unit and integration tests against Postgres 12, 15, 16, 17, 18 and 19. It needs
  Docker, and the first run builds one `postgres-hypopg:<N>-hypopg<version>` image per version
  (`tests/Dockerfile.postgres-hypopg`, with `pg_stat_statements` and HypoPG).
- Choose versions with `PG_TEST_VERSIONS`, for example `PG_TEST_VERSIONS=15,19 uv run pytest`.
- `PG_TEST_STRICT=1` (set in CI) makes environment problems, and any skip not listed in
  `ALLOWED_STRICT_SKIPS` in `tests/conftest.py`, fail the run instead of skipping. Use it before you
  trust a green result. If you add a deliberate skip, add it to that list and say why.
- Async tests use `pytest-asyncio`.
- Supported versions: Postgres 15 through the newest release are supported and tested. 12 is a
  best-effort older representative. 13 and 14 are deliberately not tested.

### Index advisor (DTA)

The DTA integration tests (`tests/integration/dta/`, marker `dta`) are slow and planner-sensitive, so
PR CI leaves them out; only the full CI tier (tags, manual runs, daily) runs them. If you change
`src/postgres_mcp/index/` or anything the advisor depends on (SQL driver, hypothetical index handling,
`pg_stat_statements` queries), run them yourself:

```bash
PG_TEST_STRICT=1 PG_TEST_VERSIONS=15,19 uv run pytest -m dta
```

`test_diminishing_returns` is known to be flaky because it depends on the planner. If it fails, re-run
it once and say so in your report. Don't delete it or weaken it.

### HypoPG pin

Test images build HypoPG from the release tag `HYPOPG_VERSION` in `tests/utils.py`, never from master.
A weekly workflow (`.github/workflows/hypopg-update-check.yml`) opens an issue when a newer stable
release is out. To bump it: change the constant, run the full matrix (`workflow_dispatch` on the CI
workflow, or `uv run pytest` locally), and fix whatever the new HypoPG changed.

## CI

`.github/workflows/build.yml`: PRs and pushes to `main` run Postgres 15 and 19 without DTA. Tags,
the manual "Run workflow" button and a daily schedule run all six versions with DTA. The daily run
skips if that exact commit already passed a full run. A version tag push also publishes the package to
PyPI after all checks pass, through Trusted Publishing and the `pypi` environment. PyPI matches on
those names, so don't rename the workflow file or the environment. Branch protection should require the single
`postgres-mcp-ci` check.

## Commits

- Prefix the subject with a lowercase type when one fits (`feat:`, `fix:`, `refactor:`, `test:`,
  `ci:`, `docs:`, `chore:`), with no scope, and write it in the imperative.
  Example: `fix: Support PostgreSQL 12 in get_top_queries`.
- Keep the subject under 72 characters. Add a body when the reason for the change isn't obvious.
- Squash merges append the PR number, for example `(#245)`.

## Dependencies

- Use `uv` for development, not pip or pipx. The build backend is hatchling.
- Main libraries: `mcp` (FastMCP), psycopg 3 (async), `pglast` (SQL parsing for restricted mode),
  pydantic, and `instructor` with `openai` for the experimental LLM index optimizer (`method="llm"`,
  which needs `OPENAI_API_KEY`).
- Add dev dependencies to `[dependency-groups] dev` in `pyproject.toml`.
