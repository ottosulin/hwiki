# Security model

hwiki is designed for wikis that hold sensitive material. Auto-injected recall goes
straight into the agent's context, which makes it the most valuable target for
prompt injection, so the design starts from that.

| Control | Implementation |
|---|---|
| **Untrusted-zone isolation** | Any directory named in `untrusted_dirs` (default `raw`), **at any depth**, is excluded from indexing, recall, direct reads *and* writes. Enforced in four independent places (see below). |
| **Two write classes** | Automatic writes (built-in mirroring, fact capture) are confined to `memory_dir`. Deliberate edits go through `wiki_memory_edit` and may touch curated pages; see "What an edit can and cannot do". |
| **Read-only background contexts** | When Hermes reports an `agent_context` of `cron`, `subagent` or `flush`, the write and edit tools are not offered, `wiki_memory_write`/`wiki_memory_edit` refuse, and built-in memory mirroring is suppressed. Recall stays on. |
| **Path-traversal defence** | Every path is resolved and checked for containment inside the wiki root; anything escaping it is rejected, before any temporary file exists. |
| **Secret guard** | Detectors for AWS and Scaleway keys, GitHub and Slack tokens, Google API keys, `sk-` style keys, PEM private keys, JWTs and inline `password=` values. Applied to `wiki_memory_write`, built-in memory mirroring, migration imports, **and the inserted text of every edit** (never the whole page, so a page that legitimately discusses key formats stays editable). |
| **Query-syntax safety** | Every search token is quoted, so FTS5 operators in user input are treated as data. Fuzz-tested. |
| **No network** | The default `fts5` backend makes no outbound calls. |
| **No transcript ingestion** | Conversations are never written automatically; only deliberate facts land in the wiki. |
| **Bounded recall** | `prefetch_max_chars` caps injected context, and Hermes hard-times-out prefetch. |
| **Concurrency** | One advisory lock per wiki root, held outside the tree, covering the whole read-modify-write cycle; it errors on timeout rather than degrading to unlocked. |
| **Change detection** | A SHA-256 over each page's raw bytes, so recall can never serve pre-edit text after a same-size change, a `git checkout`, or a two-way sync landing a page with an older mtime. |

## The untrusted zone

Third-party material (customer documents, vendor advisories, clipped web pages) is
where injected instructions live. Keep it in `raw/`:

1. The store never yields untrusted paths, so they never enter the index.
2. Page loading refuses them, so `wiki_memory_read` cannot open them.
3. Every qmd result is re-checked against the same rules. qmd indexes whatever
   directory it is given and has no per-query exclusion, so without this filter an
   untrusted page would come back in hybrid results. A regression test covers it.
4. The edit engine refuses to write one, **and** refuses a `move` whose source *or*
   destination is out of bounds — otherwise moving a page out of `raw/` would launder
   untrusted bytes into the auto-injected zone with no model in the loop.

To read a raw source deliberately, use the normal file tools. That is an explicit,
visible action rather than silent injection.

## What an edit can and cannot do

`wiki_memory_edit` is the deliberate path. It is not a jail — the agent already holds
`write_file` and `terminal` — and that is exactly why it exists: the alternative was
ad-hoc shell scripts with no lock, no atomic write, no secret scan and no mode
discipline. Its job is to be strictly safer than the script it replaces.

| Guard | Behaviour |
|---|---|
| Exact anchors | The anchor must match byte-for-byte and be unique. No fuzzy matching, no regex — a substitution would also eat `\1` and `&` in the replacement text. |
| Atomic write | Temp file in the same directory, mode applied before the rename, `os.replace`. A crash leaves the original untouched. |
| Mode preserved | The captured mode is restored exactly. Without an explicit `chmod`, `os.replace` silently drops a 0444 page to 0600. |
| Mode as the trigger | The write bit being off means Otto protected that page: inserts stay free, prose changes need `confirm: true`, and destructive ops need `confirm: true` plus `expect_sha256`. |
| Optimistic concurrency | `expect_sha256` (from a read) is required on `rewrite`/`move`/`delete`; a mismatch refuses with both hashes. This is the only guard that closes the read-modify-write race between two sessions, or between the agent and a Nextcloud edit. |
| Dry run | Every mutating op can return its diff and write nothing. |
| Preserved bytes | Line endings and a BOM survive; a non-UTF-8 page is refused rather than round-tripped into U+FFFD. |
| Root-file rules | `log.md` is newest-first, so `append` is refused and `insert_before` the newest heading is the path. Deleting or moving `index.md`/`SCHEMA.md`/`log.md` is refused. |

**Honest limit:** `confirm: true` is set by the model, so it guards slips, not
injection. The real injection boundary is `raw` being unreadable; the edit tool's
input is content the agent already chose to write. Do not read `confirm` as a security
control.

## Residual risk

Any page under the indexed globs is treated as trusted and may be injected. Do not
copy an untrusted document into the curated area. Put it in `raw/` and write a
summary into the wiki yourself: that summarising step is the sanitisation.

An edit is findable in `git diff` and in the tool result's own diff, but with every
commit authored "Otto Sulin" it is not distinguishable from his work by author alone.
Commit agent edits with a `wiki-edit` prefix so a review pass can filter for them.
