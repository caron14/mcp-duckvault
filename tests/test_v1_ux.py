"""v1.0 UX: client-config adapters, setup wizard, agent guidance, hints."""

import asyncio
import json
import os
import stat
import sys
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner
from filelock import FileLock
from mcp.server.fastmcp.exceptions import ToolError

from mcp_duckvault import cli
from mcp_duckvault.client_config import (
    discover_client_configs,
    merge_server_entry,
    remove_server_entries,
    server_entry,
    snippet_for_client,
)
from mcp_duckvault.errors import DuckVaultError
from mcp_duckvault.mcp_proxy import create_proxy_server
from mcp_duckvault.mcp_server import create_mcp_server
from mcp_duckvault.vault_identity import VaultLayout


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("DUCKVAULT_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("DUCKVAULT_EMBEDDING_BACKEND", raising=False)


class TrackingModel:
    def encode(self, texts, is_query=False):
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


def call(server, name, arguments):
    async def invoke():
        _, structured = await server.call_tool(name, arguments)
        return structured

    return asyncio.run(invoke())


def test_error_hints_are_additive():
    payload = DuckVaultError("NOT_INITIALIZED", "nope").as_dict()
    assert payload["code"] == "NOT_INITIALIZED"
    assert "hint" not in payload  # filling happens at raise/transport sites
    from mcp_duckvault.errors import with_hint

    filled = with_hint(DuckVaultError("NOT_INITIALIZED", "nope")).as_dict()
    assert "duckvault setup" in filled["hint"]


def test_client_merge_preserves_others_and_is_idempotent(tmp_path):
    config = tmp_path / "claude_desktop_config.json"
    config.write_text(
        json.dumps({"mcpServers": {"other": {"command": "x", "args": []}}}),
        encoding="utf-8",
    )
    vault = tmp_path / "vault"
    vault.mkdir()
    first = merge_server_entry(
        "claude-desktop",
        config,
        "duckvault-vault",
        str(vault),
        command="/bin/duckvault",
        prefix_args=[],
    )
    assert first["status"] == "created"
    assert first["backup"] and "other" in json.loads(config.read_text())["mcpServers"]
    second = merge_server_entry(
        "claude-desktop",
        config,
        "duckvault-vault",
        str(vault),
        command="/bin/duckvault",
        prefix_args=[],
    )
    assert second["status"] == "unchanged"
    removed = remove_server_entries("claude-desktop", config, str(vault))
    assert removed["removed"] == ["duckvault-vault"]
    assert "other" in json.loads(config.read_text())["mcpServers"]


def test_vscode_snippet_shape_and_absolute_command(tmp_path):
    entry = server_entry("vscode", str(tmp_path), command="/opt/duckvault", prefix_args=[])
    assert entry["type"] == "stdio"
    assert entry["command"] == "/opt/duckvault"
    assert snippet_for_client("vscode", str(tmp_path))["servers"]
    toml = snippet_for_client("codex", str(tmp_path), command="/opt/duckvault")
    assert "[mcp_servers." in toml["toml"]


def test_setup_print_only_json(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Hi\ncontent\n", encoding="utf-8")
    result = CliRunner().invoke(
        cli.main,
        ["setup", str(vault), "--print-only", "--json", "--client", "claude-desktop"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "planned"
    assert payload["preflight"]["scanned"] == 1
    assert "claude-desktop" in payload["snippets"]


def test_setup_registers_client_without_clobbering(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    config = tmp_path / "claude.json"
    config.write_text(
        json.dumps({"mcpServers": {"other": {"command": "x", "args": []}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "candidate_config_paths", lambda cid: [config])
    monkeypatch.setattr(
        cli,
        "_initialize_vault",
        lambda path, **kw: {
            "status": "complete",
            "vault_path": path,
            "mcp_config": str(tmp_path / "generated.json"),
            "sync": {
                "status": "complete",
                "scanned": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": 0,
                "failed": 0,
                "excluded": 0,
                "failures": [],
            },
        },
    )
    result = CliRunner().invoke(
        cli.main,
        ["setup", str(vault), "--client", "claude-desktop", "--json"],
    )
    assert result.exit_code == 0, result.output
    saved = json.loads(config.read_text())
    assert "other" in saved["mcpServers"]
    assert any(
        str(vault.resolve()) in entry.get("args", [])
        for entry in saved["mcpServers"].values()
        if isinstance(entry, dict)
    )


def test_list_empty_and_doctor_fix_dry_run(tmp_path, monkeypatch):
    monkeypatch.setenv("DUCKVAULT_HOME", str(tmp_path / "home"))
    vault = tmp_path / "vault"
    vault.mkdir()
    listed = CliRunner().invoke(cli.main, ["list", "--json"])
    assert listed.exit_code == 0, listed.output
    assert json.loads(listed.output)["count"] == 0

    doctor = CliRunner().invoke(cli.main, ["doctor", str(vault), "--fix-dry-run", "--json"])
    assert doctor.exit_code == 1, doctor.output
    payload = json.loads(doctor.output)
    assert payload["fix_mode"] == "dry-run"
    assert any(item["action"] == "initialize" for item in payload["fixes_planned"])
    layout = VaultLayout.for_vault(vault)
    assert not layout.db_path.exists()


def test_instructions_and_prompts_parity(tmp_path, database_factory):
    vault = tmp_path / "vault"
    vault.mkdir()
    server = create_mcp_server(str(vault), database_factory(), TrackingModel())
    layout = VaultLayout.for_vault(vault)
    from mcp_duckvault.daemon import DaemonClient

    proxy = create_proxy_server(DaemonClient(layout))
    assert server.instructions == proxy.instructions
    assert "search_notes" in server.instructions

    async def prompt_names(mcp):
        return {prompt.name for prompt in await mcp.list_prompts()}

    expected = {"find_in_my_notes", "explore_related_notes", "daily_review"}
    assert asyncio.run(prompt_names(server)) == expected
    assert asyncio.run(prompt_names(proxy)) == expected


def test_graph_path_tolerance_and_ambiguity(tmp_path, database_factory):
    vault = tmp_path / "vault"
    vault.mkdir()
    db = database_factory()
    for path in ("a/note.md", "b/note.md", "a/lonely.md", "vault/exact.md", "exact.md"):
        db.conn.execute("INSERT INTO documents (path, md5, metadata) VALUES (?, 'h', '{}')", [path])
    server = create_mcp_server(str(vault), db, TrackingModel())

    absolute = call(server, "find_related_notes", {"path": str(vault / "a" / "lonely.md")})
    assert absolute["path"] == "a/lonely.md"
    for path in ("vault/exact.md", "vault/exact", str(vault / "vault" / "exact.md")):
        assert call(server, "find_related_notes", {"path": path})["path"] == "vault/exact.md"
    assert call(server, "list_graph_neighbors", {"path": "vault/a/note.md"})["path"] == "a/note.md"

    by_basename = call(server, "find_related_notes", {"path": "lonely.md"})
    assert by_basename["path"] == "a/lonely.md"

    with pytest.raises(ToolError, match="Ambiguous"):
        call(server, "find_related_notes", {"path": "note.md"})

    with pytest.raises(ToolError, match="outside the vault"):
        call(server, "find_related_notes", {"path": "/etc/passwd.md"})

    # doc: prefix with absolute in-vault path is normalized instead of leaking raw path.
    doc_abs = call(server, "find_related_notes", {"path": f"doc:{vault / 'a' / 'lonely.md'}"})
    assert doc_abs["path"] == "a/lonely.md"

    # Bare stem without .md matches a unique note; explicit wrong folder does not.
    bare_stem = call(server, "find_related_notes", {"path": "lonely"})
    assert bare_stem["path"] == "a/lonely.md"
    wrong_dir = call(server, "find_related_notes", {"path": "wrong/lonely.md"})
    assert wrong_dir["path"] == "wrong/lonely.md"

    # Symlinked vault root resolves cleanly against realpath.
    vault_link = tmp_path / "vault-link"
    vault_link.symlink_to(vault)
    via_symlink = call(server, "find_related_notes", {"path": str(vault_link / "a" / "lonely.md")})
    assert via_symlink["path"] == "a/lonely.md"


def test_discover_client_configs_skips_unreadable_paths(monkeypatch):
    class UnreadablePath:
        def exists(self):
            raise PermissionError("blocked")

        def is_file(self):
            return False

    monkeypatch.setattr(
        "mcp_duckvault.client_config.candidate_config_paths",
        lambda cid: [UnreadablePath()],
    )
    assert discover_client_configs(["claude-desktop"]) == []


def test_codex_toml_preserves_prefix_args_and_escapes_backslashes(tmp_path):
    snippet = snippet_for_client(
        "codex",
        str(tmp_path),
        command=r"C:\Python311\python.exe",
        prefix_args=["-m", "mcp_duckvault.cli"],
    )
    parsed = tomllib.loads(str(snippet["toml"]))
    server = next(iter(parsed["mcp_servers"].values()))
    assert server["command"] == r"C:\Python311\python.exe"
    assert server["args"][:3] == ["-m", "mcp_duckvault.cli", "serve"]
    assert server["args"][3] == str(tmp_path.resolve())


def test_null_args_in_other_server_entries_do_not_crash(tmp_path):
    config = tmp_path / "claude_desktop_config.json"
    vault = tmp_path / "vault"
    vault.mkdir()
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "duckvault-vault": {"command": "other", "args": None},
                    "null-args": {"command": "x", "args": None},
                }
            }
        ),
        encoding="utf-8",
    )
    name = cli._unique_server_name(
        config, "claude-desktop", str(vault.resolve()), "duckvault-vault"
    )
    assert name.startswith("duckvault-vault-")
    removed = remove_server_entries("claude-desktop", config, str(vault))
    assert removed["removed"] == []


def test_list_command_prefers_running_daemon_status(tmp_path, monkeypatch):
    monkeypatch.setenv("DUCKVAULT_HOME", str(tmp_path / "home"))
    vault = tmp_path / "vault"
    vault.mkdir()
    layout = VaultLayout.for_vault(vault, create=True)
    layout.db_path.write_bytes(b"locked-by-daemon")
    layout.endpoint_path.write_text("{}", encoding="utf-8")

    class FakeDaemonClient:
        def __init__(self, target_layout, *, timeout=10.0):
            assert Path(target_layout.endpoint_path) == layout.endpoint_path

        def call(self, method, params=None):
            assert method == "status"
            return {
                "vault_path": str(vault.resolve()),
                "index_state": "ready",
                "last_sync": {"status": "complete"},
            }

    monkeypatch.setattr(cli, "DaemonClient", FakeDaemonClient)
    result = CliRunner().invoke(cli.main, ["list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["count"] == 1
    assert payload["vaults"][0]["index_state"] == "ready"
    assert "error" not in payload["vaults"][0]


def test_initialize_vault_passes_repo_id_and_backend_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("DUCKVAULT_HOME", str(tmp_path / "home"))
    vault = tmp_path / "vault"
    vault.mkdir()
    created_models: list[tuple[str, bool, str | None]] = []

    class FakeEmbeddingModel:
        def __init__(
            self,
            model_name="intfloat/multilingual-e5-small",
            *,
            allow_download=True,
            backend=None,
        ):
            chosen = backend or "onnx"
            self.repo_id = model_name
            self.backend = chosen
            self.model_name = model_name if chosen == "torch" else f"{model_name}#{chosen}"
            self.dimension = 4
            created_models.append((model_name, allow_download, backend))

        @property
        def model(self):
            return object()

        def encode(self, texts, is_query=False):
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr(cli, "EmbeddingModel", FakeEmbeddingModel)
    monkeypatch.setattr(cli.DatabaseManager, "prepare_vss", staticmethod(lambda _db: None))

    orig_connect = cli.DatabaseManager.connect

    def connect_no_vss(self, *, load_vss=True):
        return orig_connect(self, load_vss=False)

    monkeypatch.setattr(cli.DatabaseManager, "connect", connect_no_vss)

    result = cli._initialize_vault(str(vault))
    assert result["status"] == "complete"
    assert created_models == [
        ("intfloat/multilingual-e5-small", True, None),
        ("intfloat/multilingual-e5-small", False, "onnx"),
    ]


def test_apply_doctor_fixes_reinitializes_existing_db_and_passes_db_path(tmp_path, monkeypatch):
    monkeypatch.setenv("DUCKVAULT_HOME", str(tmp_path / "home"))
    vault = tmp_path / "vault"
    vault.mkdir()
    layout = VaultLayout.for_vault(vault, create=True)
    custom_db = tmp_path / "custom.db"
    custom_db.write_bytes(b"existing")

    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(cli, "_stop_daemon", lambda _layout: calls.append(("stop", True)) or True)
    monkeypatch.setattr(
        cli,
        "_initialize_vault",
        lambda path, custom_db_path=None: calls.append(("init", custom_db_path)) or {},
    )

    class FakeClient:
        def health(self):
            calls.append(("health", True))
            return {"state": "ready"}

    monkeypatch.setattr(
        cli,
        "ensure_daemon",
        lambda _layout, db_path=None: calls.append(("ensure", db_path)) or FakeClient(),
    )

    applied = cli._apply_doctor_fixes(
        layout,
        str(custom_db),
        [{"action": "initialize"}, {"action": "restart_daemon"}],
        custom_db_path=str(custom_db),
    )
    assert [item["action"] for item in applied] == ["initialize", "restart_daemon"]
    assert ("init", str(custom_db)) in calls
    assert ("ensure", str(custom_db)) in calls
    assert calls.count(("stop", True)) == 2


@pytest.fixture
def indexed_layout(tmp_path, database_factory):
    vault = tmp_path / "vault"
    vault.mkdir()
    layout = VaultLayout.for_vault(vault, create=True)
    database_factory(str(layout.db_path), identity=layout.identity).close()
    return layout


def test_remove_does_nothing_before_validation_or_confirmation(indexed_layout, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("remove performed an action before confirmation")

    monkeypatch.setattr(cli, "_stop_daemon", unexpected)
    monkeypatch.setattr(cli, "discover_client_configs", unexpected)
    args = ["remove", str(indexed_layout.identity.normalized_path), "--delete-db"]
    invalid = CliRunner().invoke(cli.main, [*args, "--json"])
    assert invalid.exit_code == 1
    assert json.loads(invalid.stdout)["error"]["code"] == "INVALID_ARGUMENT"
    cancelled = CliRunner().invoke(cli.main, args, input="n\n")
    assert cancelled.exit_code == 0
    assert indexed_layout.db_path.exists()


def remove_db(layout):
    return CliRunner().invoke(
        cli.main,
        ["remove", str(layout.identity.normalized_path), "--delete-db", "--yes", "--json"],
    )


def test_remove_requires_owner_lock_and_keeps_backups(indexed_layout):
    layout = indexed_layout
    backup = layout.backups_dir / "legacy.db"
    backup.write_bytes(b"backup")
    with FileLock(str(layout.owner_lock_path)):
        refused = remove_db(layout)
    assert refused.exit_code == 1
    assert json.loads(refused.stdout)["error"]["code"] == "DAEMON_RUNNING"
    assert layout.db_path.exists()
    removed = remove_db(layout)
    assert removed.exit_code == 0, removed.output
    assert json.loads(removed.stdout)["deleted_db"]
    assert not layout.db_path.exists()
    assert backup.read_bytes() == b"backup"
    assert json.loads(CliRunner().invoke(cli.main, ["list", "--json"]).stdout)["count"] == 0


def test_remove_refuses_wrong_identity(tmp_path, indexed_layout, database_factory):
    other = tmp_path / "other"
    other.mkdir()
    layout = VaultLayout.for_vault(other, create=True)
    indexed_layout.db_path.rename(layout.db_path)
    result = remove_db(layout)
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "VAULT_IDENTITY_MISMATCH"
    assert layout.db_path.exists()


def test_remove_aborts_on_shutdown_error_or_timeout(indexed_layout, monkeypatch):
    def unreachable(*args):
        raise DuckVaultError("DAEMON_UNREACHABLE", "timeout")

    monkeypatch.setattr(cli.DaemonClient, "call", unreachable)
    assert json.loads(remove_db(indexed_layout).stdout)["error"]["code"] == "DAEMON_UNREACHABLE"
    indexed_layout.endpoint_path.write_text("{}")
    monkeypatch.setattr(cli.DaemonClient, "call", lambda *args: {})
    times = iter([0, 21])
    monkeypatch.setattr(cli, "time", type("Clock", (), {"monotonic": lambda: next(times)}))
    assert json.loads(remove_db(indexed_layout).stdout)["error"]["code"] == "SHUTDOWN_TIMEOUT"
    assert indexed_layout.db_path.exists()


def test_merge_and_remove_match_only_duckvault(tmp_path):
    config = tmp_path / "client.json"
    vault = str(tmp_path.resolve())
    other = {"command": "other", "args": ["serve", vault]}
    section = {"duckvault-vault": other, "other": other}
    config.write_text(json.dumps({"mcpServers": section}))
    config.chmod(0o600)
    name = cli._unique_server_name(config, "cursor", vault, "duckvault-vault")
    assert name != "duckvault-vault"
    result = merge_server_entry(
        "cursor",
        config,
        name,
        vault,
        command=sys.executable,
        prefix_args=["-m", "mcp_duckvault.cli"],
        db_path=str(tmp_path / "custom.db"),
    )
    if os.name == "posix":
        assert stat.S_IMODE(config.stat().st_mode) == 0o600
        assert stat.S_IMODE(Path(result["backup"]).stat().st_mode) == 0o600
    assert remove_server_entries("cursor", config, vault)["removed"] == [name]
    assert json.loads(config.read_text())["mcpServers"] == section


def test_setup_reuses_daemon_and_registers_custom_db(tmp_path, monkeypatch, indexed_layout):
    layout = indexed_layout
    layout.endpoint_path.write_text("{}")
    vault = str(layout.identity.normalized_path)
    custom_db = str(tmp_path / "custom.db")
    monkeypatch.setattr(cli.DaemonClient, "health", lambda self: {"state": "ready"})

    class Client:
        def call(self, method, params, request_timeout):
            assert method == "sync"
            assert params == {"max_file_size": 20}
            return {"status": "complete"}

    def ensure(layout, db_path):
        assert db_path == custom_db
        return Client()

    monkeypatch.setattr(cli, "ensure_daemon", ensure)
    monkeypatch.setenv("DUCKVAULT_EMBEDDING_BACKEND", "onnx")
    args = ["setup", vault, "--db-path", custom_db, "--max-file-size", "20"]
    result = CliRunner().invoke(cli.main, [*args, "--client", "cursor", "--json"])
    assert result.exit_code == 0, result.output
    saved = json.loads(result.stdout)
    for path in (saved["clients"][0]["path"], saved["mcp_config"]):
        entry = next(iter(json.loads(Path(path).read_text())["mcpServers"].values()))
        assert entry["args"][-2:] == ["--db-path", str(Path(custom_db).resolve())]
        assert entry["env"]["DUCKVAULT_EMBEDDING_BACKEND"] == "onnx"
    codex = CliRunner().invoke(cli.main, [*args, "--client", "codex"])
    assert codex.exit_code == 0, codex.output
    assert "[mcp_servers.duckvault-vault]" in codex.stdout
    assert "--db-path" in codex.stdout


def test_model_cache_requires_weights_and_tokenizer(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "snapshot_download", lambda **kwargs: str(tmp_path))
    (tmp_path / "config.json").write_text("{}")
    assert not cli._model_cache_ready()
    (tmp_path / "tokenizer.json").write_text("{}")
    assert not cli._model_cache_ready()
    (tmp_path / "model.safetensors").write_bytes(b"weights")
    assert cli._model_cache_ready()
    monkeypatch.setenv("DUCKVAULT_EMBEDDING_BACKEND", "onnx")
    assert not cli._model_cache_ready()
    (tmp_path / "onnx").mkdir()
    (tmp_path / "onnx/model.onnx").write_bytes(b"weights")
    assert cli._model_cache_ready()


@pytest.mark.parametrize(
    "marker, method",
    [("uv-receipt.toml", "uv tool"), ("pipx_metadata.json", "pipx"), (None, "pip")],
)
def test_update_uses_environment_and_keeps_stdout_clean(tmp_path, monkeypatch, marker, method):
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    if marker:
        (tmp_path / marker).touch()

    def fake_run(command, *, check, stdout):
        assert stdout is sys.stderr
        assert command[0] == {"uv tool": "uv", "pipx": "pipx", "pip": sys.executable}[method]
        stdout.write("installer progress\n")
        return cli.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    result = CliRunner().invoke(cli.main, ["update", "--execute", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["method"] == method


def test_setup_and_init_fail_with_reindex_required_after_backend_change(
    monkeypatch, indexed_layout
):
    vault = str(indexed_layout.identity.normalized_path)
    monkeypatch.setenv("DUCKVAULT_EMBEDDING_BACKEND", "onnx")
    monkeypatch.setattr(cli.DatabaseManager, "prepare_vss", classmethod(lambda cls, _db: None))
    orig_connect = cli.DatabaseManager.connect
    monkeypatch.setattr(
        cli.DatabaseManager,
        "connect",
        lambda self, *, load_vss=True: orig_connect(self, load_vss=False),
    )

    class FakeOnnxModel:
        def __init__(
            self, repo_id="intfloat/multilingual-e5-small", *, allow_download=True, backend=None
        ):
            del allow_download
            self.repo_id = repo_id
            self.backend = backend or "onnx"
            self.model_name = f"{repo_id}#{self.backend}"
            self.dimension = 4

        @property
        def model(self):
            return self

        def encode(self, texts, is_query=False):
            del is_query
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr(cli, "EmbeddingModel", FakeOnnxModel)

    for subcommand in (["setup", vault, "--non-interactive", "--json"], ["init", vault, "--json"]):
        result = CliRunner().invoke(cli.main, subcommand)
        assert result.exit_code == 1, result.output
        payload = json.loads(result.stdout)
        assert payload["error"]["code"] == "REINDEX_REQUIRED"
        assert "duckvault reindex" in payload["error"]["hint"]

    doctor = CliRunner().invoke(cli.main, ["doctor", vault, "--json"])
    assert doctor.exit_code == 1
    checks = {c["code"]: c for c in json.loads(doctor.stdout)["checks"]}
    assert checks["REINDEX_READY"]["ok"] is False
    assert checks["REINDEX_READY"]["detail"] == "reindex_required"


def test_v04_mcp_config_migrates_in_place_without_duplicate_entry(tmp_path):
    config = tmp_path / "claude_desktop_config.json"
    vault = str((tmp_path / "my-vault").resolve())
    Path(vault).mkdir()
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "duckvault": {
                        "command": "duckvault",
                        "args": ["serve", vault],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    name = cli._unique_server_name(config, "claude-desktop", vault, "duckvault-my-vault")
    assert name == "duckvault"

    merged = merge_server_entry("claude-desktop", config, name, vault)
    assert merged["status"] == "updated"
    assert merged["server_name"] == "duckvault"
    servers = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]
    assert list(servers.keys()) == ["duckvault"]
    assert servers["duckvault"]["args"][-2:] == ["serve", vault]


def test_mcp_registry_metadata_and_readme_ownership():
    repo_root = Path(__file__).resolve().parent.parent
    server = json.loads((repo_root / "server.json").read_text(encoding="utf-8"))
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    readme = (repo_root / "README.md").read_text(encoding="utf-8")

    pkg_version = pyproject["project"]["version"]
    assert len(server["description"]) <= 100
    assert server["version"] == pkg_version
    assert server["packages"][0]["version"] == pkg_version
    for arg in server["packages"][0]["packageArguments"]:
        assert arg.get("type") == "positional"
        assert "isPositional" not in arg
    assert f"mcp-name: {server['name']}" in readme
    assert "Development Status :: 5 - Production/Stable" in pyproject["project"]["classifiers"]
