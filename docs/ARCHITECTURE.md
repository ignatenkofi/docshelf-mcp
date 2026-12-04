# Architecture

## Goals

1. **Make a large document collection legible to an LLM** without loading the whole thing into context.
2. **Stay close to a normal git repo.** Anything the tool produces should be plain Markdown / JSON that a human can edit, diff, and commit.
3. **Be cheap to run.** No vector DB, no remote service, no GPU required for the default path.

## Data flow

```
┌────────────┐       ┌──────────────┐       ┌──────────────┐
│ PDF or .md │  ──▶  │  converter   │  ──▶  │   splitter   │
└────────────┘       │ (pymupdf4llm │       │  (clean +    │
                     │ or marker)   │       │  H2 slice)   │
                     └──────────────┘       └──────┬───────┘
                                                   │
                                                   ▼
                                          ┌──────────────────┐
                                          │ docs/<category>/ │
                                          │   <doc>.md       │
                                          │   <doc>/         │
                                          │     001-*.md     │
                                          │     002-*.md     │
                                          └────────┬─────────┘
                                                   │
                                                   ▼
                                          ┌──────────────────┐
                                          │   indexer        │
                                          │  (scan + build   │
                                          │   INDEX.md)      │
                                          └──────────────────┘
```

## Modules

| Module | Responsibility |
|---|---|
| `core.slugify` | Unicode-safe filename slug. Pure function. |
| `core.converter` | PDF → Markdown via pymupdf4llm (`fast`) or marker-pdf (`high`). Both engines are extras (`pdf`, `high-quality`) and imported lazily. |
| `core.splitter` | Cleanup heuristics + H2-based section split. Decides whether to split based on byte size + H2 count; divides a chapter still over the threshold at its H3 (then H4) headings into `NNN-MM-slug.md` pieces (`plan_split`). |
| `core.indexer` | Walks the on-disk shelf, builds `INDEX.md`. Renders raw GitHub URLs when a remote is configured. |
| `core.shelf` | High-level facade (`Shelf` class). Coordinates the four modules above and persists shelf metadata. |
| `tools` | Pydantic input models + thin wrappers around `Shelf`. Returns plain dicts. |
| `server` | MCP server (`MCPServer`, mcp SDK 2.x). Each `@mcp.tool` is a thin wrapper around `tools.py` that JSON-serialises the result. Also registers every shelf file as a read-only `docshelf:///` MCP resource. |
| `config` | Resolves `DOCSHELF_ROOT` env var → shelf root path. |

## Design choices

### Why a flat `docs/<category>/` layout instead of nested?

Two reasons:
1. Categories map naturally onto INDEX sections (`## Routers`, `## Switches`). Nested categories explode the surface area without adding clarity.
2. The raw GitHub URL is shorter and easier for the model to reason about: `…/main/docs/routers/foo.md` vs `…/main/docs/network/router/vendor/foo.md`.

If you need deeper hierarchy, you can always introduce sub-shelves and link them from a parent `INDEX.md`.

### Why split on H2 (not H1 or H3)?

In practice, the H1 of a converted PDF is "the document title" — there's exactly one, and splitting on it is pointless. H3 yields tiny fragments (every sub-section becomes a file). H2 maps to "chapter" in 90% of technical documents and gives natural ~5–50 KB chunks.

Large manuals break that last claim: chapters of 189–453 KB, four to nine times the threshold. So H2 stays the first cut, and only a chapter still over the threshold is cut again at H3 (then H4) — the fragments H3 would make of a normal chapter never appear. The pieces are flat files in the document's split directory, `003-00-…` (the chapter heading and intro), `003-01-…` and so on, not a subdirectory per chapter: a split directory stays a flat set of `NNN-*.md` files, the shape every safety check (`inspect_split_dir`, the only line docshelf deletes up to), `remove_document`, `rename_document`, search and the git check already handle, and a docshelf from before reads such a split as ordinary sections instead of a foreign directory it must refuse. The nesting lives in the names: files that share a leading number are the pieces of one section, which only a divided section's files do.

