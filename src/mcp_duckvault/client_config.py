"""MCP client configuration adapters: discovery, snippets, safe merge.

This module is the single source of truth for where each MCP client keeps
its server configuration and what shape an entry takes. ``duckvault setup``
writes through these adapters; the documentation snippets are generated
from the same table so docs cannot drift from code.

Safety rules (v1.0 UX):
- Never overwrite a client's whole file: merge only our entry, preserve others.
- Always back up an existing file before writing (timestamped ``.bak``).
- Invalid JSON is reported, never clobbered.
- Entries always use an absolute executable path (GUI clients often lack
  the user's shell PATH, so a bare ``duckvault`` would not be found).
- TOML-based clients (Codex) are snippet-only in v1.0: setup prints the
  block instead of rewriting hand-edited TOML.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .errors import DuckVaultError


@dataclass(frozen=True)
class ClientAdapter:
    client_id: str
    label: str
    format: str  # "mcpServers" | "servers" (VS Code) | "toml" (snippet-only)
    writable: bool
    restart_hint: str = ""


CLIENTS: dict[str, ClientAdapter] = {
    "claude-desktop": ClientAdapter(
        "claude-desktop",
        "Claude Desktop",
        "mcpServers",
        writable=True,
        restart_hint="Restart Claude Desktop to pick up the new server.",
    ),
    "claude-code": ClientAdapter(
        "claude-code",
        "Claude Code",
        "mcpServers",
        writable=True,
        restart_hint="Start a new Claude Code session (or run /mcp to reload).",
    ),
    "cursor": ClientAdapter(
        "cursor",
        "Cursor",
        "mcpServers",
        writable=True,
        restart_hint="Reload the Cursor window to pick up the new server.",
    ),
    "vscode": ClientAdapter(
        "vscode",
        "VS Code",
        "servers",
        writable=True,
        restart_hint="Run 'MCP: List Servers' in VS Code to start DuckVault.",
    ),
    "windsurf": ClientAdapter(
        "windsurf",
        "Windsurf",
        "mcpServers",
        writable=True,
        restart_hint="Refresh MCP servers in Windsurf settings.",
    ),
    "gemini": ClientAdapter(
        "gemini",
        "Gemini CLI",
        "mcpServers",
        writable=True,
        restart_hint="Start a new Gemini CLI session.",
    ),
    "codex": ClientAdapter(
        "codex",
        "Codex CLI",
        "toml",
        writable=False,
        restart_hint="Add the printed block to ~/.codex/config.toml, then restart Codex.",
    ),
}


def _home() -> Path:
    return Path.home()


def candidate_config_paths(client_id: str) -> list[Path]:
    """Known config locations for a client, most specific first."""
    home = _home()
    appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    if client_id == "claude-desktop":
        if sys.platform == "darwin":
            return [home / "Library/Application Support/Claude/claude_desktop_config.json"]
        if sys.platform.startswith("win"):
            return [appdata / "Claude/claude_desktop_config.json"]
        return [home / ".config/Claude/claude_desktop_config.json"]
    if client_id == "claude-code":
        return [home / ".claude.json"]
    if client_id == "cursor":
        return [home / ".cursor/mcp.json"]
    if client_id == "vscode":
        if sys.platform == "darwin":
            return [home / "Library/Application Support/Code/User/mcp.json"]
        if sys.platform.startswith("win"):
            return [appdata / "Code/User/mcp.json"]
        return [home / ".config/Code/User/mcp.json"]
    if client_id == "windsurf":
        return [home / ".codeium/windsurf/mcp_config.json"]
    if client_id == "gemini":
        return [home / ".gemini/settings.json"]
    if client_id == "codex":
        return [home / ".codex/config.toml"]
    return []


def discover_client_configs(client_ids: list[str] | None = None) -> list[dict[str, object]]:
    """Return existing config files for the requested (or all writable) clients."""
    ids = client_ids or [cid for cid, a in CLIENTS.items() if a.writable]
    found: list[dict[str, object]] = []
    for cid in ids:
        for path in candidate_config_paths(cid):
            try:
                is_file = path.exists() and path.is_file()
            except OSError:
                continue
            if is_file:
                found.append({"client": cid, "label": CLIENTS[cid].label, "path": str(path)})
                break
    return found


def resolve_duckvault_command() -> tuple[str, list[str]]:
    """Return (command, prefix_args) that launches the proxy anywhere.

    GUI MCP clients frequently do not inherit the user's shell PATH, so a
    bare ``duckvault`` is unreliable. Prefer the resolved executable; fall
    back to ``python -m mcp_duckvault.cli``.
    """
    sibling = Path(sys.executable).with_name("duckvault.exe" if os.name == "nt" else "duckvault")
    if sibling.is_file():
        return str(sibling.absolute()), []
    return sys.executable, ["-m", "mcp_duckvault.cli"]


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
    return slug[:40] or "vault"


def server_name_for_vault(vault_path: str | Path) -> str:
    name = Path(vault_path).name
    return f"duckvault-{slugify(name)}" if name else "duckvault"


def server_entry(
    client_id: str,
    vault_path: str | Path,
    *,
    command: str | None = None,
    prefix_args: list[str] | None = None,
    db_path: str | None = None,
) -> dict[str, object]:
    if command is None or prefix_args is None:
        resolved_command, resolved_prefix = resolve_duckvault_command()
    else:
        resolved_command, resolved_prefix = command, prefix_args
    args = [*resolved_prefix, "serve", str(Path(vault_path).expanduser().resolve())]
    if db_path:
        args.extend(["--db-path", str(Path(db_path).expanduser().resolve())])
    entry: dict[str, object] = {"command": resolved_command, "args": args}
    env = {}
    if home := os.environ.get("DUCKVAULT_HOME"):
        env["DUCKVAULT_HOME"] = str(Path(home).expanduser().resolve())
    if backend := os.environ.get("DUCKVAULT_EMBEDDING_BACKEND"):
        env["DUCKVAULT_EMBEDDING_BACKEND"] = backend
    if env:
        entry["env"] = env
    if client_id == "vscode":
        entry = {"type": "stdio", **entry}
    return entry


def snippet_for_client(
    client_id: str,
    vault_path: str | Path,
    *,
    server_name: str | None = None,
    command: str | None = None,
    prefix_args: list[str] | None = None,
    db_path: str | None = None,
) -> dict[str, object]:
    """Whole-file snippet for printing/docs (not a merge destination)."""
    adapter = CLIENTS[client_id]
    name = server_name or server_name_for_vault(vault_path)
    entry = server_entry(
        client_id, vault_path, command=command, prefix_args=prefix_args, db_path=db_path
    )
    if adapter.format == "toml":
        cmd = str(entry["command"])
        args = [str(arg) for arg in entry["args"]]  # type: ignore[union-attr]
        rendered_args = ", ".join(json.dumps(arg, ensure_ascii=False) for arg in args)
        env = entry.get("env")
        rendered_env = ""
        if isinstance(env, dict):
            pairs = ", ".join(
                f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in env.items()
            )
            rendered_env = f"env = {{ {pairs} }}\n"
        return {
            "client": client_id,
            "server_name": name,
            "toml": (
                f"[mcp_servers.{name}]\n"
                f"command = {json.dumps(cmd, ensure_ascii=False)}\n"
                f"args = [{rendered_args}]\n"
                f"{rendered_env}"
            ),
        }
    return {adapter.format: {name: entry}}


def _load_json_object(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DuckVaultError(
            "INVALID_CLIENT_CONFIG",
            f"Cannot parse MCP client config {path} ({type(exc).__name__}).",
            hint="Fix or move that file aside, then re-run 'duckvault setup'. "
            "DuckVault never overwrites an unparseable config.",
        ) from exc
    if not isinstance(data, dict):
        raise DuckVaultError(
            "INVALID_CLIENT_CONFIG",
            f"MCP client config {path} is not a JSON object.",
            hint="DuckVault never overwrites an unparseable config.",
        )
    return data


def _backup(path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = path.with_name(f"{path.name}.bak.duckvault-{stamp}")
    with (
        path.open("rb") as source,
        open(backup, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as target,
    ):
        shutil.copyfileobj(source, target)
    return backup


def _atomic_write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        tmp.chmod(mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def is_vault_server(entry: object, vault_path: str | Path) -> bool:
    """Match the executable and argument forms generated by DuckVault."""
    if not isinstance(entry, dict):
        return False
    command, args = entry.get("command"), entry.get("args")
    if not isinstance(command, str) or not isinstance(args, list):
        return False
    executable = Path(command).name.casefold()
    if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?", executable):
        if args[:2] != ["-m", "mcp_duckvault.cli"]:
            return False
        args = args[2:]
    elif executable not in {"duckvault", "duckvault.exe"}:
        return False
    if len(args) == 4 and args[2] == "--db-path" and isinstance(args[3], str):
        args = args[:2]
    return (
        len(args) == 2
        and args[0] == "serve"
        and isinstance(args[1], str)
        and os.path.normcase(args[1])
        == os.path.normcase(str(Path(vault_path).expanduser().resolve()))
    )


def merge_server_entry(
    client_id: str,
    config_path: Path,
    server_name: str,
    vault_path: str | Path,
    *,
    command: str | None = None,
    prefix_args: list[str] | None = None,
    db_path: str | None = None,
) -> dict[str, object]:
    """Idempotently merge one server entry, preserving all others."""
    adapter = CLIENTS[client_id]
    if not adapter.writable:
        raise DuckVaultError(
            "CLIENT_SNIPPET_ONLY",
            f"{adapter.label} configuration is snippet-only in this release.",
            hint=adapter.restart_hint or None,
        )
    entry = server_entry(
        client_id, vault_path, command=command, prefix_args=prefix_args, db_path=db_path
    )
    existed = config_path.exists()
    data: dict[str, object] = _load_json_object(config_path) if existed else {}
    section = data.get(adapter.format)
    if section is None:
        section = {}
        data[adapter.format] = section
    if not isinstance(section, dict):
        raise DuckVaultError(
            "INVALID_CLIENT_CONFIG",
            f"'{adapter.format}' in {config_path} is not an object.",
            hint="DuckVault never overwrites an unparseable config.",
        )
    previous = section.get(server_name)
    if server_name in section and not is_vault_server(previous, vault_path) and previous != entry:
        raise DuckVaultError("CLIENT_NAME_CONFLICT", f"Server name already in use: {server_name}")
    status = "unchanged" if previous == entry else ("updated" if previous else "created")
    backup: Path | None = None
    if status != "unchanged":
        if existed:
            backup = _backup(config_path)
        section[server_name] = entry
        _atomic_write_json(config_path, data)
    return {
        "client": client_id,
        "path": str(config_path),
        "server_name": server_name,
        "status": status,
        "backup": str(backup) if backup else None,
        "restart_hint": adapter.restart_hint,
    }


def remove_server_entries(
    client_id: str, config_path: Path, vault_path: str | Path
) -> dict[str, object]:
    """Remove entries pointing at ``vault_path`` (used by ``duckvault remove``)."""
    adapter = CLIENTS[client_id]
    if not adapter.writable or not config_path.exists():
        return {"client": client_id, "path": str(config_path), "removed": []}
    data = _load_json_object(config_path)
    section = data.get(adapter.format)
    removed: list[str] = []
    if isinstance(section, dict):
        for name, entry in list(section.items()):
            if is_vault_server(entry, vault_path):
                del section[name]
                removed.append(str(name))
    backup: Path | None = None
    if removed:
        backup = _backup(config_path)
        _atomic_write_json(config_path, data)
    return {
        "client": client_id,
        "path": str(config_path),
        "removed": removed,
        "backup": str(backup) if backup else None,
    }


def _obsidian_vault_paths() -> list[Path]:
    home = _home()
    appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    candidates = [
        home / "Library/Application Support/obsidian/obsidian.json",
        home / ".config/obsidian/obsidian.json",
        appdata / "obsidian/obsidian.json",
    ]
    found: list[Path] = []
    for config in candidates:
        try:
            data = json.loads(config.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        vaults = data.get("vaults") if isinstance(data, dict) else None
        if isinstance(vaults, dict):
            for entry in vaults.values():
                if isinstance(entry, dict) and entry.get("path"):
                    found.append(Path(str(entry["path"])).expanduser())
    return found


def find_vault_candidates(limit: int = 10) -> list[dict[str, object]]:
    """Discover likely Obsidian vaults without asking the user to type paths."""
    seen: dict[str, dict[str, object]] = {}

    def add(path: Path, source: str) -> None:
        try:
            resolved = path.expanduser().resolve()
        except (OSError, RuntimeError):
            return
        if not resolved.is_dir():
            return
        key = str(resolved)
        if key not in seen:
            seen[key] = {"path": key, "name": resolved.name, "source": source}

    for path in _obsidian_vault_paths():
        add(path, "Obsidian")
    home = _home()
    for base in (home / "Documents", home / "Obsidian", home):
        if not base.is_dir():
            continue
        try:
            children = sorted(base.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir() and (child / ".obsidian").is_dir():
                add(child, "found .obsidian folder")
    cwd = Path.cwd()
    if (cwd / ".obsidian").is_dir():
        add(cwd, "current directory")
    return list(seen.values())[:limit]
