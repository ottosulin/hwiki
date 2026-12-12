"""Wiki memory provider — a markdown wiki as Hermes Agent long-term memory.

Replaces opaque database-backed memory with a human-readable, git-versionable
markdown wiki (Obsidian-compatible). The agent recalls from the wiki before
each turn and files durable facts into a dedicated memory zone.

Design commitments
------------------
1. **Two write classes.** *Automatic* writes (built-in memory mirroring, fact
   capture) land only under ``memory_dir``, so no background hook can mutate a
   hand-maintained page. *Deliberate* edits go through ``wiki_memory_edit``, an
   explicit tool call that carries a diff and may touch curated pages. The
   boundary that holds is the untrusted zone, which stays unreadable AND
   unwritable at any depth.
2. **Untrusted zones are never read.** ``untrusted_dirs`` (default ``raw/``)
   holds third-party source material and is excluded from indexing and recall,
   because auto-injected context is the highest-value prompt-injection target.
3. **Recall must be fast and must never block a turn.** Hermes hard-timeouts
   ``prefetch()`` at 8s; the default FTS5 backend answers in single-digit ms
   and all work happens behind a bounded lock.
4. **Degrade, never fail.** No qmd, no node, no PyYAML, no wiki directory —
   every one of those is a warning plus reduced function, never an exception.

Config lives in ``$HERMES_HOME/hwiki.json``; see README.md.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from agent.memory_provider import MemoryProvider
except Exception:  # pragma: no cover - offline testing without Hermes installed
    class MemoryProvider:  # type: ignore[no-redef]
        """Minimal shim so the module imports outside a Hermes checkout."""

try:
    from tools.registry import tool_error
except Exception:  # pragma: no cover
    def tool_error(message: str) -> str:  # type: ignore[misc]
        return json.dumps({"success": False, "error": message})

from .store import WikiStore, scan_for_secrets, slugify
from .store_edit import EditEngine, EditError
from .search import build_backend
from .config import (
    CONFIG_FILENAME,
    DEFAULTS,
    build_runtime,
    default_index_path,
    expand_path as _expand,
    load_config,
    resolve_hermes_home,
    save_config_file,
)

logger = logging.getLogger(__name__)

__all__ = [
    "WikiMemoryProvider", "register", "load_config", "build_runtime",
    "CONFIG_FILENAME", "DEFAULTS",
]


# ---------------------------------------------------------------------------
# Tool schemas  (bare OpenAI function shape — the manager wraps them)
# ---------------------------------------------------------------------------

WIKI_SEARCH_SCHEMA = {
    "name": "wiki_memory_search",
    "description": (
        "Search long-term memory: the markdown knowledge wiki. Use this BEFORE "
        "answering any question that durable notes may already cover (past "
        "decisions, people, systems, compliance posture, prior incidents, "
        "vendor choices, recurring answers).\n\n"
        "Returns ranked page excerpts with their wiki paths. Follow up with "
        "wiki_memory_read to load a full page when an excerpt looks relevant. "
        "Each result also lists that page's outbound [[wikilinks]] as "
        "follow-up hints — read a linked page when the excerpt is partial."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Natural-language question or keywords.",
            },
            "limit": {
                "type": "integer",
                "description": "Max results (default 6, max 20).",
            },
            "spine": {
                "type": "string",
                "description": "Optional frontmatter 'spine' filter (e.g. compliance, product).",
            },
        },
        "required": ["query"],
    },
}

WIKI_READ_SCHEMA = {
    "name": "wiki_memory_read",
    "description": (
        "Read a wiki page by path, slug, or [[wikilink]] name. Returns the page "
        "body, its frontmatter, outbound links, backlinks, and the sha256 of the "
        "file's exact bytes.\n\n"
        "The body is returned in FULL by default, with total_chars and truncated "
        "reported so nothing is clipped silently. Pass offset/limit to page "
        "through a very long page.\n\n"
        "The sha256 is what wiki_memory_edit expects as expect_sha256: pass the "
        "hash you just read so an edit cannot be applied to a page that changed "
        "underneath you."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "page": {
                "type": "string",
                "description": "Page path ('wiki/concepts/le-chonk.md'), slug ('le-chonk'), or wikilink target.",
            },
            "offset": {
                "type": "integer",
                "description": "Start the body at this character offset (default 0).",
            },
            "limit": {
                "type": "integer",
                "description": (
                    "Characters of body to return. Defaults to the whole page; the "
                    "per-call ceiling is 400000 and the result says so if it clips."
                ),
            },
        },
        "required": ["page"],
    },
}

WIKI_WRITE_SCHEMA = {
    "name": "wiki_memory_write",
    "description": (
        "File a durable fact into long-term memory. Writes a dated bullet into "
        "the wiki's memory zone (deduplicated, secret-scanned).\n\n"
        "This is the QUICK-CAPTURE path. To change an existing curated page - fix a "
        "figure, update a decision, edit index.md or log.md - use wiki_memory_edit "
        "instead.\n\n"
        "WRITE when: the user states a preference or correction, a decision is "
        "made with a rationale, you learn a stable fact about the environment, "
        "or an interpretation should be reused next time.\n"
        "DO NOT write: secrets, tokens, credentials, personal data, task "
        "progress, or anything stale within a week.\n\n"
        "Group related facts by passing the same 'page'."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "content": {
                "type": "string",
                "description": "The fact, as one self-contained declarative sentence.",
            },
            "page": {
                "type": "string",
                "description": "Memory page to append to (e.g. 'decisions', 'vendors'). Defaults to 'journal'.",
            },
            "topic": {
                "type": "string",
                "description": "Human-readable title used when the page is created.",
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional tags appended as #hashtags.",
            },
            "source": {
                "type": "string",
                "description": "Optional provenance (URL, ticket key, document id).",
            },
        },
        "required": ["content"],
    },
}

WIKI_STATUS_SCHEMA = {
    "name": "wiki_memory_status",
    "description": (
        "Inspect memory health: wiki root, active search backend, page/chunk "
        "counts, memory-zone pages, and knowledge-graph hygiene (dangling "
        "wikilinks, orphan pages). Use when asked what the agent remembers, "
        "or to debug recall."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "lint": {
                "type": "boolean",
                "description": "Include dangling-wikilink and orphan-page report.",
            },
        },
    },
}

WIKI_LIST_SCHEMA = {
    "name": "wiki_memory_list",
    "description": (
        "List wiki pages with their frontmatter fields, size and updated date. "
        "Use this instead of shelling out to find/grep when you need to know "
        "what pages exist, or which pages match a glob/spine/type/status."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "glob": {"type": "string", "description": "Path glob, e.g. 'entities/*.md'."},
            "spine": {"type": "string", "description": "Filter on the frontmatter spine."},
            "type": {"type": "string", "description": "Filter on the frontmatter type."},
            "status": {"type": "string", "description": "Filter on the frontmatter status."},
            "updated_since": {
                "type": "string",
                "description": "Only pages whose updated: is on/after this ISO date (YYYY-MM-DD).",
            },
            "limit": {"type": "integer", "description": "Max pages to return (default 100, max 500)."},
        },
    },
}

WIKI_EDIT_SCHEMA = {
    "name": "wiki_memory_edit",
    "description": (
        "Edit a CURATED wiki page. This is the deliberate-edit path: use it for "
        "any change to a page outside the memory zone instead of writing ad-hoc "
        "scripts. Use wiki_memory_write for filing quick facts into the memory "
        "zone; use this tool to edit entities, concepts, plans, index.md and "
        "log.md.\n\n"
        "The result carries a unified diff, line number, and sha256 before/after "
        "so you can verify what actually changed.\n\n"
        "RULES THE TOOL ENFORCES:\n"
        "- 'anchor' matches EXACTLY and must be unique. Not fuzzy, not regex. On "
        "zero hits it shows the closest lines; on several it lists every line, so "
        "extend the anchor rather than guessing.\n"
        "- Third-party source material (any 'raw' directory) is never writable, "
        "and neither is the logs/ output. Summarise it into a curated page.\n"
        "- A page whose write bit is off (mode 0444) is one Otto protected: "
        "inserts are fine, but changing prose needs confirm:true and destructive "
        "ops need confirm:true plus expect_sha256.\n"
        "- expect_sha256 (from wiki_memory_read) is required on rewrite/move/"
        "delete. It refuses if the page changed since you read it.\n"
        "- Every mutating op accepts dry_run:true, which returns the diff and "
        "writes nothing. Use it for anything larger than a one-line fix.\n"
        "- log.md is newest-first: insert BEFORE its newest '## [' heading; "
        "append is refused there.\n\n"
        "Ops: replace, insert_before, insert_after, append, set_section, "
        "set_frontmatter, create, rewrite, move, delete, batch."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "op": {
                "type": "string",
                "enum": ["replace", "insert_before", "insert_after", "append",
                         "set_section", "set_frontmatter", "create", "rewrite",
                         "move", "delete", "batch"],
            },
            "page": {
                "type": "string",
                "description": "Page path, slug or wikilink target (not needed for batch).",
            },
            "anchor": {
                "type": "string",
                "description": (
                    "For replace/insert_*: the exact text to locate. Must appear "
                    "exactly once unless occurrences is 'all'."
                ),
            },
            "text": {"type": "string", "description": "New text / block / full page content."},
            "heading": {
                "type": "string",
                "description": "For set_section: the exact H1-H3 heading (without leading #).",
            },
            "key": {"type": "string", "description": "For set_frontmatter: the frontmatter key."},
            "value": {"type": "string", "description": "For set_frontmatter: the value."},
            "to": {"type": "string", "description": "For move: the destination path."},
            "occurrences": {
                "type": "string",
                "enum": ["one", "all"],
                "description": "For replace: 'one' (default, requires a unique anchor) or 'all'.",
            },
            "frontmatter": {
                "type": "object",
                "description": "For create: frontmatter key/values (lists become block lists).",
            },
            "confirm": {
                "type": "boolean",
                "description": "Required for destructive or locked-page prose changes.",
            },
            "expect_sha256": {
                "type": "string",
                "description": "The sha256 you read. Required for rewrite/move/delete.",
            },
            "dry_run": {
                "type": "boolean",
                "description": "Return the diff and write nothing.",
            },
            "ops": {
                "type": "array",
                "items": {"type": "object"},
                "description": (
                    "For batch: a list of ops. Every op is validated before any is "
                    "applied, so a bad anchor means nothing is written."
                ),
            },
        },
        "required": ["op"],
    },
}


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------

class WikiMemoryProvider(MemoryProvider):
    """Markdown wiki as Hermes long-term memory."""

    def __init__(self, config: Optional[Dict[str, Any]] = None) -> None:
        self._config = config or load_config()
        self._store: Optional[WikiStore] = None
        self._backend = None
        self._session_id = ""
        self._hermes_home = str(self._config.get("_hermes_home") or "")
        self._lock = threading.RLock()
        self._last_index = 0.0
        self._pending: Dict[str, str] = {}      # session_id -> prefetched context
        self._writes_this_session = 0
        self._init_error = ""
        self._agent_context = "primary"
        self._read_only = False

    # -- identity ----------------------------------------------------------

    @property
    def name(self) -> str:
        return "hwiki"

    def is_available(self) -> bool:
        """True when a wiki root is configured and present. No network."""
        raw = str(self._config.get("wiki_path") or "")
        if not raw:
            return False
        home = self._hermes_home or os.environ.get("HERMES_HOME", "")
        return Path(_expand(raw, home)).is_dir()

    # -- lifecycle ---------------------------------------------------------

    def initialize(self, session_id: str, **kwargs) -> None:
        self._session_id = session_id
        home = kwargs.get("hermes_home") or self._hermes_home
        self._hermes_home = str(home or "")

        # Non-primary agent contexts (cron, subagent, flush) get READ-ONLY
        # memory. The ABC is explicit that letting them write corrupts the
        # store — a nightly cron would file its own system prompt as a
        # "durable fact" and quietly poison the wiki. Recall stays enabled so
        # scheduled jobs still benefit from what the primary agent learned.
        self._agent_context = str(kwargs.get("agent_context") or "primary")
        self._read_only = self._agent_context != "primary"
        if self._read_only:
            logger.info(
                "wiki memory: agent_context=%s — recall enabled, writes disabled",
                self._agent_context,
            )

        raw_path = _expand(str(self._config.get("wiki_path") or ""), self._hermes_home)
        if not raw_path:
            self._init_error = (
                "wiki_path is not set — run `hermes memory setup` or set "
                f"wiki_path in {Path(self._hermes_home) / CONFIG_FILENAME}"
            )
            logger.warning("wiki memory: %s", self._init_error)
            return

        root = Path(raw_path)
        if not root.is_dir():
            self._init_error = f"wiki root does not exist: {root}"
            logger.warning("wiki memory: %s", self._init_error)
            return

        self._store = WikiStore(
            root,
            include=self._config.get("include") or ["**/*.md"],
            exclude=self._config.get("exclude") or [],
            untrusted_dirs=self._config.get("untrusted_dirs") or [],
            memory_dir=str(self._config.get("memory_dir") or "wiki/memory"),
        )

        index_path = (_expand(str(self._config.get("index_path") or ""), self._hermes_home)
                      or default_index_path(self._hermes_home))

        self._backend = build_backend(
            self._store,
            backend=str(self._config.get("backend") or "fts5"),
            db_path=index_path,
            qmd_binary=str(self._config.get("qmd_binary") or "qmd"),
            qmd_collection=str(self._config.get("qmd_collection") or "hwiki"),
            qmd_mode=str(self._config.get("qmd_mode") or "search"),
            qmd_timeout=float(self._config.get("qmd_timeout_s") or 6.0),
            max_hits_per_page=int(self._config.get("max_hits_per_page") or 2),
            demote_paths=list(self._config.get("demote_paths") or []),
            fetch_multiplier=int(self._config.get("fetch_multiplier") or 4),
        )

        try:
            stats = self._backend.sync()
            self._last_index = time.time()
            logger.info(
                "wiki memory: indexed %s (backend=%s) %s",
                root, self._backend.name, stats,
            )
        except Exception as exc:
            self._init_error = f"initial index failed: {exc}"
            logger.warning("wiki memory: %s", self._init_error)

    def shutdown(self) -> None:
        with self._lock:
            backend = self._backend
            self._backend = None
        if backend is not None and hasattr(backend, "close"):
            try:
                backend.close()
            except Exception as exc:
                logger.debug("wiki memory: close failed: %s", exc)

    def on_session_switch(self, new_session_id: str, **kwargs) -> None:
        self._session_id = new_session_id
        if kwargs.get("reset"):
            self._writes_this_session = 0
        self._pending.pop(new_session_id, None)

    # The remaining ABC hooks are deliberate no-ops. They are declared
    # explicitly (rather than inherited) so the plugin behaves identically
    # when imported outside a Hermes checkout, where MemoryProvider is a shim.

    def on_turn_start(self, turn_number: int, message: str, **kwargs) -> None:
        """No per-turn bookkeeping needed — recall is index-driven."""

    def on_session_end(self, messages: List[Dict[str, Any]]) -> None:
        """No end-of-session extraction.

        Auto-summarising a transcript into the wiki would degrade it into a
        chat log. Durable facts are filed deliberately via wiki_memory_write.
        """

    def on_pre_compress(self, messages: List[Dict[str, Any]]) -> str:
        """Contribute nothing to the compression summary."""
        return ""

    def on_delegation(self, task: str, result: str, *, child_session_id: str = "",
                      **kwargs) -> None:
        """Subagent output is not auto-filed; the parent decides what matters."""

    def backup_paths(self) -> List[str]:
        """The wiki usually lives outside HERMES_HOME — declare it for backups."""
        raw = _expand(str(self._config.get("wiki_path") or ""), self._hermes_home)
        return [raw] if raw and Path(raw).is_dir() else []

    # -- indexing ----------------------------------------------------------

    def _maybe_reindex(self, *, force: bool = False) -> None:
        """Refresh the index at most once per ``reindex_interval_s``."""
        if self._backend is None:
            return
        interval = float(self._config.get("reindex_interval_s") or 60)
        if not force and (time.time() - self._last_index) < interval:
            return
        if not self._lock.acquire(blocking=False):
            return  # another thread is already syncing
        try:
            self._backend.sync(force=force)
            self._last_index = time.time()
        except Exception as exc:
            logger.debug("wiki memory: reindex failed: %s", exc)
        finally:
            self._lock.release()

    def _reindex_now(self) -> bool:
        """Synchronously reindex after a deliberate mutation. Returns success.

        ``_maybe_reindex(force=True)`` is a best-effort background refresh: it
        gives up silently when another thread holds the lock, which after a
        write leaves recall serving the PRE-write text for up to a full
        ``reindex_interval_s``. A mutation must not return "success" while the
        index still contradicts it, so this waits for the lock and reports
        whether the sync actually happened.

        Deadlock-free by construction: the only lock ordering in this module is
        provider lock -> backend lock, and nothing acquires them in reverse.
        """
        if self._backend is None:
            return False
        try:
            with self._lock:
                self._backend.sync()
                self._last_index = time.time()
            return True
        except Exception as exc:
            logger.warning("wiki memory: post-edit reindex failed: %s", exc)
            return False

    # -- system prompt -----------------------------------------------------

    def system_prompt_block(self) -> str:
        if self._init_error:
            return (
                "# Wiki Memory\n"
                f"INACTIVE — {self._init_error}\n"
                "Long-term recall is unavailable this session; say so rather than "
                "claiming you have no memory of a topic."
            )
        if self._backend is None or self._store is None:
            return ""
        try:
            counts = self._backend.count()
        except Exception:
            counts = {"pages": 0, "chunks": 0}
        memory_dir = self._store.memory_dir
        lines = [
            "# Wiki Memory",
            f"Long-term memory is a markdown wiki at `{self._store.root}` "
            f"({counts.get('pages', 0)} pages indexed, backend={self._backend.name}).",
            "- `wiki_memory_search` — search it BEFORE answering anything durable notes may cover.",
            "- `wiki_memory_read` — open a page in full (untruncated, with its sha256) and "
            "follow its [[wikilinks]].",
            "- `wiki_memory_list` — inventory pages by glob/spine/type/status, instead of "
            "shelling out to find/grep.",
            f"- `wiki_memory_write` — quick capture: file a durable fact as a dated bullet in "
            f"`{memory_dir}/`. Never secrets or task progress.",
            "- `wiki_memory_edit` — change an existing curated page (entities, concepts, plans, "
            "index.md, log.md). Use it for every such edit instead of writing ad-hoc scripts: "
            "exact anchors, atomic write, mode preserved, and it returns the diff. Read first "
            "and pass the sha256 as `expect_sha256`; `dry_run: true` previews.",
        ]
        if not self._read_only:
            lines.append(
                "Automatic writes stay in the memory zone; `wiki_memory_edit` is the "
                "deliberate path for curated pages. Never `chmod` a page by hand."
            )
        else:
            lines.append(
                f"Read-only context (`{self._agent_context}`): recall and list work, "
                "edits and writes are refused."
            )
        return "\n".join(lines)

    # -- recall ------------------------------------------------------------

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        if not self._config.get("auto_recall", True):
            return ""
        cached = self._pending.pop(session_id or self._session_id, "")
        if cached:
            return cached
        return self._recall(query)

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        """Warm the next turn's recall in the background."""
        if not self._config.get("auto_recall", True) or self._backend is None:
            return
        key = session_id or self._session_id

        def _run() -> None:
            try:
                self._maybe_reindex()
                result = self._recall(query)
                if result:
                    self._pending[key] = result
            except Exception as exc:
                logger.debug("wiki memory: queue_prefetch failed: %s", exc)

        threading.Thread(target=_run, daemon=True, name="wiki-memory-prefetch").start()

    def _recall(self, query: str) -> str:
        if self._backend is None:
            return ""
        query = (query or "").strip()
        if len(query) < int(self._config.get("min_query_chars") or 8):
            return ""
        self._maybe_reindex()
        try:
            hits = self._backend.search(
                query, limit=int(self._config.get("prefetch_limit") or 4)
            )
        except Exception as exc:
            logger.debug("wiki memory: recall failed: %s", exc)
            return ""
        if not hits:
            return ""

        budget = int(self._config.get("prefetch_max_chars") or 1400)
        lines = ["## Wiki Memory (recalled)"]
        used = 0
        for hit in hits:
            label = f"{hit.title or hit.path}"
            if hit.heading and hit.heading != hit.title:
                label += f" › {hit.heading}"
            snippet = hit.snippet[: max(0, budget - used)]
            if not snippet:
                break
            lines.append(f"- **{label}** (`{hit.path}`): {snippet}")
            used += len(snippet)
            if used >= budget:
                break
        lines.append("_Use wiki_memory_read for the full page before relying on an excerpt._")
        return "\n".join(lines)

    # -- writes ------------------------------------------------------------

    def sync_turn(self, user_content: str, assistant_content: str, *,
                  session_id: str = "", messages: Optional[List[Dict[str, Any]]] = None) -> None:
        """No automatic transcript ingestion.

        Conversation dumps would bury curated synthesis under noise and make
        the wiki unreadable to a human — the whole point of this backend. The
        agent files facts explicitly via ``wiki_memory_write``.
        """
        return

    def on_memory_write(self, action: str, target: str, content: str,
                        metadata: Optional[Dict[str, Any]] = None) -> None:
        """Mirror built-in MEMORY.md/USER.md additions into the wiki."""
        if action != "add" or not content:
            return
        if self._read_only:
            return  # cron/subagent builtin writes must not reach the wiki
        if not self._config.get("mirror_builtin_memory", True):
            return
        if self._store is None:
            return
        if scan_for_secrets(content):
            logger.warning("wiki memory: skipped mirroring a secret-shaped builtin entry")
            return
        # This signature declares `metadata`, so MemoryManager's
        # _provider_memory_write_metadata_mode() resolves to "keyword" mode and
        # passes provenance (write_origin, session_id, platform, tool_name...).
        origin = ""
        if metadata:
            origin = str(metadata.get("write_origin") or metadata.get("platform") or "")
        try:
            self._store.append_note(
                content,
                page=str(self._config.get("mirror_page") or "builtin-mirror"),
                topic="Built-in memory mirror",
                source=f"builtin:{target}" + (f" via {origin}" if origin else ""),
            )
        except Exception as exc:
            logger.debug("wiki memory: mirror failed: %s", exc)

    # -- tools -------------------------------------------------------------

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        schemas = [WIKI_SEARCH_SCHEMA, WIKI_READ_SCHEMA, WIKI_LIST_SCHEMA,
                   WIKI_WRITE_SCHEMA, WIKI_EDIT_SCHEMA, WIKI_STATUS_SCHEMA]
        if self._read_only:
            # Don't advertise a tool we will refuse — a cron/subagent run
            # shouldn't waste turns discovering the write path is closed.
            write_tools = {id(WIKI_WRITE_SCHEMA), id(WIKI_EDIT_SCHEMA)}
            schemas = [s for s in schemas if id(s) not in write_tools]
        return schemas

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        if self._store is None or self._backend is None:
            return tool_error(
                self._init_error or "wiki memory is not initialized (no wiki_path configured)"
            )
        try:
            if tool_name == "wiki_memory_search":
                return self._tool_search(args)
            if tool_name == "wiki_memory_read":
                return self._tool_read(args)
            if tool_name == "wiki_memory_list":
                return self._tool_list(args)
            if tool_name == "wiki_memory_write":
                return self._tool_write(args)
            if tool_name == "wiki_memory_edit":
                return self._tool_edit(args)
            if tool_name == "wiki_memory_status":
                return self._tool_status(args)
        except KeyError as exc:
            return tool_error(f"missing required argument: {exc}")
        except EditError as exc:
            # A refusal is the tool working correctly (bad anchor, locked page,
            # stale hash). Log it at debug, not with a traceback: a handled
            # refusal answering a tool call is not an incident.
            logger.debug("wiki memory: %s refused: %s", tool_name, exc)
            return tool_error(str(exc))
        except ValueError as exc:
            return tool_error(str(exc))
        except Exception as exc:
            logger.exception("wiki memory: tool %s failed", tool_name)
            return tool_error(f"{tool_name} failed: {exc}")
        return tool_error(f"unknown tool: {tool_name}")

    def _tool_search(self, args: Dict[str, Any]) -> str:
        query = str(args.get("query") or "").strip()
        if not query:
            return tool_error("query is required")
        limit = max(1, min(int(args.get("limit") or 6), 20))
        self._maybe_reindex()
        hits = self._backend.search(query, limit=limit, spine=str(args.get("spine") or ""))
        return json.dumps({
            "success": True,
            "query": query,
            "backend": self._backend.name,
            "count": len(hits),
            "results": [hit.to_dict() for hit in hits],
            "hint": "Call wiki_memory_read for the full page before relying on a snippet.",
        }, ensure_ascii=False)

    def _tool_read(self, args: Dict[str, Any]) -> str:
        reference = str(args.get("page") or "").strip()
        if not reference:
            return tool_error("page is required")
        page = self._store.resolve_page(reference)
        if page is None:
            return tool_error(f"page not found: {reference}")
        body = page.body
        total = len(body)
        offset = max(0, int(args.get("offset") or 0))
        try:
            asked = int(args.get("limit")) if args.get("limit") is not None else None
        except (TypeError, ValueError):
            asked = None
        # Untruncated by default. The ceiling exists so a rogue or binary-ish file
        # cannot flood a turn, not to clip normal work; 400000 chars is more than
        # twice the largest page in the corpus. Any clipping is stated outright.
        ceiling = 400_000
        limit = ceiling if asked is None else max(1, min(asked, ceiling))
        chunk = body[offset:offset + limit]
        truncated = (offset + len(chunk)) < total
        payload: Dict[str, Any] = {
            "success": True,
            "path": page.path,
            "title": page.title,
            "sha256": page.sha256,
            "frontmatter": {k: v for k, v in page.frontmatter.items()},
            "links": page.links(),
            "backlinks": sorted(set(self._store.link_graph()[1].get(page.slug, []))),
            "total_chars": total,
            "offset": offset,
            "returned_chars": len(chunk),
            "truncated": truncated,
            "content": chunk,
        }
        if truncated:
            payload["next_offset"] = offset + len(chunk)
        if len(chunk) > 60_000:
            payload["note"] = (
                f"This page is {total:,} characters and returns "
                f"{len(chunk):,} of them. Pass offset/limit if you only need a part."
            )
        return json.dumps(payload, ensure_ascii=False, default=str)

    def _tool_list(self, args: Dict[str, Any]) -> str:
        glob = str(args.get("glob") or "").strip()
        spine = str(args.get("spine") or "").strip().lower()
        dtype = str(args.get("type") or "").strip().lower()
        status = str(args.get("status") or "").strip().lower()
        since = str(args.get("updated_since") or "").strip()
        limit = max(1, min(int(args.get("limit") or 100), 500))

        rows: List[Dict[str, Any]] = []
        for page in self._store.iter_pages():
            if glob and not fnmatch.fnmatch(page.path, glob):
                continue
            if spine and str(page.spine or "").lower() != spine:
                continue
            if dtype and str(page.doctype or "").lower() != dtype:
                continue
            if status and str(page.status or "").lower() != status:
                continue
            if since and str(page.updated or "") < since:
                continue
            rows.append({
                "path": page.path,
                "title": page.title,
                "size": page.size,
                "updated": page.updated,
                "type": page.doctype,
                "status": page.status,
                "spine": page.spine,
            })
        rows.sort(key=lambda r: r["path"])
        matched = len(rows)
        return json.dumps({
            "success": True,
            "count": matched,
            "returned": min(matched, limit),
            "truncated": matched > limit,
            "pages": rows[:limit],
        }, ensure_ascii=False, default=str)

    def _tool_edit(self, args: Dict[str, Any]) -> str:
        if self._read_only:
            return tool_error(
                f"wiki memory is read-only in agent_context='{self._agent_context}'. "
                "Only the primary agent may edit pages."
            )
        op = str(args.get("op") or "").strip()
        if not op:
            return tool_error("op is required")
        engine = EditEngine(self._store)

        common = {
            "dry_run": bool(args.get("dry_run")),
            "expect_sha256": args.get("expect_sha256"),
        }
        if op == "replace":
            result = engine.replace(
                str(args.get("page") or ""), str(args.get("anchor") or ""),
                str(args.get("text") or ""),
                occurrences=str(args.get("occurrences") or "one"),
                confirm=bool(args.get("confirm")), **common)
        elif op in ("insert_before", "insert_after"):
            result = engine.insert_at(
                str(args.get("page") or ""), str(args.get("anchor") or ""),
                str(args.get("text") or ""), before=(op == "insert_before"), **common)
        elif op == "append":
            result = engine.append(str(args.get("page") or ""), str(args.get("text") or ""),
                                   dry_run=bool(args.get("dry_run")))
        elif op == "set_section":
            result = engine.set_section(
                str(args.get("page") or ""), str(args.get("heading") or ""),
                str(args.get("text") or ""), **common)
        elif op == "set_frontmatter":
            result = engine.set_frontmatter(
                str(args.get("page") or ""), str(args.get("key") or ""),
                str(args.get("value") or ""), confirm=bool(args.get("confirm")), **common)
        elif op == "create":
            result = engine.create(
                str(args.get("page") or ""), str(args.get("text") or ""),
                frontmatter=args.get("frontmatter") or None,
                dry_run=bool(args.get("dry_run")))
        elif op == "rewrite":
            result = engine.rewrite(
                str(args.get("page") or ""), str(args.get("text") or ""), **common)
        elif op == "move":
            result = engine.move(
                str(args.get("page") or ""), str(args.get("to") or ""),
                confirm=bool(args.get("confirm")), **common)
        elif op == "delete":
            result = engine.delete(
                str(args.get("page") or ""), confirm=bool(args.get("confirm")), **common)
        elif op == "batch":
            results = engine.batch(args.get("ops") or [], dry_run=bool(args.get("dry_run")))
            ok = all(r.get("success") is not False for r in results)
            indexed = self._reindex_now() if ok and not args.get("dry_run") else False
            return json.dumps({
                "success": ok,
                "op": "batch",
                "applied": len(results) if ok else 0,
                "results": results,
                "indexed": indexed,
            }, ensure_ascii=False, default=str)
        else:
            return tool_error(
                f"unknown op: {op!r}. Use one of: replace, insert_before, insert_after, "
                "append, set_section, set_frontmatter, create, rewrite, move, delete, batch."
            )

        payload = result.to_dict()
        # Only a real (non-dry) change needs the index to catch up.
        payload["indexed"] = self._reindex_now() if (result.changed and not result.dry_run) else False
        if not result.changed and not result.dry_run:
            payload["note"] = "The page already had that content; nothing was written."
        return json.dumps(payload, ensure_ascii=False, default=str)

    def _tool_write(self, args: Dict[str, Any]) -> str:
        if self._read_only:
            return tool_error(
                f"wiki memory is read-only in agent_context='{self._agent_context}'. "
                "Only the primary agent may write durable facts."
            )
        content = str(args.get("content") or "").strip()
        if not content:
            return tool_error("content is required")
        tags = args.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        result = self._store.append_note(
            content,
            topic=str(args.get("topic") or ""),
            page=str(args.get("page") or ""),
            tags=list(tags),
            source=str(args.get("source") or ""),
            today=date.today().isoformat(),
        )
        self._writes_this_session += 1
        indexed = self._reindex_now()
        return json.dumps({
            "success": True,
            "path": result["path"],
            "created_page": result["created"],
            "duplicate": result["duplicate"],
            "indexed": indexed,
            "note": ("An equivalent fact was already recorded; nothing appended."
                     if result["duplicate"] else "Fact filed to long-term memory."),
        }, ensure_ascii=False)

    def _tool_status(self, args: Dict[str, Any]) -> str:
        self._maybe_reindex()
        counts = self._backend.count() if hasattr(self._backend, "count") else {}
        memory_root = self._store.memory_root()
        memory_pages = (
            sorted(p.name for p in memory_root.glob("*.md")) if memory_root.is_dir() else []
        )
        payload: Dict[str, Any] = {
            "success": True,
            "wiki_root": str(self._store.root),
            "backend": self._backend.name,
            "indexed": counts,
            "memory_dir": self._store.memory_dir,
            "memory_pages": memory_pages,
            "untrusted_dirs_excluded": list(self._store.untrusted_dirs),
            "writes_this_session": self._writes_this_session,
        }
        if args.get("lint"):
            dangling = self._store.dangling_links()
            _out, backlinks = self._store.link_graph()
            orphans = sorted(
                page.slug for page in self._store.iter_pages()
                if not backlinks.get(page.slug) and page.slug != "index"
            )
            payload["lint"] = {
                "dangling_links": dangling,
                "orphan_pages": orphans[:50],
                "orphan_count": len(orphans),
            }
        return json.dumps(payload, ensure_ascii=False)

    # -- setup -------------------------------------------------------------

    def get_config_schema(self) -> List[Dict[str, Any]]:
        """Minimal wizard: only what the user must decide."""
        return [
            {
                "key": "wiki_path",
                "description": "Absolute path to your markdown wiki root",
                "required": True,
                "default": str(Path.home() / "wiki"),
            },
            {
                "key": "backend",
                "description": "Search backend (fts5 = stdlib, fast; qmd = hybrid semantic, needs qmd CLI)",
                "default": "fts5",
                "choices": ["fts5", "qmd"],
            },
            {
                "key": "memory_dir",
                "description": "Wiki-relative folder the agent may write to",
                "default": "wiki/memory",
            },
        ]

    def save_config(self, values: Dict[str, Any], hermes_home: str) -> None:
        path = save_config_file(values, hermes_home)
        print(f"\n  hwiki config written to {path}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def register(ctx) -> None:
    """Called by the Hermes memory plugin discovery system."""
    ctx.register_memory_provider(WikiMemoryProvider(config=load_config()))