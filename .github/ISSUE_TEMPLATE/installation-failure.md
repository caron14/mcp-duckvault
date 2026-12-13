---
name: Installation / setup failure
about: duckvault setup or init fails, or the MCP client cannot start the server
labels: installation
---

**What happened**

<!-- Command you ran and the exact error -->

**Environment**

- OS:
- Python / uv version:
- MCP client + version (Claude Desktop, Cursor, ...):
- Install method (uv tool / pipx / pip):

**Diagnostics (no note bodies needed)**

Run and paste:
`duckvault doctor <vault> --json`, `duckvault status <vault> --json`,
`duckvault logs <vault> --tail 50`
