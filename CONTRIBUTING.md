# Contributing

Thanks for helping make DuckVault easy to install and use.

## Development setup

```bash
uv sync --extra dev   # plain `uv run` omits dev extras (pytest-timeout/black/isort)
uv run pytest
uv run black src tests .github/scripts
uv run isort src tests .github/scripts
```

- Python 3.11+ (see `pyproject.toml`). Line length 100, py311 target.
- Hermetic tests must not download models or load VSS: use the
  `database_factory` fixture or mark tests `@pytest.mark.vss`.
- MCP tools must be added to **both** `mcp_server.py` and `mcp_proxy.py`
  with identical signatures; contract tests enforce parity.
- Never print to stdout in `serve` mode (MCP JSON-RPC framing); log to
  stderr. Never log note bodies or put them in failure records.
- Changing parser/chunking/graph/model versions requires bumping the
  matching constant in `db_manager.py` (index signature), with tests.

## Docs

Client config snippets in docs are generated from
`src/mcp_duckvault/client_config.py`; update the adapter table there first.
English is the default documentation language; Japanese translations are
welcome — keep `README.md` and `README.ja.md` in sync.

## Pull requests

Describe the user-visible change, add/extend tests, and note any
contract changes (MCP JSON remains additive-only unless the change is
documented as breaking with a migration note).
