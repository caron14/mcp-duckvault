# Using DuckVault through your AI assistant

You do not call the tools yourself — you ask your assistant in natural
language and it picks the right DuckVault tool. These prompts work well:

| You want | Say something like |
|---|---|
| Find notes about a topic | “Search my notes for the decision about X.” |
| Also see connected notes | “Find notes about X, and anything linked to them.” |
| What is related to this note? | “What is related to `projects/alpha.md`?” |
| What have I written lately? | “Summarise what I worked on this week.” |
| Everything connected to a note | “Show headings, tags and links connected to `…`.” |

Japanese examples / 日本語例:

- 「私のノートから『転職活動の進め方』について探して」
- 「`projects/alpha.md` に関連するノートを教えて」
- 「今週書いたノートを要約して」

## What your assistant can use

| Tool | When it is used for you |
|---|---|
| `search_notes` | Meaning-based search. The default starting point. |
| `hybrid_search_notes` | Meaning search widened through note links/relations. |
| `find_related_notes` | Notes related to one specific note. |
| `list_graph_neighbors` | Headings, tags, folders and links connected to a note. |
| `list_recent_notes` | Recent notes by file modification time. |
| `search_okf_concepts` / `explain_okf_concept` | Only for vaults using OKF (`type:` frontmatter) structured notes. |
| `get_index_status` | Used automatically when results are empty or the index is syncing. |

Notes:

- Tags are forgiving: `#Work`, `work` and `WORK` match the same tag.
- Paths may be vault-relative (`notes/project.md`), absolute (inside the
  vault), or just a unique file name (`project.md`).
- Results include Obsidian links (`obsidian://open?…`) — click to open the
  exact note. Snippets are the start of the best-matching section, not the
  whole note.
- Notes are re-indexed automatically while the daemon runs; edits in
  Obsidian appear in search within moments. `duckvault sync <vault>` forces
  a full check.

## CLI for humans

```bash
duckvault status <vault>     # readiness + last sync + any failures
duckvault sync <vault>       # force a sync
duckvault sync <vault> --dry-run --json   # preview what would change
duckvault doctor <vault>     # diagnose (codes + plain-language labels)
duckvault list               # registered vaults
duckvault logs <vault>       # daemon log tail
duckvault visualize <vault> --output graph.html  # offline graph viewer
```

`visualize` pauses and restarts the daemon for you; add `--keep-stopped`
to leave it stopped. See [privacy and backup](privacy-and-backup.md) before
running it on sensitive vaults.
