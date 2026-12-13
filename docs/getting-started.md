# Getting started with DuckVault-MCP

DuckVault gives your AI assistant semantic + graph search over your local
Obsidian/Markdown vault. Everything runs offline after a one-time download
(embedding model + DuckDB VSS extension, several hundred MB in total).

## 1. Install the prerequisites (once per machine)

You need Python 3.11+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).
`uv` can install a suitable Python for you (`uv python install`), so you do
not need a system Python first.

| OS | Install uv |
|---|---|
| macOS / Linux | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| Windows (PowerShell) | `irm https://astral.sh/uv/install.ps1 \| iex` |
| Windows (winget) | `winget install --id=astral-sh.uv -e` |
| macOS (Homebrew) | `brew install uv` |

Open a **new terminal** after installing so your PATH is refreshed.

## 2. Install DuckVault

```bash
uv tool install mcp-duckvault
duckvault --version
```

Alternatives: `pipx install mcp-duckvault`, or in a virtual environment
`pip install mcp-duckvault`. On slow networks you can force CPU-only
PyTorch (much smaller download) with your package manager's CPU index;
see [troubleshooting](troubleshooting.md#slow-or-large-downloads).

## 3. Set up your vault (one command)

```bash
duckvault setup /absolute/path/to/your/vault
```

`setup` will:

1. Preview what will be indexed (files, size, exclusions) before downloading.
2. Download the model/VSS once, build your private per-vault index under
   `~/.duckvault/vaults/<id>/`, and run an offline smoke test.
3. Register the server with detected MCP clients (Claude Desktop,
   Claude Code, Cursor, VS Code, Windsurf, Gemini CLI) by **merging** into
   their config files — existing entries are preserved and a timestamped
   backup is written first. Codex (TOML) gets a printed snippet instead.
4. Print the exact sentence to type to your assistant.

Useful variants:

```bash
duckvault setup                      # interactive vault picker (detects Obsidian vaults)
duckvault setup ~/Vault --client claude-desktop --client cursor
duckvault setup ~/Vault --print-only # show snippets, write nothing
duckvault setup ~/Vault --dry-run    # preview only
duckvault setup ~/Vault --non-interactive --json   # scripts/CI
```

Restart your MCP client (or start a new session) after setup, then ask:

> Search my notes for <topic>. / 「私のノートから『…』について探して」

## 4. Verify or repair

```bash
duckvault doctor <vault>          # human-readable checks with fixes
duckvault doctor <vault> --fix    # apply safe repairs (daemon, missing setup)
duckvault status <vault> --json   # machine-readable state
duckvault list                    # all registered vaults
duckvault logs <vault> --tail 50  # daemon log
```

## Advanced

- `setup --db-path FILE` and `config --db-path FILE` include the absolute database
  path in the generated server arguments. Pass the same path when running
  commands such as `doctor` and `sync`. The generated configuration also carries
  any explicit DuckVault home and embedding backend settings into GUI clients.
- `DUCKVAULT_EMBEDDING_BACKEND=onnx` with the `onnx` extra
  (`uv tool install 'mcp-duckvault[onnx]'`) uses ONNX Runtime instead of
  PyTorch. Switching backend changes the index signature and triggers a
  guided reindex (see migration guide).
- `DUCKVAULT_HOME` moves all DuckVault state (default `~/.duckvault`).