### Why generate `INDEX.md` from disk every time?

To keep the index trivially correct. The on-disk shape is the source of truth — the index is a render of it. Any tool can mutate `docs/` and call `rebuild_index` without needing to know what was there before.

### Why store metadata in `.meta.json` per category?

Document titles can be long, contain punctuation, and need editing. Putting them in a sidecar JSON keeps the *filename* slug stable (so links don't rot) while letting the human override the display string. The shelf-wide `.docshelf.json` only holds shelf-level config (name, remote, branch, category order).

### Why not git-aware?

A few reasons:
1. Agents calling tools shouldn't accidentally commit + push.
2. Different users want different git workflows (no commit, signed commits, conventional commits, …).
3. The shelf is useful even outside git (local scratch directory, S3-hosted, …).

The README + `add_document`'s response include the suggested git command, so the human / agent stays in the loop.

### Why `MCPServer` + Pydantic?

`MCPServer` auto-generates input schemas from Pydantic models — that's the modern MCP Python idiom and minimises the gap between "Python function" and "MCP tool". Tool implementations live in `tools.py` so they're testable without an MCP runtime.

The class was called `FastMCP` (`mcp.server.fastmcp`) until SDK 2.0.0 renamed it to `MCPServer` (`mcp.server.mcpserver`); the decorators, `add_resource`, and `FunctionResource` carried over unchanged. Because "the module imports" cannot tell you whether a client can still talk to the server, a change at this level is judged by `tests/test_stdio_protocol.py` — a real client over stdio — and not by the import smoke check.

### Why expose shelf files as MCP resources (not only tools)?

Tools are imperative — the model has to *decide* to call `docshelf_read_document` with a path. MCP **resources** are declarative: the client sees the shelf's files up front and can browse or attach them like any other resource, which is the natural fit for "here is a collection, pick what you need". So `server.register_shelf_resources` publishes `INDEX.md` and every document / split section under `docs/` as read-only `docshelf:///<relative-path>` resources.

Design constraints, all handled in `server._read_shelf_file` / `register_shelf_resources`:

- **Freshness over caching.** The resource *set* is re-synced on server start and after every mutating tool call, and each read pulls fresh bytes from disk — the shelf is the source of truth, exactly as with `INDEX.md`.
- **Bounded payload.** Reads are capped at 1 MB and snapped to a UTF-8 character boundary (the same fix `read_document` got), with a truncation notice pointing back at the paging tool — a giant datasheet can't blow up a context window.
- **Confined + read-only.** A resource can only read inside the shelf root, and resources never mutate; all writes still go through the tools.

## Extension points

- **Different conversion engines.** Add a branch in `core.converter:pdf_to_markdown`.
- **Different splitting strategies** (size-based, semantic, …). The `splitter` module exposes `should_split` and `split_by_h2` as orthogonal building blocks.
- **Different index renderers.** `core.indexer:build_index` is a pure function from `(name, entries, config) → str`. Subclass / replace it to emit JSON, HTML, an Astro site, etc.
- **Different URL providers.** `core.indexer:shelf_url` maps a shelf-relative path to a fetch URL per the configured `provider` (`github` / `gitlab` / `gitea` / `custom` / `none`). Add a branch there (or use `provider="custom"` with a `url_template`) to target a new host.
- **Embedding search.** Drop in a vector index next to the grep search. Same `Shelf.search` signature.

## Non-goals

- We don't replace [llamaindex](https://github.com/jerryjliu/llama_index) / [haystack](https://github.com/deepset-ai/haystack) / [LangChain](https://github.com/langchain-ai/langchain). They give you retrieval+generation pipelines. `docshelf-mcp` gives you a navigable static document collection. They compose fine.
- We don't try to be a CMS. There's no auth, no editor, no UI. The shelf is editable in any text editor / VS Code / GitHub.
