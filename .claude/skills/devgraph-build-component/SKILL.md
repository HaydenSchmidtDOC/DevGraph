---
name: devgraph-build-component
description: Use when a repository needs node types, relationships or MCP tools DevGraph doesn't extract by default. Decides between configuration (devgraph.schema.yaml / devgraph.tools.yaml, no DevGraph change) and a new built-in extractor (see adding-a-language), and walks through the configuration path.
---

# Building a component for a repository's graph

Most new structure needs no change to DevGraph. Pick the first row that fits:

| Need | Use |
|---|---|
| Files/folders as nodes, parent edges | `devgraph.schema.yaml`, `provider: filesystem` |
| Nodes or links from Markdown front matter | `provider: docs` |
| Co-change or authorship between files | relationship `provider: git` |
| File-level imports, calls, extends | relationship `provider: ast` (built-in extraction lifted to your file type) |
| Extra fields on a built-in label (Function, Module, ...) | node type with that label, `metadata`, no `key`, filled by a `custom` source |
| Anything derivable from file contents | `provider: custom` with a script (trust-gated, sandboxed) |
| A question agents ask often | `devgraph.tools.yaml`: `cypher`, `script` or `composition` tool |
| A new programming language | not config: follow `.claude/skills/adding-a-language` |

The schema format, the provider fields and the sandbox rules are in README.md
("Project schema", "Project tools (preview)") and
`docs/superpowers/specs/2026-12-11-providers-sandbox-design.md`. Read those, not
this file, for field names.

## Steps

1. Write the entry in the repository's `devgraph.schema.yaml` (or with
   `devgraph config schema add`, which validates before writing). A
   user-defined node type needs a `key`: the properties that say "same thing
   as last run". `[path]` for anything file-shaped; never a line number or a
   hash of the body.
2. `devgraph config validate` until clean. For a script: `devgraph config
   scripts list`, review it, `devgraph config scripts trust <repo_id>`.
   `devgraph doctor` reports rejected, untrusted and failing scripts and
   whether the sandbox (Podman) is available.
3. Apply: the agent rescans after the 5-minute quiet period; `devgraph rescan
   <repo_id> --now` applies at once.
4. Query it: add a tool to `devgraph.tools.yaml` (reference `$repo_id`), then
   `devgraph config tools trust <repo_id>`. Running MCP sessions pick it up
   within 2 seconds; a tools edit never reindexes.
5. Check on the Config page (Settings > Config): badges show what an MCP
   session would serve and any script trust or failure.

## Pitfalls

- A label that only differs in case from a built-in is refused; reuse the
  built-in label to extend it instead.
- Two repositories declaring the same label with different keys conflict
  (`devgraph doctor` names them); keys are database-wide constraints.
- `extends: none` turns the built-in extractors off for that repository.
- The global store (`devgraph config schema ... --global`) can't name scripts,
  and changing it rescans every repository that extends the defaults.
- The sandbox is defence in depth, not a security boundary: trust only
  scripts you have read.
