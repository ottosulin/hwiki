# hwiki: a markdown wiki as Hermes Agent memory

**Long-term memory you can browse and edit easily.** hwiki turns a folder of markdown
files into [Hermes Agent](https://github.com/NousResearch/hermes-agent) memory.
The agent recalls from it before every turn and files new facts into it. You read,
edit and reorganise the same files in editors and tools like Obsidian, and track every
change in git.

The idea and structure is based on [Karpathy's LLM wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f).

No opaque databases you can't easily browse, no cloud service, no extra dependencies: Python's
standard library and a local SQLite FTS5 index. 

You think querying the markdown memory is slow? The provider answers in milliseconds.

## Why hwiki

| Typical agent memory | hwiki |
|---|---|
| Opaque rows or vectors | Plain markdown pages you can read |
| Fixing outdated and wrong memories | Quickly skim over pages and fix with any editor |
| No history | `git log`, `git diff`, `git blame` |
| A pile of facts | Pages, headings, `[[wikilinks]]`, frontmatter, backlinks |
| Data leaves the machine (hosted options) | Local files, local index, zero network calls |
| Backups and restores | Simple and flexible; just sync with tools like Obsidian and Nextcloud, git history gives you the ability to revert any changes |

### Work on the same knowledge base as your agent

The wiki is a shared artifact, and you and the agent are co-authors:

- **You curate in your favourite editor.** Write pages, link them, restructure folders. hwiki
  re-indexes changes automatically, so the agent sees your edits within a minute.
- **The agent recalls what you wrote.** Before each turn the most relevant
  heading-sized excerpts are injected, with page and section, so answers are
  grounded in your notes and citable.
- **The agent writes to a staging area, never over your pages.** New facts are stored as
  dated bullets in `wiki/memory/`. You review them in your favourite markdown editor, promote what
  matters into proper pages, and delete the rest. One `git diff` shows everything
  the agent added.
- **The graph works for both of you.** `[[wikilinks]]` and backlinks render in
  tools like Obsidian's graph view and let the agent follow links instead of re-searching.

## Install

```bash
hermes plugins install https://github.com/ottosulin/hwiki
hermes memory setup            # choose "hwiki", point it at your wiki folder
hermes gateway restart         # or restart the CLI
hermes hwiki status            # verify: root, backend, page count
```

Or configure it non-interactively:

```bash
hermes config set memory.provider hwiki
cat > ~/.hermes/hwiki.json <<'JSON'
{ "wiki_path": "~/wiki" }
JSON
```

Any folder of markdown works, including for example an existing Obsidian vault.

## How it works

```
my-wiki/
├── wiki/              indexed and recalled, human-curated
│   ├── concepts/ ...
│   └── memory/        the ONLY place the agent writes (dated bullets)
└── raw/               never indexed, never recalled, never readable by memory tools
```

- **Recall:** heading-scoped chunks from SQLite FTS5 (BM25). Sub-10 ms on a
  2,000-page wiki. Optional [qmd](https://github.com/tobi/qmd) hybrid semantic
  search, with automatic fallback to FTS5 if qmd is missing or slow.
- **Writes, two classes.** *Automatic* writes (built-in memory mirroring, quick
  fact capture) are append-only to `memory_dir`, de-duplicated, with a secret guard
  that refuses API keys, tokens and private keys. *Deliberate* edits go through
  `wiki_memory_edit`: an explicit call that may touch any curated page, guarded by
  exact-match anchors, atomic writes, mode preservation, a per-wiki lock, an
  `expect_sha256` check and a `dry_run` preview.
- **Untrusted sources:** put third-party documents in `raw/`. Any `raw` directory,
  at any depth, is never indexed, never recalled, never readable and never writable.
  They never reach auto-injected context, which is where prompt-injection attacks are
  most dangerous. Summarise them into `wiki/` yourself.
- **Background agents are read-only:** in cron, subagent and flush contexts the
  write and edit tools are not offered, so automated runs cannot pollute your wiki.

## About agent's access to the wiki

The restricted tool set is intentional: it exists for cases where you do not want to
give the agent unrestricted access to the wiki files, and for those cases it still
holds — automatic writes stay in the memory zone, background contexts are read-only,
and `raw/` is closed at any depth.

**Editing curated pages is no longer the gap it was.** There is now a
`wiki_memory_edit` tool (replace, insert, set_section, set_frontmatter, create,
rewrite, move, delete, batch), so keeping pages up to date does not require handing
the agent `grep` and `sed`. It is deliberately stricter than a shell script rather
than looser: exact-match anchors that must be unique, an atomic mode-preserving
write, a per-wiki lock over the whole read-modify-write cycle, a secret scan on
inserted text, an `expect_sha256` guard against editing a page that changed since it
was read, and `dry_run` to preview the diff. Every call returns that diff.

**In practice in many use cases the agent should have access** (running on the same
filesystem, or the wiki directory mounted into the sandbox) **to the wiki files**.
Giving the agent _also_ unrestricted access gives it the most freedom to keep wiki
pages up to date, save multiple documents from research, and so on. Plugin tool
interfaces will always have some friction compared with `grep`, `sed` and the other
command line tools. The trade is worth naming though: tool-mediated edits are
attributable and reviewable — each one arrives with a diff, a lock, a secret scan and
a mode check — while a shell one-liner has none of those. The search tool will also
outperform grep as the page count grows, and it keeps results free of hits from saved
raw material.

## Agent tools

| Tool | Purpose |
|---|---|
| `wiki_memory_search` | Ranked excerpts across the wiki (optional frontmatter filter) |
| `wiki_memory_read` | Whole page by path, slug or `[[wikilink]]`, with links, backlinks and the sha256 that edits require |
| `wiki_memory_list` | Page inventory with frontmatter filters (glob / spine / type / status / updated_since) |
| `wiki_memory_write` | Append a dated fact to a page in the memory zone |
| `wiki_memory_edit` | Edit any curated page: replace, insert, set_section, set_frontmatter, create, rewrite, move, delete, batch |
| `wiki_memory_status` | Index stats; with `lint`, dangling links and orphan pages |

## CLI

```bash
hermes hwiki status              # root, backend, counts
hermes hwiki search "release process"
hermes hwiki index               # force a full reindex
hermes hwiki lint                # hygiene findings: dangling links, frontmatter, overdue, orphans
hermes hwiki config              # resolved configuration
hermes hwiki migrate --dry-run   # import facts from the holographic provider
```

## Configuration

`$HERMES_HOME/hwiki.json`. Only `wiki_path` is required.

| Key | Default | Description |
|---|---|---|
| `wiki_path` | | Wiki root. `~` and `$HERMES_HOME` expand. |
| `backend` | `fts5` | `fts5`, or `qmd` (hybrid with FTS5 fallback) |
| `memory_dir` | `wiki/memory` | The only folder *automatic* writes may touch |
| `untrusted_dirs` | `["raw"]` | Never indexed, recalled, readable or writable - at any depth |
| `exclude` | `["logs/**"]` | Never indexed (runtime output is not knowledge) |
| `prefetch_limit` | `4` | Excerpts injected per turn |
| `prefetch_max_chars` | `1400` | Cap on injected characters per turn |
| `auto_recall` | `true` | `false` = tools only |

Environment overrides: `HWIKI_PATH`, `HWIKI_BACKEND`, `HWIKI_MEMORY_DIR`,
`HWIKI_QMD_BINARY`, `HWIKI_QMD_MODE`. All options, qmd tuning and Docker setup:
[docs/configuration.md](docs/configuration.md).

## Privacy and security

- **No network access** with the default `fts5` backend. Your notes never leave
  the machine. The optional qmd backend runs local models.
- **Data locations:** your wiki folder (which you choose) plus
  `$HERMES_HOME/hwiki.json` and `$HERMES_HOME/hwiki-index.sqlite` (disposable,
  rebuilt on demand).
- Automatic writes are confined to `memory_dir`; deliberate edits are anchored,
  atomic, mode-preserving and hashed. Path traversal is rejected, the untrusted zone
  is unwritable, and search input is treated as data, never as query syntax.

Details: [docs/security.md](docs/security.md). Design rationale and benchmarks:
[docs/design.md](docs/design.md).

## Development

```bash
python3 tests/test_store_search.py   # store, chunking, search, trust boundary
python3 tests/test_provider.py       # full MemoryProvider contract
python3 tests/test_cli_load.py       # CLI loaded exactly as Hermes loads it
python3 -m pytest tests/             # naming, resolution (needs pytest + PyYAML)
hermes plugins validate .            # Hermes catalog admission checks
```

Contributions welcome; see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT