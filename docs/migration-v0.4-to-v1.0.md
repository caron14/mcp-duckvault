# Migrating from v0.4 to v1.0

v1.0 is a user-experience release: setup, lifecycle commands, agent
guidance, docs, and distribution. Your index format and MCP structured
contract remain compatible (additive fields only: `hint` on errors/empty
results, `title` on search items).

## Upgrade steps

```bash
duckvault update --execute          # or: uv tool upgrade mcp-duckvault
duckvault daemon restart <vault>    # run the new daemon code
duckvault doctor <vault>            # verify (version consistency included)
duckvault setup <vault>             # optional: re-register with absolute paths
```

`setup` re-runs are idempotent: existing indexes are reused, client configs
are backed up and merged, other MCP servers are untouched.

## What changed for users

- New: `setup`, `list`, `remove`, `logs`, `config`, `update` commands and
  `doctor --fix` / `--fix-dry-run`.
- `init` now writes an absolute executable path and a per-vault server name
  (e.g. `duckvault-my-vault`) instead of a bare `duckvault`, fixing GUI
  clients that cannot find PATH binaries.
- `visualize` pauses/restarts the daemon automatically.
- Human-readable CLI output; `--json` output is unchanged.
- Errors and empty search results include a `hint` with the next step.
- Graph tools accept absolute in-vault paths, `doc:` prefixes, missing
  `.md`, and unique basenames (ambiguous basenames are reported).

## If you see “reindex required”

Only needed if you changed the embedding backend/model
(`DUCKVAULT_EMBEDDING_BACKEND=onnx`):

```bash
duckvault daemon stop <vault>
duckvault reindex <vault>
```

## Pre-v0.4 users

The bare form `duckvault <vault>` was removed in v0.4 and now prints a
migration hint (`duckvault setup <vault>`). Legacy shared databases are
handled by `duckvault migrate-legacy <vault>`, which backs up first and
rebuilds a per-vault index.
