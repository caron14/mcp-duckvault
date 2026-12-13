"""DuckVault command-line interface."""

import contextlib
import hashlib
import json
import logging
import os
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Optional

import click
import duckdb
from filelock import FileLock, Timeout
from huggingface_hub import snapshot_download

from .client_config import (
    CLIENTS,
    candidate_config_paths,
    discover_client_configs,
    find_vault_candidates,
    is_vault_server,
    merge_server_entry,
    remove_server_entries,
    resolve_duckvault_command,
    server_name_for_vault,
    snippet_for_client,
)
from .daemon import DaemonClient, DuckVaultDaemon, ensure_daemon
from .db_manager import DatabaseManager, safe_database_permissions
from .errors import DuckVaultError, with_hint
from .graph_repository import GraphRepository
from .graph_visualizer import write_graph_visualization
from .indexer import EmbeddingModel, VaultIndexer
from .mcp_proxy import create_proxy_server
from .vault_identity import VaultLayout, duckvault_home, model_cache_path

logger = logging.getLogger("mcp_duckvault")


def setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )


def _emit(payload: dict[str, object], json_output: bool) -> None:
    if json_output:
        click.echo(json.dumps(payload, ensure_ascii=False, default=str))
        return
    for key, value in payload.items():
        if value is not None:
            click.echo(f"{key}: {value}")


def _fail(exc: Exception, json_output: bool = False) -> None:
    if isinstance(exc, DuckVaultError):
        payload = with_hint(exc).as_dict()
    else:
        payload = {"code": type(exc).__name__, "message": str(exc), "retryable": False}
    if json_output:
        click.echo(json.dumps({"status": "failed", "error": payload}), err=False)
    else:
        click.echo(f"Error [{payload['code']}]: {payload['message']}", err=True)
        if payload.get("hint"):
            click.echo(f"Hint: {payload['hint']}", err=True)
        if payload.get("next_action"):
            click.echo(f"Next: {payload['next_action']}", err=True)
    raise click.exceptions.Exit(1)


TRY_PROMPT = (
    "Ask your AI assistant: 'Search my notes for ...' "
    "(日本語: 「私のノートから『…』について探して」)"
)


def _fmt_bytes(value: object) -> str:
    try:
        n = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GiB"


def _sync_sentence(sync: dict[str, object] | None) -> str:
    if not sync:
        return ""
    parts = [
        f"scanned {sync.get('scanned', 0)}",
        f"indexed {sync.get('indexed', 0)}",
        f"skipped {sync.get('skipped', 0)}",
        f"deleted {sync.get('deleted', 0)}",
        f"excluded {sync.get('excluded', 0)}",
    ]
    failed = sync.get("failed", 0)
    if failed:
        parts.append(f"FAILED {failed}")
    return ", ".join(parts)


def _print_preflight(plan: dict[str, object]) -> None:
    click.echo(
        "Vault preview: "
        f"{plan.get('scanned', 0)} markdown file(s) to consider, "
        f"{plan.get('indexed', 0)} to index, {plan.get('skipped', 0)} unchanged, "
        f"{plan.get('excluded', 0)} excluded, {plan.get('failed', 0)} problematic, "
        f"total {_fmt_bytes(plan.get('total_bytes', 0))}."
    )
    click.echo(
        "First run downloads the embedding model and the DuckDB VSS "
        "extension (several hundred MB) once; afterwards everything is offline."
    )


def _print_init_human(result: dict[str, object]) -> None:
    click.echo(f"Status: {result.get('status')} ({_sync_sentence(result.get('sync'))})")  # type: ignore[arg-type]
    failures = (result.get("sync") or {}).get("failures", [])  # type: ignore[attr-defined]
    for failure in failures[:10]:
        click.echo(f"  failed: {failure.get('path')} [{failure.get('error_code')}]")
    click.echo(f"MCP server entry written to: {result.get('mcp_config')}")
    if "clients" not in result:
        click.echo("Next: run 'duckvault setup <vault>' if you have not registered")
        click.echo("this vault with your MCP client yet, then restart the client.")
    click.echo(TRY_PROMPT)
    if result.get("retry_command"):
        click.echo(f"Retry: {result['retry_command']}")


@contextlib.contextmanager
def _quiet_stdout():
    """Keep CLI-only library banners (model loaders) out of stdout."""
    with contextlib.redirect_stdout(sys.stderr):
        yield


def _db_path(layout: VaultLayout, custom: str | None) -> str:
    return str(Path(custom).expanduser().resolve()) if custom else str(layout.db_path)


def _initialize_vault(
    vault_path: str,
    *,
    custom_db_path: str | None = None,
    max_file_size: int | None = None,
) -> dict[str, object]:
    layout = VaultLayout.for_vault(vault_path, create=True)
    selected_db = _db_path(layout, custom_db_path)
    model_cache = model_cache_path(create=True)
    os.environ["SENTENCE_TRANSFORMERS_HOME"] = str(model_cache)

    DatabaseManager.prepare_vss(selected_db)
    model = EmbeddingModel()
    # Explicit initialization is the only path allowed to download the model.
    with _quiet_stdout():
        model.model
    os.environ["HF_HUB_OFFLINE"] = "1"
    offline_model = EmbeddingModel(model.repo_id, allow_download=False, backend=model.backend)
    with _quiet_stdout():
        offline_model.model

    db = DatabaseManager(selected_db, identity=layout.identity)
    try:
        db.initialize_schema(offline_model.dimension, model_id=offline_model.model_name)
        if db._config("index_state") in {"reindex_required", "reindex_failed"}:
            raise DuckVaultError(
                "REINDEX_REQUIRED",
                f"The Vault index must be rebuilt: run "
                f"'duckvault reindex {layout.identity.normalized_path}'.",
                retryable=True,
                hint=f"Run: duckvault reindex {layout.identity.normalized_path}",
            )
        summary = VaultIndexer(
            str(layout.identity.normalized_path),
            db,
            model=offline_model,
            max_file_size=max_file_size,
        ).full_sync()
        # A query embedding plus a DB read proves the offline search path is operational,
        # including for an empty Vault.
        offline_model.encode(["duckvault initialization smoke test"], is_query=True)
        db.conn.execute("SELECT count(*) FROM chunks").fetchone()
    finally:
        db.close()
    safe_database_permissions(selected_db)
    return _initialization_result(layout, custom_db_path, summary.as_dict())


