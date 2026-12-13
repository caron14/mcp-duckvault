"""Clean-room setup E2E: duckvault setup on a fresh vault + client config.

Runs the documented one-command path with an isolated HOME/DUCKVAULT_HOME,
then checks registration, diagnosis, and search through stdio MCP. Requires network for the one-time
model/VSS download; everything after must work offline.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def search(entry: dict, env: dict[str, str]) -> None:
    params = StdioServerParameters(
        command=entry["command"], args=entry["args"], env={**env, **entry.get("env", {})}
    )
    async with asyncio.timeout(180), stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            result = await session.call_tool("search_notes", {"query": "first search"})
            assert not result.isError, result.content
            assert result.structuredContent, result.content
            assert result.structuredContent["items"][0]["path"] == "note.md"


def run(command: list[str], *, env: dict[str, str], timeout: int = 1200) -> str:
    result = subprocess.run(
        command, capture_output=True, check=False, env=env, text=True, timeout=timeout
    )
    if result.returncode != 0:
        raise AssertionError(
            f"Command {command!r} exited {result.returncode}.\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result.stdout


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: setup_smoke.py DUCKVAULT_EXECUTABLE")
    executable = sys.argv[1]
    with tempfile.TemporaryDirectory(prefix="duckvault-setup-smoke-") as temporary:
        root = Path(temporary)
        vault = root / "vault"
        vault.mkdir()
        (vault / "note.md").write_text(
            "# Release notes\nDuckVault setup must reach first search.\n",
            encoding="utf-8",
        )
        fake_home = root / "fake-home"
        fake_home.mkdir()
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(fake_home),
                "APPDATA": str(fake_home / "AppData" / "Roaming"),
                "USERPROFILE": str(fake_home),
                "DUCKVAULT_HOME": str(root / "duckvault-home"),
            }
        )
        # Preview path requires no downloads and must be JSON-clean.
        preview = json.loads(
            run(
                [
                    executable,
                    "setup",
                    str(vault),
                    "--print-only",
                    "--json",
                    "--client",
                    "claude-desktop",
                ],
                env=env,
                timeout=120,
            )
        )
        assert preview["status"] == "planned"
        assert preview["preflight"]["scanned"] == 1

        setup = json.loads(
            run(
                [
                    executable,
                    "setup",
                    str(vault),
                    "--non-interactive",
                    "--json",
                    "--client",
                    "claude-desktop",
                ],
                env=env,
            )
        )
        assert setup["status"] == "complete", setup
        clients = setup.get("clients") or []
        assert clients and clients[0]["status"] in {"created", "updated", "unchanged"}, clients
        config_path = Path(clients[0]["path"])
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        entry = next(iter(saved["mcpServers"].values()))
        assert entry["command"] not in {"duckvault", "duckvault.exe"}
        assert Path(entry["command"]).is_absolute()
        assert Path(entry["command"]).samefile(executable)

        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        doctor = json.loads(run([executable, "doctor", str(vault), "--json"], env=env, timeout=120))
        assert doctor["status"] == "ok", doctor["checks"]

        listed = json.loads(run([executable, "list", "--json"], env=env, timeout=120))
        assert listed["count"] == 1, listed
        endpoint = Path(setup["mcp_config"]).with_name("endpoint.json")
        try:
            asyncio.run(search(entry, env))
            repeated = json.loads(
                run(
                    [executable, "setup", str(vault), "--client", "claude-desktop", "--json"],
                    env=env,
                )
            )
            assert repeated["clients"][0]["status"] == "unchanged", repeated
        finally:
            if endpoint.exists():
                run([executable, "daemon", "stop", str(vault)], env=env, timeout=60)
                deadline = time.monotonic() + 30
                while endpoint.exists() and time.monotonic() < deadline:
                    time.sleep(0.1)
                assert not endpoint.exists()


if __name__ == "__main__":
    main()
