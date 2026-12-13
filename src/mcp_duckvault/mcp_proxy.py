"""stdio MCP surface that forwards every operation to the per-Vault daemon."""

import asyncio
import json
from typing import Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from .agent_guidance import SERVER_INSTRUCTIONS, register_prompts
from .daemon import DaemonClient
from .errors import DuckVaultError, with_hint


def create_proxy_server(client: DaemonClient) -> FastMCP:
    mcp = FastMCP("DuckVault-MCP", instructions=SERVER_INSTRUCTIONS)
    register_prompts(mcp)

    async def invoke(name: str, params: dict[str, object]) -> dict[str, object]:
        method = "status" if name == "get_index_status" else f"tool:{name}"
        try:
            return await asyncio.to_thread(client.call, method, params)
        except DuckVaultError as exc:
            raise ToolError(json.dumps(with_hint(exc).as_dict(), separators=(",", ":"))) from exc

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
    async def search_notes(
        query: str, tag: Optional[str] = None, limit: int = 5
    ) -> dict[str, object]:
        """Search the vault by meaning (start here for most questions).

        Use when the user asks what their notes say about a topic.
        ``tag`` is forgiving: "#Work", "work" and "WORK" are equivalent,
        and both "tag:" and "tags:" frontmatter are recognised.
        Example: search_notes(query="project deadline decisions", limit=5).
        """
        return await invoke("search_notes", {"query": query, "tag": tag, "limit": limit})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
    async def list_recent_notes(days: int = 7, limit: int = 20) -> dict[str, object]:
        """List notes I wrote recently, by file modification time.

        Use for "what have I been working on?" questions. Days are counted
        from today backwards on the files' own timestamps.
        """
        return await invoke("list_recent_notes", {"days": days, "limit": limit})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
    async def find_related_notes(path: str, depth: int = 1, limit: int = 10) -> dict[str, object]:
        """Find notes related to one specific note (links, tags, folders).

        ``path`` should be vault-relative (e.g. "notes/project.md");
        absolute in-vault paths, a "doc:" prefix, a missing ".md", and a
        unique file name are accepted too. Example:
        find_related_notes(path="project.md").
        """
        return await invoke("find_related_notes", {"path": path, "depth": depth, "limit": limit})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
    async def list_graph_neighbors(path: str, depth: int = 1, limit: int = 20) -> dict[str, object]:
        """Show everything connected to a note: headings, tags, links, folders.

        Use when the user asks what a note connects to, beyond other notes.
        ``path`` accepts the same forms as find_related_notes.
        """
        return await invoke("list_graph_neighbors", {"path": path, "depth": depth, "limit": limit})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
    async def hybrid_search_notes(
        query: str,
        tag: Optional[str] = None,
        limit: int = 5,
        graph_depth: int = 1,
    ) -> dict[str, object]:
        """Search by meaning, then widen through links to related notes.

        Use when the user wants both direct matches and connected notes
        ("and anything related"). Otherwise search_notes is simpler.
        """
        return await invoke(
            "hybrid_search_notes",
            {"query": query, "tag": tag, "limit": limit, "graph_depth": graph_depth},
        )

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
    async def search_okf_concepts(
        okf_type: Optional[str] = None, tag: Optional[str] = None, limit: int = 20
    ) -> dict[str, object]:
        """List structured OKF concept notes (notes with a YAML ``type:``).

        Only for vaults that use OKF frontmatter; for ordinary notes use
        search_notes instead.
        """
        return await invoke(
            "search_okf_concepts", {"okf_type": okf_type, "tag": tag, "limit": limit}
        )

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
    async def explain_okf_concept(concept_id: str) -> dict[str, object]:
        """Explain one OKF concept: metadata, resources, citations, relations.

        ``concept_id`` is the vault-relative path without ".md"
        (e.g. "concepts/attention"). Only for OKF vaults.
        """
        return await invoke("explain_okf_concept", {"concept_id": concept_id})

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
    async def get_index_status(
        include_failures: bool = False, failure_limit: int = 100
    ) -> dict[str, object]:
        """Is the index ready, syncing, or degraded? Call this when search
        results are empty or an error mentions readiness, before giving up.
        """
        status = await invoke(
            "get_index_status",
            {"failure_limit": failure_limit if include_failures else 0},
        )
        status["complete"] = status.get("index_state") == "ready"
        return status

    return mcp
