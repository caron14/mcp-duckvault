"""Shared server instructions and prompts for the MCP and proxy surfaces.

Both ``mcp_server.create_mcp_server`` and ``mcp_proxy.create_proxy_server``
must expose identical guidance (AGENTS.md parity rule); keeping the text in
one module makes drift impossible.
"""

from typing import Any

SERVER_INSTRUCTIONS = """\
DuckVault-MCP searches the user's local Obsidian/Markdown vault. All content
stays on this machine; answers should be grounded in tool results and cite
the returned Obsidian links.

How to work:
1. For a question about the user's past notes, start with search_notes.
   Use hybrid_search_notes when related/linked notes matter too.
2. Use find_related_notes / list_graph_neighbors when the user names a
   specific note: pass its vault-relative path (e.g. "notes/project.md").
   Absolute paths inside the vault, a "doc:" prefix, and a unique file name
   are also accepted and normalised.
3. The OKF tools (search_okf_concepts / explain_okf_concept) only apply to
   vaults whose notes carry a YAML frontmatter "type:". If the vault has no
   such concepts, do not force them; plain search is the right tool.
4. Tags are forgiving: "#Work", "work" and "WORK" match the same tag, and
   both "tag:" and "tags:" frontmatter are recognised.
5. If results are empty or an error mentions readiness, call
   get_index_status before giving up, and follow any "hint" field in the
   result/error: it contains the concrete next step for the user.
6. Snippets are the start of the best-matching chunk (max 2000 chars), not
   the whole note. Say so when the snippet may be truncated.
"""


def register_prompts(mcp: Any) -> None:
    """Register guided prompt templates identically on both surfaces."""

    @mcp.prompt()
    def find_in_my_notes(topic: str) -> str:
        """Search my notes for a topic and answer from what is found."""
        return (
            f'Search my notes for "{topic}" using search_notes. '
            "If nothing is found, check get_index_status, then suggest "
            "rephrasing or dropping any tag filter. Answer only from the "
            "returned notes and cite their Obsidian links."
        )

    @mcp.prompt()
    def explore_related_notes(path: str) -> str:
        """Find notes related to a specific note and explain the connections."""
        return (
            f'Use find_related_notes for "{path}" (vault-relative path). '
            "Summarise each related note in one line and say how it connects "
            "(link, tag, or folder), citing Obsidian links."
        )

    @mcp.prompt()
    def daily_review(days: int = 7) -> str:
        """Review what I wrote recently."""
        return (
            f"Use list_recent_notes with days={days} and summarise what I "
            "have been working on, grouping by theme where obvious. Cite "
            "Obsidian links and do not invent content for empty days."
        )
