# ADR 0001: Use code-review-graph as the code parser, behind our own adapter

- **Status:** Accepted
- **Date:** 2026-12-11
- **Ticket:** RCA-19

## Context

The code knowledge graph (RCA-20 to RCA-26) needs a parser that turns a repository in any
language into functions, classes and the edges between them (contains, imports, calls,
inherits), with line ranges, and keeps that up to date as commits land.

Writing our own means tree-sitter grammars plus per-language resolution rules (aliases,
`self`/`this`, interfaces, dependency injection) for every language we support. That is
months of work before the graph is as good as an existing tool.

[code-review-graph](https://github.com/tirth8205/code-review-graph) is an open-source
tool that already does this: tree-sitter parsing for many languages, call resolution with
confidence tiers, framework resolvers (including Spring), flows, communities, and
incremental updates, stored in a SQLite `graph.db`.

## Options

1. **Build our own** tree-sitter parser with per-language packs.
2. **Reuse code-review-graph** directly, with its schema used throughout our code.
3. **Reuse code-review-graph behind an adapter** that converts its output into our own
   records, so the rest of the system never sees its schema.

## Decision

**Option 3.** Pin `code-review-graph==2.4.0`, run it as a subprocess, read its `graph.db`,
and convert it in `rca.code.parsers` (RCA-21) to our own `NodeRecord`/`EdgeRecord`. Only
the adapter knows about code-review-graph. If the tool stalls or its schema changes, we
replace or patch the adapter, not the graph, the API or the agent.

## Evidence

Measured with version 2.4.0 on macOS, Python 3.12, in an isolated virtual environment.

### Project health

| Check | Result |
|---|---|
| License | MIT |
| Activity | 38 releases since 2026-02; latest 2.4.0 on 2026-11-11; about 33k stars, 3k forks, 100 contributors |
| Size | about 88,600 lines of Python on `tree-sitter` + `tree-sitter-language-pack` |
| Network use | only for optional remote embedding providers and a docs tool; no telemetry |
| Files written | only `<repo>/.code-review-graph/`; nothing in the home directory |

### Output quality

| Repo | Language | Result |
|---|---|---|
| `samples/shop` | Python, 2 files | the same 13 classes and functions as our `ast` outline; `checkout → place_order → charge_card / reserve_stock / release_stock` resolved |
| spring-petclinic | Java + config, 50 Java files | 669 nodes and 3,975 edges; Spring routes as Endpoint nodes (`GET /owners/new → OwnerController.initCreationForm`); controller → repository-interface calls resolved through the injected field type; overloads named distinctly |

Edge kinds include CALLS, CONTAINS, IMPORTS_FROM, INHERITS, INJECTS, HANDLES, TESTED_BY
and DEPENDS_ON_CONFIG. Every edge has a confidence tier (EXTRACTED 1.0, INFERRED 0.8,
AMBIGUOUS, UNRESOLVED 0.2).

### Stability, incremental updates, speed

| Check | Result |
|---|---|
| Rebuild twice, or from a copy at another path | identical nodes and edges once the repo root is stripped |
| Add an overload above existing ones | existing overload names unchanged; the new one gets its own signature-hash suffix |
| One-file commit + `update` | 1 file re-parsed in 0.31 s; result identical to a full rebuild |
| commons-lang (664 Java files, 223k lines) | full build 17.7 s, 243 MB RAM, 14,372 nodes, 192,333 edges, `graph.db` 362 MB |
| fastapi (1,239 Python files, 137k lines) | full build 6.8 s, 112 MB RAM, 13,147 nodes, 56,386 edges |

### Call resolution

| Repo | Calls resolved to repo symbols (EXTRACTED + INFERRED) | AMBIGUOUS | UNRESOLVED |
|---|---|---|---|
| commons-lang | 24.9% | 19.6% | 55.5% |
| fastapi | 21.5% | 0.2% | 78.4% |
| spring-petclinic | 19.8% | 2.3% | 77.9% |

A random sample of 25 UNRESOLVED calls inside fastapi's own package were all library or
builtin calls (`getattr`, `isinstance`, `Doc`, `get_origin`, ...), not missed internal
calls.

## What the adapter must do (RCA-21)

1. **Strip the repo root.** Qualified names and paths are absolute
   (`/abs/path/app.py::charge_card`); store `app.py::charge_card` and repo-relative paths.
2. **Drop UNRESOLVED calls from the main graph.** They are library calls. Keep a count per
   function if useful, not edges.
3. **Keep AMBIGUOUS calls with confidence below 1**, so the agent treats them as "maybe".
4. **Map kinds** to ours (File, Class, Function/Method, Test, Endpoint, ConfigProperty;
   CONTAINS, IMPORTS, CALLS, INHERITS, INJECTS, HANDLES, TESTED_BY) and skip kinds we don't
   use (YamlPath, JsonPath, DocSection), which also keeps big repos small.
5. **Add what is missing:** FastAPI route detection (Python routes are not detected) and
   decorator lines in line ranges (it starts a function at `def`, not at its decorator).

## Consequences

- RCA-21 becomes an adapter instead of a parser: much less work, with Java, Python and
  many other languages at once.
- RCA-23 (incremental update) can call `code-review-graph update` and only needs to carry
  the changed files into Neo4j.
- Part of RCA-24 comes for free: Spring Endpoint nodes and HANDLES edges.
- We depend on a third-party tool with 71 transitive packages, run as a separate process
  in its own environment so its dependencies never conflict with ours.

## Risks

| Risk | Mitigation |
|---|---|
| One maintainer wrote most of the code (about 1,400 of the commits; the next contributor has 44) | MIT license, so we can fork; the adapter limits how much of our code depends on it |
| A new version changes the schema (`metadata.schema_version` is 15) | pin the version; the adapter checks `schema_version` and refuses unknown ones; upgrade deliberately with the adapter tests |
| Large `graph.db` on big repos | it is a temporary build file per clone; only the kinds we use go into Neo4j |
| Its `install` command registers hooks and MCP servers in coding tools | never run `install`; only call `build`, `update` and `postprocess` |

## Revisit when

- a language we need is missing or resolves poorly, or
- the project is abandoned for 6+ months, or
- a schema change costs more than a day of adapter work.

At that point, fork it or write a parser for that language behind the same adapter
interface.

## Reproduce

```bash
uv venv --python 3.12 /tmp/crg && uv pip install --python /tmp/crg/bin/python "code-review-graph==2.4.0"
/tmp/crg/bin/code-review-graph build --repo <copy-of-repo>        # never on a repo you don't want written into
/tmp/crg/bin/code-review-graph postprocess --repo <copy-of-repo>
sqlite3 <copy-of-repo>/.code-review-graph/graph.db "select kind, confidence_tier, count(*) from edges group by 1, 2"
```
