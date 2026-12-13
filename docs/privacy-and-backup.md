# Privacy, backup, and uninstall

## Privacy model

- Your notes, chunks, embeddings, and graph are stored in a **plaintext**
  DuckDB file per vault under `~/.duckvault/vaults/<vault-id>/vault.db`.
  Anyone who can read that file can read your notes. Directories are
  created `0700` and files `0600` where POSIX permissions are supported;
  on Windows the file is protected by your user account/parent folder ACLs.
- After the one-time `setup`/`init` download, DuckVault works **fully
  offline**: no telemetry, no cloud calls, no note content in logs or
  error records (only paths and error codes are recorded as failures).
- Back up the vault and its `~/.duckvault/vaults/<vault-id>/` directory
  together if you want to move machines. `DUCKVAULT_HOME` relocates all state.

## Backup / restore

1. Stop the daemon: `duckvault daemon stop <vault>`.
2. Copy `~/.duckvault/vaults/<vault-id>/` (contains `vault.db`, `backups/`).
3. On the new machine: install DuckVault, copy the directory back to the
   same relative location (or set `DUCKVAULT_HOME`), then
   `duckvault setup <vault>` to re-register clients.

Automatic backups are also created before schema migrations, legacy
migration, and reindex (in the vault's `backups/` folder); a failed rebuild
leaves the original database intact.

## Uninstall

```bash
duckvault remove <vault>               # stop daemon + remove client entries
# Or remove the default index at the same time
duckvault remove <vault> --delete-db --yes
uv tool uninstall mcp-duckvault        # after removing all desired vaults
```

DuckVault leaves the Markdown notes, index backups, logs, custom databases and
model cache in place. Backups may contain plaintext note content. Remove any
manually added Codex TOML entries yourself. For JSON clients, DuckVault keeps
the existing POSIX permissions when replacing a configuration file and creates
private backups alongside it. Those backups may contain client credentials.