def _initialization_result(
    layout: VaultLayout, custom_db_path: str | None, sync: dict[str, object]
) -> dict[str, object]:
    server_name = server_name_for_vault(layout.identity.normalized_path)
    generated = snippet_for_client(
        "claude-desktop",
        layout.identity.normalized_path,
        server_name=server_name,
        db_path=custom_db_path,
    )
    layout.generated_mcp_config_path.write_text(
        json.dumps(generated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    try:
        layout.generated_mcp_config_path.chmod(0o600)
    except OSError:
        pass
    result = {
        "status": sync["status"],
        "vault_id": layout.identity.vault_id,
        "vault_path": str(layout.identity.normalized_path),
        "database": _db_path(layout, custom_db_path),
        "model_cache": str(model_cache_path()),
        "mcp_config": str(layout.generated_mcp_config_path),
        "sync": sync,
        "offline_ready": True,
        "server_name": server_name,
        "next_steps": [
            f"duckvault setup {layout.identity.normalized_path} "
            "--client all  # register with your MCP client(s)",
            TRY_PROMPT,
        ],
        "try_prompt": TRY_PROMPT,
    }
    if sync["status"] != "complete":
        result["retry_command"] = f"duckvault sync {layout.identity.normalized_path} --json"
    return result


def _preflight_plan(vault_path: str, *, max_file_size: int | None = None) -> dict[str, object]:
    indexer = VaultIndexer(
        vault_path,
        DatabaseManager(":memory:"),
        max_file_size=max_file_size,
    )
    return indexer.plan_sync().as_dict()


class FriendlyGroup(click.Group):
    """Group that turns the pre-v0.4 form into guidance."""

    def get_command(self, ctx, cmd_name):
        cmd = super().get_command(ctx, cmd_name)
        if cmd is None and cmd_name:
            candidate = Path(cmd_name).expanduser()
            if candidate.exists() and candidate.is_dir():
                click.echo(
                    f"'duckvault {cmd_name}' looks like the old bare-vault form, "
                    "which has been removed.",
                    err=True,
                )
                click.echo(f"Run instead: duckvault setup {cmd_name}", err=True)
                raise click.exceptions.Exit(2)
        return cmd


@click.group(cls=FriendlyGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose logging on stderr.")
@click.version_option(version=version("mcp-duckvault"), prog_name="duckvault")
def main(verbose: bool) -> None:
    """Initialize, inspect, and serve local Markdown Vault indexes."""
    setup_logging(verbose)


@main.command("init")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--db-path", type=click.Path(dir_okay=False), help="Advanced custom DB path.")
@click.option(
    "--non-interactive",
    is_flag=True,
    help="Never prompt (deterministic; see 'setup' for the wizard).",
)
@click.option("--json", "json_output", is_flag=True, help="Emit one JSON result on stdout.")
@click.option(
    "--max-file-size",
    type=click.IntRange(min=1),
    help="Maximum Markdown file size in bytes (default: 10 MiB).",
)
def init_command(
    vault_path: Path,
    db_path: str | None,
    non_interactive: bool,
    json_output: bool,
    max_file_size: int | None,
) -> None:
    """Prepare VSS/model, create the DB, sync, and generate MCP configuration."""
    del non_interactive  # Initialization is deterministic; destructive choices are separate commands.
    try:
        preflight = _preflight_plan(str(vault_path), max_file_size=max_file_size)
        if not json_output:
            _print_preflight(preflight)
        result = _initialize_vault(
            str(vault_path), custom_db_path=db_path, max_file_size=max_file_size
        )
        result["preflight"] = preflight
        if json_output:
            _emit(result, True)
        else:
            _print_init_human(result)
        if result["status"] == "partial":
            raise click.exceptions.Exit(2)
        if result["status"] == "failed":
            raise click.exceptions.Exit(1)
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(exc, json_output)


def _resolve_setup_vault(
    vault_path: Path | None, *, non_interactive: bool, json_output: bool
) -> Path:
    if vault_path is not None:
        return vault_path
    if non_interactive or json_output:
        raise DuckVaultError(
            "INVALID_ARGUMENT",
            "A vault path is required in non-interactive mode.",
            hint="Run: duckvault setup /absolute/path/to/vault",
        )
    candidates = find_vault_candidates()
    if candidates:
        click.echo("Found likely Obsidian vaults:")
        for index, candidate in enumerate(candidates, start=1):
            click.echo(f"  {index}. {candidate['path']} ({candidate['source']})")
        default = str(candidates[0]["path"])
    else:
        click.echo("No vault was detected automatically.")
        default = str(Path.cwd())
    chosen = click.prompt("Vault folder path", default=default)
    resolved = Path(chosen).expanduser().resolve()
    if not resolved.is_dir():
        raise DuckVaultError(
            "INVALID_ARGUMENT",
            f"Vault folder does not exist: {resolved}",
            hint="Check the path, or open Obsidian and copy the vault location.",
        )
    return resolved


def _unique_server_name(config_path: Path, client_id: str, vault_str: str, base: str) -> str:
    adapter_format = CLIENTS[client_id].format
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return base
    section = data.get(adapter_format) if isinstance(data, dict) else None
    if not isinstance(section, dict):
        return base
    if base in section and is_vault_server(section[base], vault_str):
        return base
    for existing_name, entry in section.items():
        if isinstance(existing_name, str) and is_vault_server(entry, vault_str):
            return existing_name
    if base not in section:
        return base

    suffix = hashlib.sha256(vault_str.encode("utf-8")).hexdigest()[:6]
    name = f"{base}-{suffix}"
    index = 2
    while name in section and not is_vault_server(section[name], vault_str):
        name = f"{base}-{suffix}-{index}"
        index += 1
    return name


def _register_clients(
    vault_str: str, client_options: tuple[str, ...], *, base_name: str, db_path: str | None = None
) -> list[dict[str, object]]:
    explicit = [c for c in client_options if c != "all"]
    results: list[dict[str, object]] = []
    if explicit:
        targets = [
            {"client": cid, "path": str(candidate_config_paths(cid)[0])}
            for cid in explicit
            if candidate_config_paths(cid)
        ]
    else:
        targets = discover_client_configs(list(CLIENTS))
    for target in targets:
        cid = str(target["client"])
        adapter = CLIENTS[cid]
        config_path = Path(str(target["path"]))
        if not adapter.writable:
            snippet = snippet_for_client(cid, vault_str, server_name=base_name, db_path=db_path)
            results.append(
                {
                    "client": cid,
                    "status": "snippet_only",
                    "path": str(config_path),
                    "snippet": snippet,
                    "restart_hint": adapter.restart_hint,
                }
            )
            continue
        name = _unique_server_name(config_path, cid, vault_str, base_name)
        results.append(merge_server_entry(cid, config_path, name, vault_str, db_path=db_path))
    return results


def _setup_vault(
    vault_str: str, db_path: str | None, max_file_size: int | None
) -> dict[str, object]:
    layout = VaultLayout.for_vault(vault_str)
    if layout.endpoint_path.exists():
        try:
            DaemonClient(layout, timeout=1).health()
        except DuckVaultError as exc:
            if exc.code not in {"DAEMON_NOT_RUNNING", "DAEMON_UNREACHABLE"}:
                raise
        else:
            client = ensure_daemon(layout, db_path=db_path)
            params = {"max_file_size": max_file_size} if max_file_size is not None else {}
            sync = client.call("sync", params, request_timeout=3600.0)
            return _initialization_result(layout, db_path, sync)
    with _exclusive_vault(layout):
        return _initialize_vault(vault_str, custom_db_path=db_path, max_file_size=max_file_size)


@main.command("setup")
@click.argument(
    "vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path), required=False
)
@click.option(
    "--client",
    "clients",
    multiple=True,
    type=click.Choice([*CLIENTS.keys(), "all"]),
    help="MCP client to register with (repeatable; default: all detected).",
)
@click.option("--db-path", type=click.Path(dir_okay=False), help="Advanced custom DB path.")
@click.option("--print-only", is_flag=True, help="Print config snippets; write nothing.")
@click.option("--dry-run", is_flag=True, help="Preview only: no init, no config writes.")
@click.option("--non-interactive", is_flag=True, help="Never prompt; vault path is required.")
@click.option("--json", "json_output", is_flag=True, help="Emit one JSON result on stdout.")
@click.option(
    "--max-file-size",
    type=click.IntRange(min=1),
    help="Maximum Markdown file size in bytes (default: 10 MiB).",
)
def setup_command(
    vault_path: Path | None,
    clients: tuple[str, ...],
    db_path: str | None,
    print_only: bool,
    dry_run: bool,
    non_interactive: bool,
    json_output: bool,
    max_file_size: int | None,
) -> None:
    """Set up a vault end to end: check prerequisites, index, register with your MCP client."""
    try:
        resolved = _resolve_setup_vault(
            vault_path, non_interactive=non_interactive, json_output=json_output
        )
        vault_str = str(VaultLayout.for_vault(resolved).identity.normalized_path)
        base_name = server_name_for_vault(vault_str)
        command_str, _ = resolve_duckvault_command()
        preflight = _preflight_plan(vault_str, max_file_size=max_file_size)
        preview_only = dry_run or print_only
        if preview_only:
            selected = [c for c in clients if c != "all"] or list(CLIENTS.keys())
            snippets = {
                cid: snippet_for_client(cid, vault_str, server_name=base_name, db_path=db_path)
                for cid in selected
            }
            result: dict[str, object] = {
                "status": "planned",
                "vault_path": vault_str,
                "server_name": base_name,
                "command": command_str,
                "preflight": preflight,
                "snippets": snippets,
                "detected_clients": discover_client_configs(list(CLIENTS)),
                "try_prompt": TRY_PROMPT,
            }
            if json_output:
                _emit(result, True)
            else:
                _print_preflight(preflight)
                for cid, snippet in snippets.items():
                    click.echo(f"--- {cid} ---")
                    click.echo(
                        snippet.get("toml") or json.dumps(snippet, indent=2, ensure_ascii=False)
                    )
                click.echo("Preview only: nothing was initialized or written.")
            return
        if not json_output:
            _print_preflight(preflight)
        result = _setup_vault(vault_str, db_path, max_file_size)
        result["preflight"] = preflight
        registrations = _register_clients(vault_str, clients, base_name=base_name, db_path=db_path)
        if registrations:
            result["next_steps"] = [reg["restart_hint"] for reg in registrations] + [TRY_PROMPT]
        result["clients"] = registrations
        result["command"] = command_str
        if not registrations:
            result["client_note"] = (
                "No MCP client configuration was found automatically. "
                "Use 'duckvault config <vault> --client <name>' to print a "
                "snippet, or 'duckvault setup <vault> --client claude-desktop' "
                "to create one."
            )
        if json_output:
            _emit(result, True)
        else:
            _print_init_human(result)
            for reg in registrations:
                click.echo(
                    f"Client {reg.get('client')}: {reg.get('status')} "
                    f"({reg.get('path')}) server={reg.get('server_name', base_name)}"
                )
                if reg.get("backup"):
                    click.echo(f"  backup: {reg['backup']}")
                snippet = reg.get("snippet")
                if isinstance(snippet, dict) and "toml" in snippet:
                    click.echo(snippet["toml"])
                if reg.get("restart_hint"):
                    click.echo(f"  {reg['restart_hint']}")
            if not registrations:
                click.echo(str(result.get("client_note", "")))
            if result["status"] == "complete" and registrations:
                click.echo(
                    "Setup complete. Try asking your AI assistant a question about your notes."
                )
        if result["status"] == "partial":
            raise click.exceptions.Exit(2)
        if result["status"] == "failed":
            raise click.exceptions.Exit(1)
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(exc, json_output)


@main.command("list")
@click.option("--json", "json_output", is_flag=True)
def list_command(json_output: bool) -> None:
    """List registered vaults and their index state."""
    try:
        home = duckvault_home()
        vaults_root = home / "vaults"
        entries: list[dict[str, object]] = []
        if vaults_root.is_dir():
            for layout_dir in sorted(vaults_root.iterdir()):
                if not layout_dir.is_dir():
                    continue
                db_file = layout_dir / "vault.db"
                endpoint_path = layout_dir / "endpoint.json"
                if not db_file.exists() and not endpoint_path.exists():
                    continue
                entry: dict[str, object] = {
                    "vault_id": layout_dir.name,
                    "database": str(db_file),
                    "database_bytes": db_file.stat().st_size if db_file.exists() else 0,
                }
                status: dict[str, object] | None = None
                if endpoint_path.exists():
                    try:
                        status = DaemonClient(
                            SimpleNamespace(endpoint_path=endpoint_path),  # type: ignore[arg-type]
                            timeout=0.5,
                        ).call("status", {"failure_limit": 0})
                    except DuckVaultError:
                        status = None
                if status is None and db_file.exists():
                    db = DatabaseManager(str(db_file), read_only=True)
                    try:
                        db.connect(load_vss=False)
                        status = db.status(failure_limit=0)
                    except Exception as exc:  # corrupt/legacy keeps listing useful
                        entry["error"] = type(exc).__name__
                    finally:
                        db.close()
                if status is not None:
                    if status.get("db_path"):
                        db_file = Path(str(status["db_path"]))
                        entry["database"] = str(db_file)
                        entry["database_bytes"] = db_file.stat().st_size if db_file.exists() else 0
                    entry.update(
                        {
                            "vault_path": status.get("vault_path"),
                            "index_state": status.get("index_state"),
                            "last_sync": status.get("last_sync"),
                            "missing_vault": not (
                                status.get("vault_path")
                                and Path(str(status["vault_path"])).is_dir()
                            ),
                        }
                    )
                entries.append(entry)
        result = {"count": len(entries), "vaults": entries}
        if json_output:
            _emit(result, True)
        elif not entries:
            click.echo("No registered vaults yet. Run: duckvault setup <vault>")
        else:
            for entry in entries:
                click.echo(
                    f"{entry.get('vault_path') or entry.get('vault_id')} "
                    f"[{entry.get('index_state', 'not initialized')}] "
                    f"db={_fmt_bytes(entry.get('database_bytes', 0))}"
                    + (" (vault folder missing)" if entry.get("missing_vault") else "")
                    + (f" error={entry['error']}" if entry.get("error") else "")
                )
    except Exception as exc:
        _fail(exc, json_output)


@contextlib.contextmanager
def _exclusive_vault(layout: VaultLayout) -> Iterator[None]:
    """Exclude daemon startup and writers for the duration of a local operation."""
    if layout.root.is_symlink():
        raise DuckVaultError("INVALID_ARGUMENT", "Refusing a symlinked vault state directory.")
    layout.ensure()
    try:
        with (
            FileLock(str(layout.startup_lock_path), timeout=1),
            FileLock(str(layout.owner_lock_path), timeout=1),
        ):
            yield
    except Timeout as exc:
        raise DuckVaultError(
            "DAEMON_RUNNING", "Could not acquire exclusive ownership of the vault.", retryable=True
        ) from exc


def _delete_index(layout: VaultLayout) -> None:
    if layout.db_path.is_symlink():
        raise DuckVaultError("INVALID_ARGUMENT", "Refusing to delete a symlinked index.")
    if not layout.db_path.is_file():
        raise DuckVaultError("NOT_INITIALIZED", f"No default index exists at {layout.db_path}.")
    db = DatabaseManager(str(layout.db_path), identity=layout.identity, read_only=True)
    try:
        db.connect(load_vss=False)
        db.verify_vault_identity()
    finally:
        db.close()
    layout.db_path.unlink()
    layout.db_path.with_suffix(".db.wal").unlink(missing_ok=True)


@main.command("remove")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--delete-db", is_flag=True, help="Also delete the local index database.")
@click.option("--yes", is_flag=True, help="Skip confirmation prompts.")
@click.option(
    "--deregister/--no-deregister",
    default=True,
    show_default=True,
    help="Remove MCP client entries for this vault.",
)
@click.option("--json", "json_output", is_flag=True)
def remove_command(
    vault_path: Path,
    delete_db: bool,
    yes: bool,
    deregister: bool,
    json_output: bool,
) -> None:
    """Deregister a vault from MCP clients; optionally delete its local index."""
    try:
        layout = VaultLayout.for_vault(vault_path)
        vault_str = str(layout.identity.normalized_path)
        if delete_db and not yes:
            if json_output:
                raise DuckVaultError(
                    "INVALID_ARGUMENT",
                    "--delete-db requires --yes in --json mode.",
                    hint="Re-run with --yes, or remove interactively.",
                )
            if not click.confirm(
                f"Delete the local DuckDB index at {layout.db_path} and keep backups?"
            ):
                click.echo("Cancelled. No changes made.")
                return
        _stop_daemon(layout)
        if delete_db:
            with _exclusive_vault(layout):
                _delete_index(layout)
        removed_from: list[dict[str, object]] = []
        if deregister:
            for found in discover_client_configs():
                removed_from.append(
                    remove_server_entries(str(found["client"]), Path(str(found["path"])), vault_str)
                )
        result = {
            "vault_path": vault_str,
            "deregistered": removed_from,
            "deleted_db": delete_db,
            "database": str(layout.db_path),
            "retained": not delete_db,
        }
        if json_output:
            _emit(result, True)
        else:
            click.echo(f"Removed MCP registrations for {vault_str}.")
            click.echo(
                "Index database deleted."
                if delete_db
                else f"Index retained at {layout.db_path} (use --delete-db --yes to remove)."
            )
    except Exception as exc:
        _fail(exc, json_output)


@main.command("logs")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--tail", type=click.IntRange(min=0), default=100, show_default=True)
@click.option("-f", "--follow", is_flag=True, help="Keep following new log lines.")
def logs_command(vault_path: Path, tail: int, follow: bool) -> None:
    """Show the per-vault daemon log."""
    try:
        layout = VaultLayout.for_vault(vault_path)
        log_path = layout.daemon_log_path
        if not log_path.exists():
            click.echo(f"No daemon log yet at {log_path}")
            click.echo("The daemon writes here after its first start (serve/sync).")
            return

        def _print_new(handle, count: int | None) -> None:
            lines = []
            while True:
                line = handle.readline()
                if not line:
                    break
                lines.append(line)
            if count is not None:
                lines = lines[-count:] if count else []
            for line in lines:
                click.echo(line, nl=False)

        with log_path.open("r", encoding="utf-8", errors="replace") as handle:
            _print_new(handle, tail)
            if follow:
                click.echo("Following (Ctrl+C to stop)...", err=True)
                while True:
                    line = handle.readline()
                    if line:
                        click.echo(line, nl=False)
                    else:
                        time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        _fail(exc)


@main.command("config")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--client",
    type=click.Choice(list(CLIENTS.keys())),
    default="claude-desktop",
    show_default=True,
    help="MCP client to print a configuration snippet for.",
)
@click.option("--json", "json_output", is_flag=True)
@click.option("--db-path", type=click.Path(dir_okay=False), help="Advanced custom DB path.")
def config_command(vault_path: Path, client: str, json_output: bool, db_path: str | None) -> None:
    """Print the MCP configuration snippet for a vault and client."""
    try:
        layout = VaultLayout.for_vault(vault_path)
        vault_str = str(layout.identity.normalized_path)
        snippet = snippet_for_client(client, vault_str, db_path=db_path)
        if CLIENTS[client].format == "toml" and not json_output:
            click.echo(str(snippet["toml"]))
            return
        targets = candidate_config_paths(client)
        payload = {
            "client": client,
            "server_name": server_name_for_vault(vault_str),
            "config_path": str(targets[0]) if targets else None,
            "snippet": snippet,
        }
        if json_output:
            _emit(payload, True)
        else:
            click.echo(f"Add to: {payload['config_path']}")
            click.echo(json.dumps(snippet, indent=2, ensure_ascii=False))
            click.echo(CLIENTS[client].restart_hint)
    except Exception as exc:
        _fail(exc, json_output)


@main.command("update")
@click.option("--execute", is_flag=True, help="Run the upgrade command after showing it.")
@click.option("--check", "check_only", is_flag=True, help="Only show how to update (default).")
@click.option("--json", "json_output", is_flag=True)
def update_command(execute: bool, check_only: bool, json_output: bool) -> None:
    """Show (or run) the upgrade command for how DuckVault was installed."""
    try:
        current = version("mcp-duckvault")
        prefix = Path(sys.prefix)
        if (prefix / "uv-receipt.toml").is_file():
            command = ["uv", "tool", "upgrade", "mcp-duckvault"]
            method = "uv tool"
        elif (prefix / "pipx_metadata.json").is_file():
            command = ["pipx", "upgrade", "mcp-duckvault"]
            method = "pipx"
        else:
            command = [sys.executable, "-m", "pip", "install", "--upgrade", "mcp-duckvault"]
            method = "pip"
        rendered = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
        result = {
            "current_version": current,
            "method": method,
            "command": rendered,
            "after_update": (
                "Restart each vault daemon so it runs the new code: "
                "duckvault daemon restart <vault>"
            ),
        }
        ran = False
        exit_code = 0
        if execute and not check_only:
            if not json_output:
                click.echo(f"Running: {rendered}")
            completed = subprocess.run(
                command, check=False, stdout=sys.stderr if json_output else None
            )
            ran = True
            exit_code = completed.returncode
            result["executed"] = True
            result["exit_code"] = exit_code
        if json_output:
            _emit(result, True)
        else:
            click.echo(f"Current version: {current} (installed via {method})")
            click.echo(f"To update: {rendered}")
            click.echo(result["after_update"])
            if not ran:
                click.echo("Re-run with --execute to run it now.")
        if exit_code:
            raise click.exceptions.Exit(exit_code)
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(exc, json_output)


@main.command("serve")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--db-path", type=click.Path(dir_okay=False), help="Advanced custom DB path.")
def serve_command(vault_path: Path, db_path: str | None) -> None:
    """Run a lightweight stdio MCP proxy for a Vault."""
    try:
        layout = VaultLayout.for_vault(vault_path)
        client = ensure_daemon(layout, db_path=db_path)
        create_proxy_server(client).run()
    except Exception as exc:
        _fail(exc)


@main.command("sync")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--db-path", type=click.Path(dir_okay=False), help="Advanced custom DB path.")
@click.option("--json", "json_output", is_flag=True)
@click.option("--dry-run", is_flag=True, help="Preview changes without updating the database.")
@click.option("--max-file-size", type=click.IntRange(min=1), help="Maximum Markdown bytes.")
def sync_command(
    vault_path: Path,
    db_path: str | None,
    json_output: bool,
    dry_run: bool,
    max_file_size: int | None,
) -> None:
    """Synchronize a Vault through its single-writer daemon."""
    try:
        layout = VaultLayout.for_vault(vault_path)
        selected_db = _db_path(layout, db_path)
        if dry_run:
            if not Path(selected_db).exists():
                raise DuckVaultError("NOT_INITIALIZED", "Vault has not been initialized.")
            db = DatabaseManager(selected_db, identity=layout.identity, read_only=True)
            try:
                db.connect(load_vss=False)
                result = (
                    VaultIndexer(
                        str(layout.identity.normalized_path),
                        db,
                        max_file_size=max_file_size,
                    )
                    .plan_sync()
                    .as_dict()
                )
            finally:
                db.close()
        else:
            params = {"max_file_size": max_file_size} if max_file_size is not None else {}
            result = ensure_daemon(layout, db_path=db_path).call(
                "sync", params, request_timeout=3600.0
            )
        if json_output:
            _emit(result, True)
        else:
            click.echo(
                f"Sync ({'preview' if dry_run else result.get('status')}): {_sync_sentence(result)}"
            )
            for failure in result.get("failures", [])[:10]:
                click.echo(f"  failed: {failure.get('path')} [{failure.get('error_code')}]")
        if result["status"] == "partial":
            raise click.exceptions.Exit(2)
        if result["status"] == "failed":
            raise click.exceptions.Exit(1)
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(exc, json_output)


@main.command("explain-ignore")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("path", type=click.Path(path_type=Path))
@click.option("--json", "json_output", is_flag=True)
def explain_ignore_command(vault_path: Path, path: Path, json_output: bool) -> None:
    """Explain whether a path is ignored or rejected by scan safety rules."""
    try:
        layout = VaultLayout.for_vault(vault_path)
        indexer = VaultIndexer(str(layout.identity.normalized_path), DatabaseManager(":memory:"))
        candidate = path if path.is_absolute() else layout.identity.normalized_path / path
        rel_path = os.path.relpath(candidate, layout.identity.normalized_path).replace(os.sep, "/")
        reason = indexer.exclusion_reason(rel_path) or indexer._path_safety_reason(str(candidate))
        if reason is None and candidate.exists() and candidate.is_file():
            size = candidate.stat().st_size
            if size > indexer.max_file_size:
                reason = f"file_too_large:{size}>{indexer.max_file_size}"
        _emit(
            {
                "path": rel_path,
                "excluded": reason is not None,
                "reason": reason,
            },
            json_output,
        )
    except Exception as exc:
        _fail(exc, json_output)


def _offline_status(layout: VaultLayout, selected_db: str) -> dict[str, object]:
    if not Path(selected_db).exists():
        raise DuckVaultError("NOT_INITIALIZED", "Vault has not been initialized.")
    db = DatabaseManager(selected_db, identity=layout.identity, read_only=True)
    try:
        db.connect(load_vss=False)
        db.verify_vault_identity()
        return {"state": "stopped", **db.status()}
    finally:
        db.close()


@main.command("status")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--db-path", type=click.Path(dir_okay=False), help="Advanced custom DB path.")
@click.option("--json", "json_output", is_flag=True)
def status_command(vault_path: Path, db_path: str | None, json_output: bool) -> None:
    """Show daemon readiness and the latest synchronization result."""
    try:
        layout = VaultLayout.for_vault(vault_path)
        try:
            result = DaemonClient(layout, timeout=1).call("status")
        except DuckVaultError:
            result = _offline_status(layout, _db_path(layout, db_path))
        if json_output:
            _emit(result, True)
        else:
            last = result.get("last_sync") or {}
            click.echo(f"State: {result.get('state')} / index: {result.get('index_state')}")
            if last:
                click.echo(f"Last sync: {_sync_sentence(last)}")
            reindex = result.get("reindex") or {}
            if reindex.get("required"):
                click.echo(f"Rebuild needed. Run: {reindex.get('repair')}")
    except Exception as exc:
        _fail(exc, json_output)


DOCTOR_LABELS = {
    "PYTHON_VERSION": "Python version (3.11 or newer)",
    "VAULT_READABLE": "Vault folder is readable",
    "VAULT_WATCHABLE": "Vault folder is watchable for changes",
    "VSS_OFFLINE": "Vector search extension loads offline",
    "MODEL_OFFLINE": "Embedding model is cached offline",
    "DAEMON": "Background daemon",
    "WATCHER": "File watcher (owned by the daemon)",
    "DATABASE": "Index database",
    "VAULT_IDENTITY": "Database belongs to this vault",
    "REINDEX_READY": "Index does not need rebuilding",
    "VERSION_CONSISTENCY": "Daemon runs the same version as this CLI",
}


def _model_cache_ready() -> bool:
    """Check the snapshot used by the loader without loading model weights."""
    model = EmbeddingModel(allow_download=False)
    try:
        snapshot = Path(
            snapshot_download(
                repo_id=model.repo_id, cache_dir=str(model_cache_path()), local_files_only=True
            )
        )

        def present(name: str) -> bool:
            path = snapshot / name
            return path.is_file() and path.stat().st_size > 0

        weights = {
            "torch": [("model.safetensors",), ("pytorch_model.bin",)],
            "onnx": [("onnx/model.onnx",), ("model.onnx",)],
            "openvino": [("openvino/openvino_model.xml", "openvino/openvino_model.bin")],
        }
        return (
            present("config.json")
            and (present("tokenizer.json") or present("sentencepiece.bpe.model"))
            and any(all(present(name) for name in group) for group in weights[model.backend])
        )
    except (OSError, ValueError):
        return False


def _doctor_checks(layout: VaultLayout, selected_db: str) -> list[dict[str, object]]:
    checks: list[dict[str, object]] = []
    daemon_status_result: dict[str, object] | None = None
    database_status: dict[str, object] | None = None
    daemon_version: str | None = None

    def add(code: str, ok: bool, detail: str, repair: str | None = None) -> None:
        checks.append(
            {
                "code": code,
                "label": DOCTOR_LABELS.get(code, code),
                "ok": ok,
                "detail": detail,
                "repair": repair,
            }
        )

    add("PYTHON_VERSION", sys.version_info >= (3, 11), sys.version.split()[0])
    add(
        "VAULT_READABLE",
        os.access(layout.identity.normalized_path, os.R_OK),
        str(layout.identity.normalized_path),
    )
    add(
        "VAULT_WATCHABLE",
        os.access(layout.identity.normalized_path, os.R_OK | os.X_OK),
        "Vault permissions",
    )
    try:
        conn = duckdb.connect(":memory:")
        conn.execute("LOAD vss")
        conn.close()
        add("VSS_OFFLINE", True, "VSS extension loads without INSTALL")
    except Exception as exc:
        add(
            "VSS_OFFLINE",
            False,
            type(exc).__name__,
            f"duckvault setup {layout.identity.normalized_path}",
        )

    cache = model_cache_path()
    if _model_cache_ready():
        add("MODEL_OFFLINE", True, str(cache))
    else:
        add(
            "MODEL_OFFLINE",
            False,
            "model not in local cache",
            f"duckvault setup {layout.identity.normalized_path}",
        )

    try:
        daemon_client = DaemonClient(layout, timeout=1)
        health = daemon_client.health()
        daemon_version = str(health.get("version")) if health.get("version") else None
        add(
            "DAEMON",
            health.get("state") not in {"failed"},
            str(health.get("state")),
            f"duckvault daemon restart {layout.identity.normalized_path}",
        )
        add("WATCHER", health.get("state") not in {"failed", "starting"}, "owned by daemon")
        if health.get("state") not in {"starting", "preparing", "failed"}:
            daemon_status_result = daemon_client.call("status")
    except DuckVaultError:
        add("DAEMON", True, "stopped", f"duckvault daemon start {layout.identity.normalized_path}")
        add("WATCHER", True, "stopped with daemon")

    if daemon_status_result is not None:
        database_status = daemon_status_result
        actual_db = daemon_status_result.get("db_path")
        database_matches = (
            actual_db is None or Path(str(actual_db)) == Path(selected_db).expanduser().resolve()
        )
        identity_matches = daemon_status_result.get(
            "vault_id"
        ) == layout.identity.vault_id and daemon_status_result.get("vault_path") == str(
            layout.identity.normalized_path
        )
        add(
            "DATABASE",
            database_matches,
            str(actual_db or selected_db),
            f"duckvault daemon restart {layout.identity.normalized_path}",
        )
        add(
            "VAULT_IDENTITY",
            identity_matches,
            str(daemon_status_result.get("vault_id")),
            f"duckvault daemon restart {layout.identity.normalized_path}",
        )
    elif not Path(selected_db).exists():
        add(
            "DATABASE",
            False,
            "not initialized",
            f"duckvault setup {layout.identity.normalized_path}",
        )
        add(
            "VAULT_IDENTITY",
            False,
            "database unavailable",
            f"duckvault setup {layout.identity.normalized_path}",
        )
    else:
        try:
            db = DatabaseManager(selected_db, identity=layout.identity, read_only=True)
            db.connect(load_vss=False)
            db.verify_vault_identity()
            db.conn.execute("SELECT 1").fetchone()
            database_status = db.status(failure_limit=0)
            db.close()
            add("DATABASE", True, selected_db)
            add("VAULT_IDENTITY", True, layout.identity.vault_id)
        except Exception as exc:
            add(
                "DATABASE",
                False,
                type(exc).__name__,
                f"duckvault migrate-legacy {layout.identity.normalized_path}",
            )
            add(
                "VAULT_IDENTITY",
                False,
                type(exc).__name__,
                f"duckvault migrate-legacy {layout.identity.normalized_path}",
            )
    if database_status is not None:
        reindex = database_status.get("reindex") or {}
        required = bool(reindex.get("required"))
        add(
            "REINDEX_READY",
            not required,
            str(database_status.get("index_state", "unknown")),
            str(reindex.get("repair")) if required else None,
        )
    if daemon_version:
        add(
            "VERSION_CONSISTENCY",
            daemon_version == version("mcp-duckvault"),
            f"daemon {daemon_version}, CLI {version('mcp-duckvault')}",
            f"duckvault daemon restart {layout.identity.normalized_path}",
        )
    return checks


def _doctor_fix_plan(
    checks: list[dict[str, object]], layout: VaultLayout
) -> list[dict[str, object]]:
    """Plan safe repairs. Anything destructive stays manual (printed only)."""
    plan: list[dict[str, object]] = []
    vault = str(layout.identity.normalized_path)
    for check in checks:
        if check.get("ok"):
            continue
        code = str(check.get("code"))
        if code in {"MODEL_OFFLINE", "VSS_OFFLINE", "DATABASE"}:
            plan.append(
                {
                    "code": code,
                    "action": "initialize",
                    "command": f"duckvault setup {vault}",
                    "automatic": True,
                }
            )
        elif code == "DAEMON":
            plan.append(
                {
                    "code": code,
                    "action": "restart_daemon",
                    "command": f"duckvault daemon restart {vault}",
                    "automatic": True,
                }
            )
        elif code == "VERSION_CONSISTENCY":
            plan.append(
                {
                    "code": code,
                    "action": "restart_daemon",
                    "command": f"duckvault daemon restart {vault}",
                    "automatic": True,
                }
            )
        elif code == "REINDEX_READY":
            repair = check.get("repair") or f"duckvault reindex {vault}"
            plan.append(
                {
                    "code": code,
                    "action": "manual_reindex",
                    "command": str(repair),
                    "automatic": False,
                }
            )
    return plan


def _apply_doctor_fixes(
    layout: VaultLayout,
    selected_db: str,
    plan: list[dict[str, object]],
    *,
    custom_db_path: str | None = None,
) -> list[dict[str, object]]:
    applied: list[dict[str, object]] = []
    vault = str(layout.identity.normalized_path)
    actions = {str(item.get("action")) for item in plan}
    if "initialize" in actions:
        was_running = _stop_daemon(layout)
        _initialize_vault(vault, custom_db_path=custom_db_path)
        applied.append({"action": "initialize", "detail": "vault initialized"})
        if was_running and "restart_daemon" not in actions:
            ensure_daemon(layout, db_path=custom_db_path).health()
    if "restart_daemon" in actions and Path(selected_db).exists():
        _stop_daemon(layout)
        ensure_daemon(layout, db_path=custom_db_path).health()
        applied.append({"action": "restart_daemon", "detail": "daemon restarted"})
    return applied


@main.command("doctor")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--db-path", type=click.Path(dir_okay=False), help="Advanced custom DB path.")
@click.option("--json", "json_output", is_flag=True)
@click.option("--fix", is_flag=True, help="Apply safe automatic repairs, then re-check.")
@click.option(
    "--fix-dry-run",
    is_flag=True,
    help="Show which repairs --fix would apply, without changing anything.",
)
def doctor_command(
    vault_path: Path, db_path: str | None, json_output: bool, fix: bool, fix_dry_run: bool
) -> None:
    """Diagnose dependencies, identity, permissions, daemon, and offline readiness."""
    try:
        layout = VaultLayout.for_vault(vault_path)
        selected_db = _db_path(layout, db_path)
        checks = _doctor_checks(layout, selected_db)
        extra: dict[str, object] = {}
        if fix_dry_run:
            extra = {
                "fix_mode": "dry-run",
                "fixes_planned": _doctor_fix_plan(checks, layout),
            }
        elif fix:
            applied = _apply_doctor_fixes(
                layout, selected_db, _doctor_fix_plan(checks, layout), custom_db_path=db_path
            )
            checks = _doctor_checks(layout, selected_db)
            extra = {"fix_mode": "applied", "fixes_applied": applied}
        payload: dict[str, object] = {
            "status": "ok" if all(check["ok"] for check in checks) else "failed",
            "checks": checks,
            **extra,
        }
        if json_output:
            click.echo(json.dumps(payload, ensure_ascii=False))
        else:
            for check in checks:
                marker = "OK" if check["ok"] else "FAIL"
                label = check.get("label") or check.get("code")
                click.echo(f"[{marker}] {label} ({check['code']}): {check['detail']}")
                if not check["ok"] and check.get("repair"):
                    click.echo(f"  Fix: {check['repair']}")
            if extra.get("fixes_planned"):
                click.echo("Repairs --fix would apply:")
                for item in extra["fixes_planned"]:  # type: ignore[union-attr]
                    suffix = "" if item.get("automatic") else " (manual)"
                    click.echo(f"  {item.get('command')}{suffix}")
            if extra.get("fixes_applied"):
                click.echo(f"Applied fixes: {extra['fixes_applied']}")
            if payload["status"] != "ok":
                click.echo(f"Tip: duckvault doctor {layout.identity.normalized_path} --fix")
        if payload["status"] == "failed":
            raise click.exceptions.Exit(1)
    except click.exceptions.Exit:
        raise
    except Exception as exc:
        _fail(exc, json_output)


@main.command("migrate-legacy")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--legacy-db",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=lambda: duckvault_home() / "vault.db",
    show_default="~/.duckvault/vault.db",
)
@click.option("--json", "json_output", is_flag=True)
def migrate_legacy_command(vault_path: Path, legacy_db: Path, json_output: bool) -> None:
    """Back up a legacy global DB and rebuild a Vault-specific index."""
    try:
        layout = VaultLayout.for_vault(vault_path, create=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = layout.backups_dir / f"legacy-vault-{stamp}.db"
        DatabaseManager(str(legacy_db)).backup(backup)
        result = _initialize_vault(str(vault_path))
        result["legacy_backup"] = str(backup)
        result["legacy_source_preserved"] = str(legacy_db)
        _emit(result, json_output)
    except Exception as exc:
        _fail(exc, json_output)


def _ensure_daemon_stopped(layout: VaultLayout) -> None:
    try:
        DaemonClient(layout, timeout=0.5).health()
    except DuckVaultError as exc:
        if exc.code in {"DAEMON_NOT_RUNNING", "DAEMON_UNREACHABLE"}:
            return
        raise
    raise DuckVaultError(
        "DAEMON_RUNNING",
        f"Stop the daemon before rebuilding: duckvault daemon stop "
        f"{layout.identity.normalized_path}",
    )


def _reindex_vault(
    vault_path: str,
    *,
    custom_db_path: str | None = None,
    model: EmbeddingModel | None = None,
    load_vss: bool = True,
) -> dict[str, object]:
    """Build a replacement database and atomically install it only on success."""
    layout = VaultLayout.for_vault(vault_path, create=True)
    _ensure_daemon_stopped(layout)
    selected_db = Path(_db_path(layout, custom_db_path)).expanduser().resolve()
    if not selected_db.exists():
        raise DuckVaultError("NOT_INITIALIZED", "Vault has not been initialized.")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = layout.backups_dir / f"reindex-{stamp}.db"
    original = DatabaseManager(str(selected_db), identity=layout.identity)
    original.connect(load_vss=False)
    original.verify_vault_identity()
    original.backup(backup)

    replacement_path = selected_db.with_name(f".{selected_db.name}.reindex-{uuid.uuid4().hex}.tmp")
    replacement: DatabaseManager | None = None
    try:
        os.environ["SENTENCE_TRANSFORMERS_HOME"] = str(model_cache_path())
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        offline_model = model or EmbeddingModel(allow_download=False)
        replacement = DatabaseManager(str(replacement_path), identity=layout.identity)
        replacement.connect(load_vss=load_vss)
        replacement.initialize_schema(
            embedding_dim=offline_model.dimension,
            model_id=offline_model.model_name,
        )
        summary = VaultIndexer(
            str(layout.identity.normalized_path), replacement, model=offline_model
        ).full_sync()
        if summary.status != "complete":
            raise DuckVaultError(
                "REINDEX_PARTIAL",
                f"Replacement index has {summary.failed} failed file(s).",
                retryable=True,
            )
        replacement.set_config("index_state", "ready")
        replacement.set_config("last_reindex_backup", backup)
        replacement.delete_config("last_reindex_error")
        replacement.conn.execute("CHECKPOINT")
        replacement.close()
        replacement = None
        os.replace(replacement_path, selected_db)
        safe_database_permissions(selected_db)
        return {
            "status": "complete",
            "database": str(selected_db),
            "backup": str(backup),
            "sync": summary.as_dict(),
        }
    except Exception as exc:
        if replacement is not None:
            replacement.close()
        recovery = DatabaseManager(str(selected_db), identity=layout.identity)
        try:
            recovery.connect(load_vss=False)
            recovery.set_config("index_state", "reindex_failed")
            recovery.set_config("last_reindex_error", type(exc).__name__)
            recovery.set_config("last_reindex_backup", backup)
        finally:
            recovery.close()
        if isinstance(exc, DuckVaultError):
            raise
        raise DuckVaultError(
            "REINDEX_FAILED",
            f"Reindex failed; the original database is preserved and its backup is {backup}.",
            retryable=True,
        ) from exc
    finally:
        for temporary in (replacement_path, replacement_path.with_suffix(".tmp.wal")):
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


@main.command("reindex")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--db-path", type=click.Path(dir_okay=False), help="Advanced custom DB path.")
@click.option("--json", "json_output", is_flag=True)
def reindex_command(vault_path: Path, db_path: str | None, json_output: bool) -> None:
    """Safely rebuild a Vault index while retaining the previous database."""
    try:
        _emit(
            _reindex_vault(str(vault_path), custom_db_path=db_path),
            json_output,
        )
    except Exception as exc:
        _fail(exc, json_output)


def _stop_daemon(layout: VaultLayout) -> bool:
    """Stop a running daemon; return True if one was running."""
    try:
        DaemonClient(layout, timeout=2).call("shutdown")
    except DuckVaultError as exc:
        if exc.code == "DAEMON_NOT_RUNNING":
            return False
        raise
    deadline = time.monotonic() + 20
    while layout.endpoint_path.exists():
        if time.monotonic() >= deadline:
            raise DuckVaultError(
                "SHUTDOWN_TIMEOUT", "Daemon shutdown did not complete.", retryable=True
            )
        time.sleep(0.05)
    return True


@main.command("visualize")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--db-path", type=click.Path(dir_okay=False), help="Advanced custom DB path.")
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=Path("duckvault-graph.html"),
    show_default=True,
)
@click.option("--json-output", type=click.Path(dir_okay=False, path_type=Path))
@click.option(
    "--keep-stopped",
    is_flag=True,
    help="Do not restart the daemon afterwards.",
)
def visualize_command(
    vault_path: Path,
    db_path: str | None,
    output: Path,
    json_output: Optional[Path],
    keep_stopped: bool,
) -> None:
    """Export an offline graph viewer (daemon is paused and restarted for you)."""
    layout = VaultLayout.for_vault(vault_path)
    was_running = False
    try:
        was_running = _stop_daemon(layout)
        db = DatabaseManager(_db_path(layout, db_path), identity=layout.identity, read_only=True)
        db.connect(load_vss=False)
        db.verify_vault_identity()
        html_path, graph_path = write_graph_visualization(
            GraphRepository(db), str(layout.identity.normalized_path), output, json_output
        )
        db.close()
        _emit({"html": str(html_path), "json": str(graph_path)}, False)
    except Exception as exc:
        _fail(exc)
    finally:
        if was_running and not keep_stopped:
            try:
                ensure_daemon(layout, db_path=db_path)
            except Exception:
                pass


@main.group("daemon")
def daemon_group() -> None:
    """Manage the per-Vault shared daemon."""


@daemon_group.command("start")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
def daemon_start(vault_path: Path) -> None:
    try:
        health = ensure_daemon(VaultLayout.for_vault(vault_path)).health()
        _emit(health, False)
    except Exception as exc:
        _fail(exc)


@daemon_group.command("status")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
def daemon_status(vault_path: Path) -> None:
    try:
        _emit(DaemonClient(VaultLayout.for_vault(vault_path), timeout=1).health(), False)
    except Exception as exc:
        _fail(exc)


@daemon_group.command("stop")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
def daemon_stop(vault_path: Path) -> None:
    try:
        _emit(DaemonClient(VaultLayout.for_vault(vault_path), timeout=2).call("shutdown"), False)
    except Exception as exc:
        _fail(exc)


@daemon_group.command("restart")
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
def daemon_restart(vault_path: Path) -> None:
    layout = VaultLayout.for_vault(vault_path)
    try:
        try:
            DaemonClient(layout, timeout=2).call("shutdown")
            deadline = datetime.now().timestamp() + 10
            while layout.endpoint_path.exists() and datetime.now().timestamp() < deadline:
                import time

                time.sleep(0.05)
        except DuckVaultError:
            pass
        _emit(ensure_daemon(layout).health(), False)
    except Exception as exc:
        _fail(exc)


@main.command("_daemon-run", hidden=True)
@click.argument("vault_path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--db-path", type=click.Path(dir_okay=False))
def daemon_run(vault_path: Path, db_path: str | None) -> None:
    """Internal detached daemon entrypoint."""
    layout = VaultLayout.for_vault(vault_path, create=True)
    DuckVaultDaemon(layout, db_path=db_path).run()


if __name__ == "__main__":
    main()
