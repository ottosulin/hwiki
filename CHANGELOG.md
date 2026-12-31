# Changelog

## Unreleased

### Added

- **`hygiene.py`** — the lint rules as a host-independent findings model
  (`{"rule_id", "severity", "path", "description", ...}`): `lint/dangling-link`,
  `lint/slug-collision`, `lint/frontmatter-yaml`, `lint/frontmatter-required`,
  `lint/overdue`, `lint/title-collision`, `lint/orphan`.
- Optional `lint_required_fields`, `lint_status_values` and `lint_orphan_exclude`
  config keys; defaults reproduce the documented rules.

### Changed

- **`hermes hwiki lint` renders findings from `hygiene.py`** instead of counting
  inline: one block of at most two lines per rule, with stable rule IDs and
  severities. Orphan candidates are curated, indexed pages only — the memory
  zone, `untrusted_dirs`, excluded paths and depth-0 root files are never counted.
  Overdue reviews are computed from `last_verified + review_interval_days` and
  reported, never enforced.

## 1.1.0 — 2026-12-12

The agent can now edit curated pages through the provider, and the index stopped
lying about what it contains.

### Added

- **`wiki_memory_edit`** — one tool, an op enum: `replace`, `insert_before`,
  `insert_after`, `append`, `set_section`, `set_frontmatter`, `create`, `rewrite`,
  `move`, `delete`, `batch`. Any curated page, `raw/` excluded. Returns a unified
  diff, the affected line, sha256 before/after and whether the index refreshed.
  Not advertised and refused in `cron`/`subagent`/`flush` contexts.
- **`wiki_memory_list`** — page inventory with `glob` / `spine` / `type` / `status` /
  `updated_since` filters, so "which pages are X" stops being a `find` shell-out.
- **`dry_run`** on every mutating op: returns the diff and writes nothing.

### Changed

- **`wiki_memory_read` returns the whole page.** The old 8,000-character default
  silently clipped 23 of 63 pages, which is what made a read-then-rewrite loop drop
  the tail of a page. Now `total_chars`, `offset`, `returned_chars`, `truncated` and
  `next_offset` are always reported; the per-call ceiling is 400,000 characters and
  says so when it clips. Also returns the `sha256` that edits consume.
- **Change detection is SHA-256 over raw bytes**, not `(mtime, size)`. A measured
  180 of 299 same-size writes were indistinguishable by mtime, so recall could serve
  pre-edit text after a `git checkout` or a two-way sync landing an older mtime.
  One hash now serves both indexing and the edit guard (`expect_sha256`).

### Fixed

- **The untrusted zone was open at depth.** `untrusted_dirs` was matched as a
  root-level prefix, so `assets/resume/raw/` was indexed and injected — six pages of
  exactly the third-party material the boundary exists to keep out. Now matched per
  path segment, and enforced across index, read, search results and writes. A `move`
  is refused when *either* endpoint is out of bounds, so a page cannot be laundered
  out of `raw/`.
- **`logs/` is excluded by default.** The dreaming pass's dated reports are runtime
  output, not knowledge, and they competed for recall slots.
- **`_maybe_reindex(force=True)` was a no-op.** It bypassed the throttle but called
  `sync()` with no argument, so a forced reindex did nothing. Replaced with a
  blocking reindex that reports `indexed: true|false` instead of dropping failures.
- **Path references without `.md` failed to resolve** (`entities/active-projects`),
  while the same page worked as a slug. A slash means it is a path.

### Documentation

The README, `docs/design.md`, `docs/security.md`, `docs/configuration.md` and
`CONTRIBUTING.md` previously claimed the curated wiki was read-only to the agent.
It was not, and a claim the code does not enforce is worse than no claim: the edit
happened anyway, through ad-hoc `chmod` scripts with no lock, no atomic write, no
secret scan and no mode discipline. Those documents now describe the two write
classes that actually exist, and `docs/security.md` carries a table of exactly what
an edit can and cannot do — including that `confirm: true` guards slips, not
injection, and should not be read as a security control.

### Verification

294 assertions across four suites (`test_store_search` 56, `test_provider` 126,
`test_cli_load` 38, `test_store_edit` 74), zero failures. The edit engine's 74
assertions are adversarial: a cross-process lost update, an interrupted write,
duplicate and missing anchors, traversal, the nested `raw/` zone, CRLF and BOM
preservation, regex metacharacters in replacement text, and batch all-or-nothing.

Bench on a refreshed frozen set: overall 22/25 (88%), recall 17/20 (85%),
abstention 5/5, recall+hint 20/20 — matching the pre-regression baseline.
