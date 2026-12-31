# Design notes

## Principles

1. **Two write classes, one boundary.** *Automatic* writes (built-in memory mirroring,
   quick fact capture) land only in the memory zone, so nothing a background hook does
   can touch a hand-maintained page. *Deliberate* edits go through `wiki_memory_edit`,
   an explicit tool call that is visible in the transcript and carries a diff, and may
   touch any curated page. The boundary that actually holds is the untrusted zone: no
   `raw` directory anywhere is indexed, recalled, readable or **writable**.
2. **Untrusted zones are never read** by memory tools (see [security.md](security.md)).
3. **Recall must be fast and must never block a turn.** Hermes times out prefetch;
   FTS5 answers in milliseconds and work happens behind a bounded lock.
4. **Degrade, never fail.** A missing qmd, Node, PyYAML or wiki folder produces a
   warning and reduced function, never an exception.

### Why the old "curated pages are read-only" claim was dropped

It was never true, and a rule that is not enforced is worse than no rule: the agent
edited curated pages constantly through ad-hoc `terminal` Python — `chmod 644`, an
anchored `str.replace`, a bare `write_text`, `chmod` back — with no lock, no atomic
write, no secret scan and no mode discipline. Declaring the write impossible only
moved it somewhere unguarded. The replacement is a governed path whose guards are
verifiable, and the property that a memory provider really needs is preserved: what
gets injected is still trusted, because `raw` never enters the index and an edit can
only write content the agent deliberately chose.

## Architecture

```
Hermes MemoryManager
  ├─ system_prompt_block()  "memory is a wiki at <path>, N pages"
  ├─ prefetch(query)        top excerpts injected before each turn
  ├─ queue_prefetch(query)  warms the next turn in the background
  ├─ handle_tool_call(...)  wiki_memory_{search,read,write,status}
  └─ on_memory_write(...)   mirrors built-in memory additions
          │
   WikiMemoryProvider (__init__.py)      config.py: shared by provider and CLI
          ├─ WikiStore (store.py)        frontmatter, wikilinks, chunking,
          │                              secret guard, locked appends
          └─ Backend (search.py)         Fts5Backend (default), QmdBackend,
                                         HybridBackend (RRF fusion)
```

`cli.py` imports shared helpers from `config.py`, not from the package. Hermes loads
a plugin's CLI with the plugin registered as an empty package (its `__init__.py` is
not executed), so `from . import X` would fail there. `tests/test_cli_load.py`
reproduces that loading path.

## Why heading-scoped chunks

Injecting whole pages would blow the context budget and bury the relevant paragraph.
Chunking on H1 to H3 keeps excerpts small, self-describing and citable as
`page › heading`.

## Why FTS5 by default

| Backend | Query latency | Extra dependencies | Disk |
|---|---|---|---|
| `fts5` | under 1 ms (50 pages), 5 to 10 ms (2,000 pages) | none (stdlib) | about 1.5x the corpus |
| `qmd search` (BM25) | 200 to 300 ms | Node 22 + qmd | no models |
| `qmd vsearch` (vector) | seconds, slow first call | + models | about 0.3 GB |
| `qmd query` (hybrid + rerank) | 2 to 3 s warm | + models | about 1.6 GB |

A full FTS5 rebuild of a 2,000-file, 7.6 MB corpus takes about a quarter of a second.
There is no scale reason to leave FTS5 below several thousand pages; the reason to
add qmd is retrieval quality on inconsistent vocabulary. On a curated wiki, where
pages share consistent terms, BM25 over heading chunks answers conversational
questions well, and in testing it answered some that qmd's own BM25 mode missed.

### Alternatives considered

| Option | Why not |
|---|---|
| grep / ripgrep | No ranking, chunking or snippets. |
| sentence-transformers | Hundreds of MB of dependencies in the gateway process. |
| fastembed / sqlite-vec | Lighter, but still need an embedding stack and model download. |
| tantivy / whoosh | Keyword engines like FTS5, so no quality gain for an extra dependency. |
| Hosted embeddings | Sends the private knowledge base to a third party. |
| MCP note servers | Provide tools but no prefetch hook, so no automatic recall. |

## Why no automatic transcript ingestion

Writing every turn would turn the wiki into a chat log and remove what makes it
better than a database: a human can read it. `sync_turn()` is deliberately a no-op.

## Why no trust scores

Trust scores approximate "is this still true". A wiki answers that with `updated:`
frontmatter, git history and a person reading the page, all of which are legible in
a way a number is not.

## Lint is a findings model, not a print statement

`hermes hwiki lint` used to compute two numbers inline in `cli.py`, and its
`orphan` count treated every page without a backlink as a problem — including
memory-zone leaves that exist without backlinks by design. The rules now live in
`hygiene.py`, which turns `WikiStore` + config into a plain list of dicts:

```python
{"rule_id": "lint/overdue", "severity": "warning", "path": "wiki/concepts/foo.md",
 "description": "...", "due_date": "2026-12-30", "days_overdue": 1}
```

`cli.py` only groups and prints that list, one block of at most two lines per
rule. Keeping the model host-independent (pure stdlib, PyYAML optional, no
Hermes imports) means a machine-readable audit report or a scheduled job can
consume the same findings later without a rewrite. Adding a rule is a function
in `hygiene.py` plus one entry in `RULES`; the CLI needs no change.

Counting rules (documented in [configuration.md](configuration.md)):

- **Orphan candidates** are curated, indexed pages only. Everything under the
  configured `memory_dir`, `untrusted_dirs` (`raw/`), excluded paths and
  technical root files at depth 0 (`index.md`, `MOC.md`, `README.md`, ...) is
  never an orphan candidate. The scoping reads config values; no folder or
  profile name is hardcoded.
- **Self-links do not clear orphan status**; incoming links from other indexed
  pages (including root files) do.
- **Slug collisions are errors, title collisions are info.** Two pages with the
  same file name in different folders cannot be resolved by `[[slug]]`
  unambiguously; two pages that merely share an H1 are a maintenance hint.
- **`last_verified + review_interval_days` is a due date, never an expiry
  rule.** Lint reports overdue reviews; nothing is expired, rewritten or
  deleted.
- **Memory-zone pages (`status: auto`) are exempt from required frontmatter**,
  because the provider writes them, not a curator. Required fields, allowed
  `status` values and extra orphan exclusions are configurable
  (`lint_required_fields`, `lint_status_values`, `lint_orphan_exclude`) so
  vaults with their own frontmatter schema are not forced into one.
- **YAML is validated without changing the parser.** PyYAML is used when
  installed, with a small fallback checker otherwise. The unquoted-`title`
  breakage (issue #8) is reported as `lint/frontmatter-yaml` and left for that
  issue to fix.

## Migrating from holographic memory

`hermes hwiki migrate` reads a holographic `memory_store.db` read-only and files each
fact into the memory zone, one page per category. It introspects the source schema
rather than assuming it, keeps original dates, converts linked entities to
`#hashtags`, skips duplicates, and blocks secret-shaped facts. `--min-trust` filters
low-confidence facts; trust scores are not written into the wiki.

Recommended sequence: install hwiki while keeping the old provider active, run
`migrate --dry-run`, import, curate the imported pages into proper notes, then
switch `memory.provider` and restart. Keep the old database as a rollback.
