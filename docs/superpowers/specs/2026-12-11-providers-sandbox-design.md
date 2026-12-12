# Providers, script sandbox and configurable tools (issue #1, closing slice)

Most of issue #1 had shipped before this slice (schema file and loader,
filesystem and docs providers, rescan semantics, `devgraph config`, Cypher
project/global tools, the Config page). This slice adds what was still open:

1. **Format.** `git`, `ast` and executable `custom` providers; metadata-only
   extensions of built-in labels; the global schema store; script and
   composition tools and `returns` schemas.
2. **Extraction.** Every node carries the fixed metadata `extractor` and
   `schema_version`; `extends: none` turns the built-in extractors off; the
   git, ast and custom providers run; scripts run in the sandbox.
3. **CLI.** `config scripts trust|untrust|list`, `config schema ... --global`,
   `doctor` reports scripts and the sandbox.
4. **MCP.** Script and composition tools are served; results are checked
   against `returns`; a session with no env/cwd scope asks the client for its
   roots once and pins exactly one repository.
5. **UI.** The Config page shows global node types and relationships, script
   and composition tools, and script trust and failures.

## Fixed metadata

Every node gets `schema_version` (graph/schema.py `SCHEMA_VERSION`) and
`extractor`: a provider's bare name (`filesystem`, `docs`, `git`, `ast`,
`custom`) or `builtin:<extractor>` (`builtin:python`, `builtin:containers`,
...). The engine stamps them in `_upsert_nodes_tx`, so no extractor changes.
"Is this a provider's node" is now "`extractor` is set and doesn't start with
`builtin:`". Both properties are hidden from node views (`describe_node`, the
dashboard inspector), like other bookkeeping. Identities (the MERGE keys) don't
change: `tests/indexer/test_no_config_identity_live.py` compares node and
relationship identities of a no-config repository against a snapshot taken
on master before this slice.

## Built-in extensions

A node type whose label is a built-in label, with `metadata` and no `key`,
extends that label: DevGraph's identity stays, nothing is constrained, and a
`custom` source may fill the declared fields on that label's nodes in each
matching file. A case-variant of a built-in label is still refused.

## Global schema

`global-schema.json` sits beside the registry database (like
`global-tools.json`). Resolution with `extends: default` is built-ins, then
global, then the project file; a project entry replaces a global one of the
same label or type, and a label both declare with a metadata field of
different types fails closed. `extends: none` ignores the store. The store
can't name scripts. Its bytes are part of every repository's schema hash,
so editing it schedules every repository's rescan after the quiet period.

## Providers

- `git` (`git: {kind: co_change|modified_by, min_count}`): from the filesystem
  file type to itself (co-change, `count` on the edge) or to `Commit`. It
  reads history only as a stream of `Change(change_id, timestamp, author,
  paths)` (`providers/git.py`), so a non-git source-control provider can feed
  it. Rebuilt whole on a full scan and after each git-history sync.
- `ast` (`ast: {edge: imports|calls|extends}`): lifts the built-in `IMPORTS`,
  `CALLS` or `EXTENDS` edges onto the file type (`count` on the edge).
  Rebuilt whole after each batch, removal and full scan.
- `custom` (`script`, `paths`, `reads`, `params`): see below.

## Script sandbox

A script is `def derive(ctx) -> dict | list[dict]`. Layers, each enough to
stop the obvious attack on its own:

1. **Trust.** A script runs only when its bytes hash to the sha256 the user
   approved for that repository and path (`devgraph config scripts trust`,
   registry table `script_trust`). A changed script needs approving again, so
   `devgraph add <cloned-repo>` never runs code that came with the repository.
2. **Static scan at load** (`sandbox/scan.py`). It refuses: imports outside
   `os.path`, `re`, `json` and `pathlib`; `exec`, `eval`, `compile`,
   `__import__`, `open` and the reflection builtins; names or attributes
   starting with `_`; `str.format`; frame, code and traceback attributes;
   `while True`; `global`. `devgraph doctor` and `config validate` report the
   reasons.
3. **Restricted runtime** (`sandbox/worker.py`): safe builtins only, and the
   allowlisted modules as proxies that expose functions, never module
   objects. `pathlib.Path` is a pure path class with no I/O. `ctx` is deeply
   immutable. Output must be plain JSON data under a row cap and a size cap.
4. **Container.** The worker runs in the `devgraph-sandbox` Podman image
   (`python:3.13-slim` plus `scan.py` and `worker.py`, built on first use).
   It runs with `--network=none --read-only --cap-drop=ALL
   --security-opt=no-new-privileges`, as user 65534, with no mounts, a 1 MiB
   tmpfs, and `--memory`/`--pids-limit` where Podman's cgroups provide them.
   The worker's `RLIMIT_AS` caps memory either way. Scripts never touch the
   filesystem: DevGraph reads the file (only with `reads: true`) and passes
   the text in `ctx`.
5. **Limits per invocation.** Wall-clock timeout (the host kills the
   container; the next call starts a new one), memory cap and row cap. A
   breach fails only that file's extraction (or that tool call), with a named
   error (`timeout`, `memory`, `row_cap`, `rejected`, `invalid_output`,
   `unavailable`). The file keeps the graph it last produced, and the failure
   is recorded on the Repository node (`script_failures`) for `doctor`.

**Deviation from the issue.** The issue asked to run scripts "inside the
existing Podman container". The only existing container is `devgraph-neo4j`
(the `neo4j:5.26-community` image, which has no Python), and Neo4j may run
under Docker or not in a container at all. Scripts therefore run in their own
`devgraph-sandbox` container. When Podman is unavailable, nothing falls back
to the host: scripts are not run, and `doctor`, `notices` and the recorded
failures say why.

**This is defence in depth, not a security boundary.** It suits a
local-first, single-user tool indexing repositories the user registered and
scripts the user approved. Don't rely on it to run hostile code on a shared
machine.

## Tool kinds

- `cypher` (default; unchanged).
- `script`: `script` plus an optional read-only `cypher` prefetch (same
  rules, injected `$repo_id`). The script gets `ctx = {params, rows}` and
  runs in the sandbox under the tool's `timeout_s` and `max_rows`. It never
  gets a graph handle. Repository-only: refused in the global store.
- `composition`: `steps` (up to 10) call other served tools (built-in,
  project or global, never itself) with literal arguments or `$param`
  references. `transform: concat` joins their `results` lists;
  `transform: merge` returns `{step_name: result}`. Nested compositions are
  refused at call time.
- `returns` (any kind): a JSON Schema each result row (`concat`, `cypher`,
  `script`) or the merged object is checked against. A mismatch is a curated
  `ToolError`.

## Session scope from roots

When neither `DEVGRAPH_MCP_REPO` nor the working directory picks a
repository, the server asks the client for `roots/list` once, after
`initialized`. If the roots resolve to exactly one registered repository,
that repository is pinned for the session's lifetime, its tools are
registered and `tools/list_changed` is sent. Otherwise nothing is pinned.
Later root changes are ignored.
