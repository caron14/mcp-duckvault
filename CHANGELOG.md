# Changelog

All notable changes to DuckVault-MCP are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-13

The user-experience major release: install, set up, use, repair, and
uninstall DuckVault without hand-editing JSON or typing absolute paths.

### Added

- `duckvault setup`: one-command onboarding (vault detection, preflight
  preview, init, client registration, verification) with
  `--print-only` / `--dry-run` / `--non-interactive` / `--json` modes.
- MCP client adapters (Claude Desktop, Claude Code, Cursor, VS Code,
  Windsurf, Gemini CLI) with safe JSON merge, timestamped backups,
  per-vault server names, and absolute executable paths; Codex gets a
  printed TOML snippet.
- Lifecycle commands: `list`, `remove`, `logs`, `config`, `update`.
- `doctor --fix` / `--fix-dry-run`, human-readable check labels, fast
  model-cache check, and daemon/CLI version-consistency check.
- MCP server `instructions`, richer tool descriptions, read-only
  annotations, and guided prompts (`find_in_my_notes`,
  `explore_related_notes`, `daily_review`) on both MCP surfaces.
- Additive `hint` field on errors and empty results, `title` on search
  items, and `next_steps`/`try_prompt` in init JSON.
- Tolerant graph-tool paths: absolute in-vault paths, `doc:` prefix,
  missing `.md`, unique basenames; ambiguous names are reported.
- `DUCKVAULT_EMBEDDING_BACKEND=onnx` support with the new `onnx` extra
  (distinct model id forces a guided reindex when switching).
- Docs: `docs/getting-started.md`, `docs/usage.md`,
  `docs/troubleshooting.md`, `docs/privacy-and-backup.md`,
  `docs/migration-v0.4-to-v1.0.md`, Japanese README, MCP Registry
  `server.json`, CONTRIBUTING and issue templates.

### Changed

- `init`/`setup` write absolute command paths and per-vault server names.
- Human-readable CLI output for init/sync/status/doctor
  (`--json` contracts unchanged).
- `visualize` pauses and restarts the daemon automatically
  (`--keep-stopped` to opt out).
- Bare `duckvault <vault>` now prints a migration hint instead of a raw
  Click error.

### Fixed

- GUI MCP clients that could not find a bare `duckvault` on PATH.
- Model-loader banners polluting CLI stdout during doctor/init.

[1.0.0]: https://github.com/caron14/mcp-duckvault/releases/tag/v1.0.0
