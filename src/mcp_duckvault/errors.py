"""Stable, user-facing DuckVault errors."""

from __future__ import annotations


class DuckVaultError(RuntimeError):
    """Base error carrying a stable code and retry hint.

    ``hint``/``next_action`` are additive, optional fields (v1.0 UX): they tell
    humans and MCP agents the concrete next step without changing the stable
    ``code``/``message``/``retryable`` contract.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        hint: str | None = None,
        next_action: str | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.hint = hint
        self.next_action = next_action

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.hint:
            payload["hint"] = self.hint
        if self.next_action:
            payload["next_action"] = self.next_action
        return payload


# Concrete recovery guidance keyed by stable error code. Keep this table in
# sync with docs/troubleshooting.md; tests assert every code raised with a
# known code carries a hint.
ERROR_HINTS: dict[str, tuple[str, str | None]] = {
    "NOT_INITIALIZED": (
        "Run 'duckvault setup <vault-path>' to prepare the model, index, and "
        "MCP client configuration in one step.",
        None,
    ),
    "DAEMON_NOT_READY": (
        "The index is still preparing. Wait a moment and retry, or call "
        "get_index_status to see the current state.",
        None,
    ),
    "DAEMON_NOT_RUNNING": (
        "The daemon is stopped. 'duckvault serve <vault>' or any sync/status "
        "command will start it automatically.",
        None,
    ),
    "DAEMON_UNREACHABLE": (
        "The daemon endpoint is not responding. Check 'duckvault logs <vault>' "
        "and 'duckvault doctor <vault>'.",
        "duckvault doctor <vault>",
    ),
    "DAEMON_FAILED": (
        "Daemon initialization failed. Run 'duckvault doctor <vault>' for "
        "per-check repairs and 'duckvault logs <vault>' for details.",
        "duckvault doctor <vault>",
    ),
    "DAEMON_START_TIMEOUT": (
        "The daemon did not become reachable in time. Inspect the daemon log "
        "shown in the message, then run 'duckvault doctor <vault>'.",
        None,
    ),
    "REINDEX_REQUIRED": (
        "The index must be rebuilt after an upgrade. Stop the daemon, then run "
        "the reindex command in the message.",
        None,
    ),
    "REINDEX_FAILED": (
        "Reindexing failed but the original database and its backup are preserved. "
        "Fix the cause shown by 'duckvault doctor <vault>' and retry.",
        "duckvault doctor <vault>",
    ),
    "INVALID_ARGUMENT": (
        "Check the argument against the tool description: path must be a "
        "vault-relative POSIX path such as 'notes/project.md'.",
        None,
    ),
    "ARGUMENT_TOO_LARGE": (
        "Shorten the value: queries and paths are limited to 4096 characters.",
        None,
    ),
}


def hint_for(code: str) -> str | None:
    entry = ERROR_HINTS.get(code)
    return entry[0] if entry else None


def with_hint(exc: DuckVaultError) -> DuckVaultError:
    """Fill hint/next_action from the table when not already set."""
    if not exc.hint:
        entry = ERROR_HINTS.get(exc.code)
        if entry:
            exc.hint = entry[0]
            if not exc.next_action:
                exc.next_action = entry[1]
    return exc


class VaultIdentityError(DuckVaultError):
    """Raised before a database can be used for a different vault."""

    def __init__(self, message: str):
        super().__init__(
            "VAULT_IDENTITY_MISMATCH",
            message,
            hint=(
                "This database belongs to another vault or is a legacy database. "
                "Run 'duckvault setup <vault>' for a fresh per-vault index, or "
                "'duckvault migrate-legacy <vault>' to rebuild from the old database."
            ),
        )
