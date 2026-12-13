# Troubleshooting

Find your symptom below. Every DuckVault error carries a `hint` with the
concrete next step; `duckvault doctor <vault>` re-checks everything and
`--fix` applies safe repairs.

## “The MCP server does not start / times out in my client”

Most common cause: the client could not find the `duckvault` executable
(GUI clients often do not inherit your shell PATH).

1. Re-run `duckvault setup <vault> --client <your-client>` — v1.0 writes an
   **absolute** command path into client configs.
2. Check the built-in state: `duckvault doctor <vault>`.
3. Read the daemon log: `duckvault logs <vault>`.
4. On Windows, open a **new terminal** after installing uv/tools so PATH refreshes.

## “Search returns nothing”

1. Ask the assistant to check index status, or run `duckvault status <vault>`.
2. Run `duckvault sync <vault>` once, then search again.
3. If a note is missing entirely, check exclusions:
   `duckvault explain-ignore <vault> <relative/path.md> --json`.
   `.obsidian` and `.trash` are always excluded; add patterns to
   `<vault>/.vaultignore`.
4. Try dropping any tag filter — tags must match a whole normalized tag.

## “It says reindex is required”

This happens after upgrades that change parsing/embedding. Your old index is
preserved. Run exactly:

```bash
duckvault daemon stop <vault>
duckvault reindex <vault>
```

## “Vault has not been initialized” (NOT_INITIALIZED)

```bash
duckvault setup <vault>
```

## Slow or large downloads

The one-time setup downloads PyTorch (via sentence-transformers), the E5
model (~470 MB) and the DuckDB VSS extension.

- CPU-only PyTorch is much smaller: `uv tool install mcp-duckvault --torch-backend cpu`.
- Lighter runtime: `uv tool install 'mcp-duckvault[onnx]'` and set
  `DUCKVAULT_EMBEDDING_BACKEND=onnx` so search runs on ONNX Runtime.
- Behind a proxy/offline mirror: pre-download once elsewhere, then copy
  `~/.duckvault/models` to the target machine (same OS/arch recommended).

## “Ambiguous file name” errors from graph tools

Two notes share a basename (e.g. `a/note.md`, `b/note.md`). Pass the full
vault-relative path instead of just `note.md`.

## Daemon trouble

```bash
duckvault daemon status <vault>
duckvault daemon restart <vault>
duckvault logs <vault> --tail 100
duckvault doctor <vault> --fix
```

After upgrading DuckVault (`duckvault update`), restart daemons so they run
the new code: `duckvault daemon restart <vault>` (doctor checks versions).

## Still stuck?

Open an issue with the output of (these contain no note bodies):

```bash
duckvault doctor <vault> --json
duckvault status <vault> --json
duckvault logs <vault> --tail 50
```
