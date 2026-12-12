"""Deliberate page edits for the wiki memory provider.

Automatic writes (builtin-memory mirroring, quick fact capture) belong in
``WikiStore.append_note`` and stay confined to ``memory_dir``. This module is
the *other* write class: an explicit tool call, visible in the transcript, that
may touch any curated page.

Why this exists
---------------
The provider used to declare the curated wiki read-only to the agent, and the
agent drove around that rule with ad-hoc ``terminal`` Python: ``chmod 644``,
an anchored ``str.replace``, a bare ``write_text``, ``chmod`` back. That detour
had no lock, no atomic write, no secret scan and no mode discipline, and it
lost file permissions in several documented incidents. This module replaces the
improvisation with one implementation that is strictly safer than the script it
replaces.

What is NOT negotiable
----------------------
* ``raw`` at ANY depth stays unwritable, as well as unreadable. It is the
  untrusted-ingest zone, and ``move`` is the one route that could launder
  untrusted bytes into the trusted zone with no model in the loop, so a move is
  refused when either endpoint is out of bounds.
* Only the primary agent edits. Cron, subagent and flush contexts are refused
  upstream in the provider, and again here if someone calls in directly.
* Anchors match EXACTLY, and must be unique. No fuzzy matching, no regular
  expressions: a substitution treats the replacement as a template and eats
  ``\\1`` and ``&``, and a fuzzy match silently rewrites the wrong paragraph.

Deliberate non-features: a YAML load/dump round-trip (it discards hand-written
frontmatter), prose normalisation (it flattens tables and mangles dashes), and
an automatic ``log.md`` entry (a second unbounded log that hides who decided
what).

Pure stdlib.
"""

from __future__ import annotations

import difflib
import fcntl
import functools
import hashlib
import os
import re
import stat
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .store import (
    WikiStore,
    _FRONTMATTER_RE,
    _HEADING_RE,
    scan_for_secrets,
    slugify,
)

# Pages whose identity is structural: deleting or moving one breaks navigation
# for every other page, and there is no replacement page to point at.
PROTECTED_PAGES: Tuple[str, ...] = ("index.md", "SCHEMA.md", "log.md")

# ``log.md`` is newest-first (its recent entries sit directly under the preamble),
# so an append files a fresh entry under months-old history.
NEWEST_FIRST_PAGES: Tuple[str, ...] = ("log.md",)

# A diff is returned with every edit as the verification step. It is capped so a
# whole-page rewrite cannot flood a turn; the cap is always reported.
DIFF_CAP = 4000
# Widest page this module will read or write. The largest page in the corpus is
# 178 KB; the ceiling exists so a rogue or binary-ish file cannot exhaust memory,
# not to truncate normal work.
MAX_PAGE_BYTES = 8 * 1024 * 1024
LOCK_TIMEOUT = 5.0
TMP_PREFIX = "~hwiki-"


class EditError(Exception):
    """A refusal the caller can act on. Message is written for the model."""


class _LockState(threading.local):
    """Per-thread nesting depth per lock file, so a lock can be reentrant."""

    def __init__(self) -> None:
        self.depth: Dict[str, int] = {}


_lock_state = _LockState()


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------

@dataclass
class EditResult:
    """What actually happened, in bytes the caller can check."""

    path: str
    op: str
    changed: bool = True
    sha256_before: str = ""
    sha256_after: str = ""
    bytes_before: int = 0
    bytes_after: int = 0
    mode_before: str = ""
    mode_after: str = ""
    line: Optional[int] = None
    diff: str = ""
    diff_truncated: bool = False
    updated_bumped: bool = False
    dry_run: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "success": True,
            "path": self.path,
            "op": self.op,
            "changed": self.changed,
            "sha256_before": self.sha256_before,
            "sha256_after": self.sha256_after,
            "bytes_before": self.bytes_before,
            "bytes_after": self.bytes_after,
            "mode_before": self.mode_before,
            "mode_after": self.mode_after,
            "diff_truncated": self.diff_truncated,
            "updated_bumped": self.updated_bumped,
            "dry_run": self.dry_run,
        }
        if self.line is not None:
            out["line"] = self.line
        if self.diff:
            out["diff"] = self.diff
        out.update(self.extra)
        return out


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------

class _GlobalLock:
    """One advisory lock per wiki root, held OUTSIDE the wiki tree.

    Nine Hermes profiles share one wiki with separate ``HERMES_HOME``
    directories, so a lock keyed on the profile cannot serialise them. The lock
    file also cannot live inside the wiki: ``nextcloudcmd`` syncs the tree every
    15 minutes and its exclude list has no lock pattern, so an orphaned lock
    file would be uploaded, and a killed call would leave it in ``git status``.

    The file is never removed. ``WikiStore._FileLock`` unlinks on exit, which is
    a genuine mutual-exclusion bug: a waiter holding the old inode and a
    newcomer creating a fresh one both believe they hold the lock.

    Reentrant WITHIN a thread (a nesting depth per lock path), because one
    operation legitimately nests: `batch` holds the lock for its whole apply
    phase while calling the same ops a single call would. ``fcntl.flock`` is
    held per open file description, so a second ``open()`` in the same process
    would deadlock against itself; the depth counter is what prevents that.
    """

    def __init__(self, wiki_root: Path, timeout: float = LOCK_TIMEOUT) -> None:
        self.timeout = timeout
        base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
        key = hashlib.sha1(str(Path(wiki_root).resolve()).encode()).hexdigest()[:16]
        self.path = base / "hwiki" / "locks" / f"{key}.lock"
        self._handle = None
        self._nested = False

    def __enter__(self) -> "_GlobalLock":
        depth = getattr(_lock_state, "depth", None)
        if depth is None:
            depth = _lock_state.depth = {}
        key = str(self.path)
        if depth.get(key):
            depth[key] += 1
            self._nested = True
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "a+")
        deadline = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                depth[key] = 1
                return self
            except OSError:
                if time.time() >= deadline:
                    self._handle.close()
                    self._handle = None
                    # Deliberately an error, not a silent degrade to unlocked:
                    # an unserialised edit is how two writers clobber a page.
                    raise EditError(
                        f"another edit is in progress (waited {self.timeout:.0f}s). "
                        "Nothing was written; retry when it finishes."
                    )
                time.sleep(0.05)

    def __exit__(self, *exc) -> None:
        if self._nested:
            key = str(self.path)
            depth = getattr(_lock_state, "depth", {})
            if depth.get(key):
                depth[key] -= 1
            return
        if self._handle is None:
            return
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            depth = getattr(_lock_state, "depth", {})
            depth.pop(str(self.path), None)
            try:
                self._handle.close()
            except Exception:
                pass
            self._handle = None


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mode_str(mode: int) -> str:
    return f"{stat.S_IMODE(mode):04o}"


def _locked(mode: int) -> bool:
    """True when the owner-write bit is clear — the wiki's accidental-edit guard."""
    return not (stat.S_IMODE(mode) & stat.S_IWUSR)


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _fmt_mode(mode: int) -> str:
    return f"{stat.S_IMODE(mode):04o}"


def _unified_diff(old: str, new: str, path: str) -> Tuple[str, bool]:
    diff = "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=3,
        )
    )
    if len(diff) <= DIFF_CAP:
        return diff, False
    head = diff[: DIFF_CAP]
    return head + f"\n[diff truncated: {len(diff) - DIFF_CAP} more characters]\n", True


def _closest_lines(text: str, anchor: str, limit: int = 3) -> str:
    """A short 'did you mean' hint: lines sharing the most words with the anchor."""
    words = {w for w in re.findall(r"\w+", anchor.lower()) if len(w) > 3}
    if not words:
        return ""
    scored: List[Tuple[int, int, str]] = []
    for idx, line in enumerate(text.splitlines(), 1):
        low = line.lower()
        score = sum(1 for w in words if w in low)
        if score:
            scored.append((score, idx, line.strip()[:120]))
    scored.sort(reverse=True)
    if not scored:
        return ""
    return "\n".join(f"  line {i}: {ln}" for _, i, ln in scored[:limit])


def _fenced_line_numbers(lines: Sequence[str]) -> set:
    """1-based line numbers inside Fenced code blocks (or their fences)."""
    inside: set = set()
    open_fence = False
    for idx, line in enumerate(lines, 1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            inside.add(idx)
            open_fence = not open_fence
            continue
        if open_fence:
            inside.add(idx)
    return inside


def _normalise_eol(text: str) -> str:
    """Normalise for editing; the original convention is restored on write."""
    return text.replace("\r\n", "\n")


def _detect_eol(raw: bytes) -> str:
    """Return the file's line ending, ``\\r\\n`` only if it is exclusively CRLF.

    A mixed file is treated as LF: guessing a convention for it would rewrite
    half its lines, which is a bigger diff than leaving it alone.
    """
    if b"\r\n" not in raw:
        return "\n"
    lone_lf = raw.count(b"\n") - raw.count(b"\r\n")
    return "\r\n" if lone_lf == 0 else "\n"


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

def _locked_op(fn):
    """Hold the wiki lock across a whole read-modify-write cycle.

    Locking only the write is not enough: two processes both read the original
    bytes, both compute a new version, and the second rename silently discards
    the first change. The lock is reentrant per thread, so an op may still nest
    (``batch`` holds it while calling these same methods).
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with _GlobalLock(self.root):
            return fn(self, *args, **kwargs)
    return wrapper


class EditEngine:
    """Byte-faithful, mode-preserving, locked edits over one wiki root."""

    def __init__(self, store: WikiStore) -> None:
        self.store = store
        self.root = store.root

    # -- page resolution and policy ---------------------------------------

    def resolve(self, reference: str) -> str:
        """Resolve a slug, wikilink target or relative path to a canonical relpath."""
        reference = (reference or "").strip().strip("[]")
        if not reference:
            raise EditError("page is required")
        page = self.store.resolve_page(reference)
        if page is not None:
            return page.path
        # Not an existing page: accept it as a new path (needed by ``create``).
        return self.resolve_new_path(reference)

    def resolve_new_path(self, reference: str) -> str:
        """Resolve a reference that MUST NOT go through page/slug matching.

        Used for ``create`` and for the destination of ``move``. Slug resolution
        is wrong for both: a move destination is a path decision, and letting it
        match an existing page by slug silently turns "move this there" into
        "move this onto itself".
        """
        reference = (reference or "").strip().strip("[]")
        if not reference:
            raise EditError("path is required")
        # Strip the leading slash FIRST: joining an absolute path with the root
        # replaces the root rather than appending to it, and that is how a
        # "/etc/passwd" request ends up looking like a valid relative path
        # instead of a refusal.
        rel = reference.lstrip("/")
        if not rel.endswith(".md"):
            rel += ".md"
        if any(part == ".." for part in rel.split("/")):
            raise EditError(
                f"path escapes the wiki root: {reference!r}. Use a path relative to the wiki root."
            )
        try:
            candidate = self.store.abspath(rel)
        except ValueError:
            raise EditError(
                f"path escapes the wiki root: {reference!r}. Use a path relative to the wiki root."
            )
        return self._rel(candidate)

    def _rel(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            raise EditError(f"path is outside the wiki root: {path}")

    def _check_writable(self, rel: str) -> Path:
        """Path policy. Runs BEFORE any temp file exists."""
        if any(part in self.store.untrusted_dirs for part in rel.split("/")):
            raise EditError(
                f"{rel} is inside an untrusted zone ({'/'.join(self.store.untrusted_dirs)}). "
                "Third-party source material is never writable through memory tools - "
                "summary pages in the curated wiki are how it enters."
            )
        if self.store._excluded(rel):
            raise EditError(
                f"{rel} is excluded from the index (patterns: {', '.join(self.store.exclude[:4])}), "
                "so editing it would not be recalled. Runtime output is not a curated page."
            )
        if not rel.endswith(".md"):
            raise EditError(f"only markdown pages are editable: {rel}")
        path = self.store.abspath(rel)
        if path.is_symlink():
            target = path.resolve()
            if self.root not in target.parents and target != self.root:
                raise EditError(f"{rel} is a symlink escaping the wiki root")
        return path

    def _read_bytes(self, path: Path, rel: str) -> bytes:
        if not path.is_file():
            raise EditError(f"page not found: {rel}")
        size = path.stat().st_size
        if size > MAX_PAGE_BYTES:
            raise EditError(
                f"{rel} is {size:,} bytes, above the {MAX_PAGE_BYTES:,}-byte edit ceiling. "
                "Refusing rather than risk a partial write."
            )
        data = path.read_bytes()
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            # Decoding with errors="replace" and writing back is how a latin-1
            # paste becomes permanent U+FFFD damage.
            raise EditError(
                f"{rel} is not valid UTF-8 (byte offset {exc.start}). Refusing to edit it: "
                "a round-trip through a lossy decoder would corrupt the bytes permanently."
            )
        return data

    def _atomic_write(self, path: Path, data: bytes, mode: int) -> None:
        """Same-directory temp, mode set at creation, atomic rename.

        The temp name starts with ``~`` and ends in ``.tmp``: already excluded by
        the Nextcloud sync list, and it does not match ``**/*.md``, so a
        half-written file is never indexed or uploaded. The mode is applied to
        the TEMP file before the rename, because ``os.replace`` keeps the temp
        file's mode - a 0444 page would otherwise silently become 0600.
        """
        fd, tmp_path = tempfile.mkstemp(
            dir=str(path.parent), prefix=f"{TMP_PREFIX}{path.stem}.", suffix=".tmp"
        )
        try:
            os.fchmod(fd, stat.S_IMODE(mode))
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        finally:
            # mkstemp created it 0600; if the rename succeeded it no longer exists.
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    # -- frontmatter -------------------------------------------------------

    @staticmethod
    def _bump_updated(text: str, stamp: str) -> Tuple[str, bool]:
        """Set ``updated:`` inside an existing frontmatter block. Never invents one."""
        match = _FRONTMATTER_RE.match(text)
        if not match:
            return text, False
        head = match.group(0)
        body = text[match.end():]
        if re.search(r"^updated:.*$", head, re.MULTILINE):
            new_head = re.sub(
                r"^updated:.*$", f"updated: {stamp}", head, count=1, flags=re.MULTILINE
            )
        else:
            if not head.rstrip().endswith("---"):
                return text, False
            closing = head.rstrip()
            insert_at = closing.rfind("---")
            new_head = closing[:insert_at] + f"updated: {stamp}\n" + closing[insert_at:]
        return new_head + body, new_head != head

    @staticmethod
    def _set_frontmatter_key(text: str, key: str, value: str) -> Tuple[str, bool]:
        match = _FRONTMATTER_RE.match(text)
        if not match:
            raise EditError(
                "this page has no frontmatter block, so a key cannot be set. "
                "Use create with frontmatter, or insert_before the first heading."
            )
        head = match.group(0)
        body = text[match.end():]
        value = value.strip()
        pattern = re.compile(rf"^{re.escape(key)}:.*$", re.MULTILINE)
        existing = pattern.search(head)
        if existing:
            # Refuse to flatten a block list into a scalar: it would leave the
            # '- item' lines orphaned and the YAML invalid.
            after = head[existing.end():]
            nxt = re.search(r"^[A-Za-z_][\w-]*:", after, re.MULTILINE)
            region = after[: nxt.start()] if nxt else after
            if re.search(r"^\s*-\s+", region, re.MULTILINE):
                raise EditError(
                    f"frontmatter key {key!r} is a block list; setting it to a scalar would "
                    "orphan its '- item' lines and make the frontmatter invalid. "
                    "Edit the list with replace instead."
                )
            new_head = pattern.sub(f"{key}: {value}", head, count=1)
        else:
            closing = head.rstrip()
            insert_at = closing.rfind("---")
            new_head = closing[:insert_at] + f"{key}: {value}\n" + closing[insert_at:]
        return new_head + body, new_head != head

    # -- op policy ---------------------------------------------------------

    def _assert_confirm(self, confirm: Any, what: str) -> None:
        if confirm is not True:
            raise EditError(
                f"{what} is irreversible through this tool and requires confirm: true. "
                "Read the page first and pass the sha256 you saw as expect_sha256."
            )

    def _assert_hash(self, expected: Any, actual: bytes) -> None:
        if not expected:
            return
        got = _sha256(actual)
        if str(expected).strip().lower() != got:
            raise EditError(
                f"the page changed since you read it: expected sha256 {expected}, "
                f"found {got}. Nothing was written. Re-read the page and retry."
            )

    def _anchor_span(self, text: str, anchor: str, *, require_unique: bool = True
                     ) -> Tuple[int, int]:
        """Locate an exact anchor; refuse on zero or (by default) multiple hits."""
        if not anchor:
            raise EditError("anchor is required")
        count = text.count(anchor)
        if count == 0:
            hint = _closest_lines(text, anchor)
            raise EditError(
                "anchor not found. Matching is exact (no fuzzy matching, no regex), so the "
                "text must appear byte-for-byte, including whitespace."
                + (f"\nClosest lines:\n{hint}" if hint else "")
            )
        if count > 1 and require_unique:
            lines = []
            start = 0
            for _ in range(count):
                pos = text.find(anchor, start)
                lines.append(_line_of(text, pos))
                start = pos + 1
            raise EditError(
                f"anchor appears {count} times (lines {', '.join(map(str, lines))}). "
                "Refusing to guess. Extend the anchor with surrounding text so it is unique, "
                "or pass occurrences: 'all' with confirm: true to replace every match."
            )
        pos = text.find(anchor)
        return pos, pos + len(anchor)

    # -- ops ---------------------------------------------------------------

    @_locked_op
    def replace(self, page: str, anchor: str, text: str, *, occurrences: str = "one",
                confirm: Any = False, expect_sha256: Any = None, dry_run: bool = False) -> EditResult:
        rel = self.resolve(page)
        path = self._check_writable(rel)
        raw = self._read_bytes(path, rel)
        self._assert_hash(expect_sha256, raw)
        mode = path.stat().st_mode
        body = _normalise_eol(raw.decode("utf-8"))
        replace_all = str(occurrences or "one").lower() in {"all", "every"}
        if replace_all:
            self._assert_confirm(confirm, f"replacing every occurrence in {rel}")
        if _locked(mode):
            # The mode IS the guard here: a 0444 page is one Otto deliberately
            # protected, so changing its prose needs an explicit confirmation.
            # Inserts stay free, or the hot path (log entries, table rows) would
            # push every caller straight back to chmod scripts.
            self._assert_confirm(confirm, f"replacing text in {rel} (mode {_fmt_mode(mode)})")
        pos, _end = self._anchor_span(body, anchor, require_unique=not replace_all)
        self._scan(text, rel)
        if replace_all:
            new_body = body.replace(anchor, text)
            new_text = new_body
        else:
            new_text = body[:pos] + text + body[pos + len(anchor):]
        line = _line_of(body, pos)
        return self._finish(rel, path, raw, new_text, mode, "replace", dry_run,
                            line=line, extra={"occurrences": "all" if replace_all else "one"})

    @_locked_op
    def insert_at(self, page: str, anchor: str, text: str, *, before: bool = False,
                  expect_sha256: Any = None, dry_run: bool = False) -> EditResult:
        rel = self.resolve(page)
        path = self._check_writable(rel)
        raw = self._read_bytes(path, rel)
        self._assert_hash(expect_sha256, raw)
        mode = path.stat().st_mode
        body = _normalise_eol(raw.decode("utf-8"))
        pos, _end = self._anchor_span(body, anchor)
        self._scan(text, rel)

        start_of_line = body.rfind("\n", 0, pos) + 1
        nl = body.find("\n", pos)
        at_eof = nl == -1
        end_of_line = len(body) if at_eof else nl + 1   # index just past the anchor's newline

        block = text.rstrip("\n")
        if before:
            new_text = body[:start_of_line] + block + "\n" + body[start_of_line:]
            line = _line_of(body, pos)
        else:
            if at_eof:
                new_text = body + "\n" + block + "\n"
            else:
                new_text = body[:end_of_line] + block + "\n" + body[end_of_line:]
            line = _line_of(body, pos) + 1
        return self._finish(rel, path, raw, new_text, mode,
                            "insert_before" if before else "insert_after", dry_run, line=line)

    @_locked_op
    def append(self, page: str, text: str, *, dry_run: bool = False) -> EditResult:
        rel = self.resolve(page)
        path = self._check_writable(rel)
        if rel in NEWEST_FIRST_PAGES:
            raise EditError(
                f"{rel} is newest-first: its most recent entries sit at the TOP, so an append "
                "would file the entry under months-old history. Use insert_before with the "
                "newest '## [' heading as the anchor."
            )
        raw = self._read_bytes(path, rel) if path.exists() else b""
        mode = path.stat().st_mode if path.exists() else 0o644
        body = _normalise_eol(raw.decode("utf-8")) if raw else ""
        self._scan(text, rel)
        block = text.rstrip("\n")
        if body and not body.endswith("\n"):
            body += "\n"
        new_text = body + block + "\n"
        return self._finish(rel, path, raw, new_text, mode, "append", dry_run,
                            line=_line_of(new_text, len(new_text) - 1))

    @_locked_op
    def set_section(self, page: str, heading: str, text: str, *,
                    expect_sha256: Any = None, dry_run: bool = False) -> EditResult:
        rel = self.resolve(page)
        path = self._check_writable(rel)
        raw = self._read_bytes(path, rel)
        self._assert_hash(expect_sha256, raw)
        mode = path.stat().st_mode
        body = _normalise_eol(raw.decode("utf-8"))
        self._scan(text, rel)
        new_body, line, replaced = self._splice_section(body, heading, text, rel)
        return self._finish(rel, path, raw, new_body, mode, "set_section", dry_run,
                            line=line,
                            extra={"heading": heading, "replaced_lines": replaced})

    def _simulate_section(self, body: str, heading: str, text: str) -> str:
        new_body, _line, _n = self._splice_section(body, heading, text, "<batch>")
        return new_body

    def _splice_section(self, body: str, heading: str, text: str, rel: str
                        ) -> Tuple[str, int, int]:
        """Replace one section's body in place. Shared by the op and by batch."""
        heading = (heading or "").strip().lstrip("#").strip()
        if not heading:
            raise EditError("heading is required")
        lines = body.splitlines(keepends=True)
        fenced = _fenced_line_numbers(lines)

        matches: List[Tuple[int, int]] = []  # (zero-based index, level)
        for idx, line in enumerate(lines):
            if (idx + 1) in fenced:
                continue  # a '#' inside a bash fence is not a heading
            m = _HEADING_RE.match(line.rstrip("\n"))
            if m and len(m.group(1)) <= 3 and m.group(2).strip() == heading:
                matches.append((idx, len(m.group(1))))
        if not matches:
            raise EditError(f"no H1-H3 section titled {heading!r} in {rel}")
        if len(matches) > 1:
            where = ", ".join(str(i + 1) for i, _ in matches)
            raise EditError(
                f"heading {heading!r} appears {len(matches)} times (lines {where}). "
                "Refusing to guess which section you meant."
            )

        start_idx, level = matches[0]
        end_idx = len(lines)
        for idx in range(start_idx + 1, len(lines)):
            if (idx + 1) in fenced:
                continue
            m = _HEADING_RE.match(lines[idx].rstrip("\n"))
            if m and len(m.group(1)) <= level:
                end_idx = idx
                break

        block = text.rstrip("\n")
        replacement = (block + "\n\n") if block else ""
        new_body = "".join(lines[: start_idx + 1]) + replacement + "".join(lines[end_idx:])
        return new_body, start_idx + 2, end_idx - start_idx - 1

    @_locked_op
    def set_frontmatter(self, page: str, key: str, value: str, *, confirm: Any = False,
                        expect_sha256: Any = None, dry_run: bool = False) -> EditResult:
        rel = self.resolve(page)
        path = self._check_writable(rel)
        raw = self._read_bytes(path, rel)
        self._assert_hash(expect_sha256, raw)
        mode = path.stat().st_mode
        body = _normalise_eol(raw.decode("utf-8"))
        if _locked(mode):
            self._assert_confirm(confirm, f"setting frontmatter on {rel} (mode 0444)")
        self._scan(str(value), rel)
        new_text, changed = self._set_frontmatter_key(body, key.strip(), str(value))
        return self._finish(rel, path, raw, new_text, mode, "set_frontmatter", dry_run,
                            line=1, extra={"key": key}, force_changed=changed,
                            # The caller just set updated: don't overwrite their value.
                            skip_bump=key.strip().lower() == "updated")

    @_locked_op
    def create(self, page: str, text: str, *, frontmatter: Optional[Dict[str, Any]] = None,
               dry_run: bool = False) -> EditResult:
        # create decides WHERE a page lives, so it must never slug-match an
        # existing page: that would silently turn "create X" into "edit Y".
        rel = self.resolve_new_path(page)
        path = self._check_writable(rel)
        if path.exists():
            raise EditError(f"{rel} already exists. Use replace/insert to change it, or rewrite.")
        self._scan(text, rel)
        body = text if text.endswith("\n") else text + "\n"
        if frontmatter:
            lines = ["---"]
            for key, value in frontmatter.items():
                if isinstance(value, (list, tuple)):
                    lines.append(f"{key}:")
                    lines.extend(f"  - {item}" for item in value)
                else:
                    lines.append(f"{key}: {value}")
            lines.append("---")
            body = "\n".join(lines) + "\n\n" + body
        parent = path.parent
        if self.root not in parent.parents and parent != self.root:
            raise EditError(f"{rel} is outside the wiki root")
        if not dry_run:
            parent.mkdir(parents=True, exist_ok=True)
        # force_changed=True: a create has no prior bytes, so the "changed"
        # comparison against b"" would otherwise look like a no-op and skip the
        # write entirely.
        return self._finish(rel, path, b"", body, 0o644, "create", dry_run, line=1,
                            force_changed=True)

    @_locked_op
    def rewrite(self, page: str, text: str, *, expect_sha256: Any = None,
                dry_run: bool = False) -> EditResult:
        rel = self.resolve(page)
        path = self._check_writable(rel)
        raw = self._read_bytes(path, rel)
        if not expect_sha256:
            raise EditError(
                "rewrite replaces the whole page, so expect_sha256 is required: read the page "
                "and pass the sha256 you saw. Without it a caller working from a partial view "
                "silently truncates the tail."
            )
        self._assert_hash(expect_sha256, raw)
        mode = path.stat().st_mode
        self._scan(text, rel)
        body = text if text.endswith("\n") else text + "\n"
        return self._finish(rel, path, raw, body, mode, "rewrite", dry_run, line=1,
                            extra={"total_chars": len(body)})

    @_locked_op
    def move(self, page: str, to: str, *, confirm: Any = False, expect_sha256: Any = None,
             dry_run: bool = False) -> EditResult:
        rel = self.resolve(page)
        path = self._check_writable(rel)
        if rel in PROTECTED_PAGES:
            raise EditError(f"{rel} is a structural page and cannot be moved.")
        raw = self._read_bytes(path, rel)
        self._assert_confirm(confirm, f"moving {rel}")
        if not expect_sha256:
            raise EditError("move requires expect_sha256 (read the page first).")
        self._assert_hash(expect_sha256, raw)
        # The destination is a PATH decision, never a slug lookup. Resolving it as
        # a page would let "move X to entities/x" match X itself and then refuse
        # because the destination "already exists".
        dest_rel = self.resolve_new_path(to)
        # Both endpoints must be in bounds: a move out of raw/ would launder
        # untrusted bytes into the injected zone with no model in the loop.
        dest = self._check_writable(dest_rel)
        if dest.exists():
            raise EditError(f"{dest_rel} already exists; refusing to overwrite it.")
        mode = path.stat().st_mode
        dangling = sorted({t for t in self._pages_linking(rel)})
        result = EditResult(
            path=dest_rel, op="move",
            sha256_before=_sha256(raw), sha256_after=_sha256(raw),
            bytes_before=len(raw), bytes_after=len(raw),
            mode_before=_fmt_mode(mode), mode_after=_fmt_mode(mode),
            dry_run=dry_run,
            extra={"from": rel, "to": dest_rel, "links_to_fix": dangling},
        )
        if dry_run:
            return result
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, dest)
        return result

    @_locked_op
    def delete(self, page: str, *, confirm: Any = False, expect_sha256: Any = None,
               dry_run: bool = False) -> EditResult:
        rel = self.resolve(page)
        path = self._check_writable(rel)
        if rel in PROTECTED_PAGES:
            raise EditError(
                f"{rel} is a structural page (index/schema/log). Deleting it would break "
                "navigation for every other page, so it is refused. Remove its content instead."
            )
        raw = self._read_bytes(path, rel)
        self._assert_confirm(confirm, f"deleting {rel}")
        if not expect_sha256:
            raise EditError("delete requires expect_sha256 (read the page first).")
        self._assert_hash(expect_sha256, raw)
        mode = path.stat().st_mode
        result = EditResult(
            path=rel, op="delete",
            sha256_before=_sha256(raw), sha256_after="",
            bytes_before=len(raw), bytes_after=0,
            mode_before=_fmt_mode(mode), mode_after="",
            dry_run=dry_run,
            extra={"links_to_fix": sorted(set(self._pages_linking(rel)))},
        )
        if dry_run:
            return result
        path.unlink()
        return result

    @_locked_op
    def batch(self, ops: Sequence[Dict[str, Any]], *, dry_run: bool = False) -> List[Dict[str, Any]]:
        """Validate EVERY op before applying ANY of them.

        A chain of edits where the third anchor no longer matches leaves the page
        half-updated, which is worse than refusing. Each op is resolved against
        the state the previous ops would produce, and nothing touches disk until
        all of them have passed validation.
        """
        if not ops:
            raise EditError("batch requires a non-empty ops list")
        state: Dict[str, str] = {}          # relpath -> simulated text
        modes: Dict[str, int] = {}
        prepared: List[Tuple[str, Dict[str, Any]]] = []

        for idx, op in enumerate(ops):
            if not isinstance(op, dict):
                raise EditError(f"ops[{idx}] must be an object")
            name = str(op.get("op") or "").strip()
            if name == "batch":
                raise EditError(f"ops[{idx}] cannot be a nested batch")
            page = str(op.get("page") or "")
            rel = self.resolve(page)
            path = self._check_writable(rel)
            if rel not in state:
                if path.exists():
                    raw = self._read_bytes(path, rel)
                    state[rel] = _normalise_eol(raw.decode("utf-8"))
                    modes[rel] = path.stat().st_mode
                else:
                    state[rel] = ""
                    modes[rel] = 0o644
            current = state[rel]
            # Validate each op against the state the PREVIOUS ops would produce,
            # so a chain whose third anchor only exists after op two still works,
            # and a chain whose anchor no longer matches fails before any write.
            # A validation failure is REPORTED per op and aborts the batch, not
            # raised: the caller needs to know which op failed and that nothing
            # was written.
            try:
                if name == "replace":
                    anchor = str(op.get("anchor") or "")
                    pos, _end = self._anchor_span(current, anchor, require_unique=True)
                    state[rel] = current[:pos] + str(op.get("text") or "") + current[pos + len(anchor):]
                elif name in {"insert_before", "insert_after"}:
                    anchor = str(op.get("anchor") or "")
                    pos, _end = self._anchor_span(current, anchor)
                    start_of_line = current.rfind("\n", 0, pos) + 1
                    nl = current.find("\n", pos)
                    end_of_line = len(current) if nl == -1 else nl + 1
                    block = str(op.get("text") or "").rstrip("\n")
                    if name == "insert_before":
                        state[rel] = current[:start_of_line] + block + "\n" + current[start_of_line:]
                    elif nl == -1:
                        state[rel] = current + "\n" + block + "\n"
                    else:
                        state[rel] = current[:end_of_line] + block + "\n" + current[end_of_line:]
                elif name == "append":
                    if rel in NEWEST_FIRST_PAGES:
                        raise EditError(
                            f"{rel} is newest-first, so an append would file the entry "
                            "under months-old history. Use insert_before the newest '## [' heading."
                        )
                    state[rel] = current.rstrip("\n") + "\n" + str(op.get("text") or "").rstrip("\n") + "\n"
                elif name == "create":
                    if current:
                        raise EditError(f"{rel} already exists, so create would fail")
                    state[rel] = str(op.get("text") or "").rstrip("\n") + "\n"
                elif name == "set_frontmatter":
                    state[rel], _ = self._set_frontmatter_key(
                        current, str(op.get("key") or ""), str(op.get("value") or "")
                    )
                elif name == "set_section":
                    state[rel] = self._simulate_section(
                        current, str(op.get("heading") or ""), str(op.get("text") or "")
                    )
                else:
                    raise EditError(
                        f"{name!r} is not allowed in a batch. Batch supports replace, "
                        "insert_before, insert_after, append, create, set_frontmatter, "
                        "set_section; move, delete and rewrite are single-call only."
                    )
            except EditError as exc:
                return [{
                    "success": False,
                    "op": name,
                    "page": rel,
                    "index": idx,
                    "error": f"ops[{idx}]: {exc}",
                    "applied": 0,
                    "note": "Nothing was written: every op is validated before any is applied.",
                }]
            prepared.append((rel, op))

        if dry_run:
            return [{"op": op.get("op"), "page": rel, "dry_run": True, "validated": True}
                    for rel, op in prepared]

        results: List[Dict[str, Any]] = []
        for rel, op in prepared:
            name = str(op.get("op") or "")
            try:
                if name == "replace":
                    res = self.replace(rel, str(op.get("anchor") or ""), str(op.get("text") or ""),
                                       occurrences=str(op.get("occurrences") or "one"),
                                       confirm=op.get("confirm", False),
                                       expect_sha256=op.get("expect_sha256"))
                elif name in {"insert_before", "insert_after"}:
                    res = self.insert_at(rel, str(op.get("anchor") or ""), str(op.get("text") or ""),
                                         before=(name == "insert_before"),
                                         expect_sha256=op.get("expect_sha256"))
                elif name == "append":
                    res = self.append(rel, str(op.get("text") or ""))
                elif name == "create":
                    res = self.create(rel, str(op.get("text") or ""), frontmatter=op.get("frontmatter"))
                elif name == "set_frontmatter":
                    res = self.set_frontmatter(rel, str(op.get("key") or ""), str(op.get("value") or ""),
                                               confirm=op.get("confirm", False),
                                               expect_sha256=op.get("expect_sha256"))
                elif name == "set_section":
                    res = self.set_section(rel, str(op.get("heading") or ""), str(op.get("text") or ""),
                                           expect_sha256=op.get("expect_sha256"))
                else:
                    raise EditError(f"unsupported op in batch: {name!r}")
                results.append(res.to_dict())
            except EditError as exc:
                results.append({"success": False, "op": name, "page": rel, "error": str(exc)})
                break
        return results

    # -- internals ---------------------------------------------------------

    def _scan(self, text: str, rel: str) -> None:
        found = scan_for_secrets(text or "")
        if found:
            raise EditError(
                f"refusing to write apparent secret material into {rel} "
                f"({', '.join(found)}). Store a pointer to where the secret lives instead."
            )

    def _pages_linking(self, rel: str) -> Iterable[str]:
        """Pages whose text contains a wikilink to this page's slug."""
        slug = Path(rel).stem
        pattern = re.compile(r"\[\[" + re.escape(slug) + r"(?=[\]|#])")
        for page in self.store.iter_pages():
            if page.path == rel:
                continue
            if pattern.search(page.body):
                yield page.path

    def _finish(self, rel: str, path: Path, raw: bytes, new_text: str, mode: int,
                op: str, dry_run: bool, *, line: Optional[int] = None,
                extra: Optional[Dict[str, Any]] = None,
                force_changed: Optional[bool] = None,
                skip_bump: bool = False) -> EditResult:
        """Bump frontmatter, diff, and write atomically. Returns the result."""
        bumped = False
        if not skip_bump:
            new_text, bumped = self._bump_updated(new_text, date.today().isoformat())
        # Restore the file's own line-ending convention. Editing works on LF
        # internally, so without this a CRLF page would be rewritten entirely as
        # LF - a whole-file diff for a one-word change.
        if _detect_eol(raw) == "\r\n":
            new_text = new_text.replace("\n", "\r\n")
        new_bytes = new_text.encode("utf-8")
        changed = (new_bytes != raw) if force_changed is None else force_changed
        diff, truncated = _unified_diff(
            raw.decode("utf-8", errors="replace"), new_text, rel
        ) if changed else ("", False)
        result = EditResult(
            path=rel, op=op, changed=changed,
            sha256_before=_sha256(raw) if raw else "",
            sha256_after=_sha256(new_bytes),
            bytes_before=len(raw), bytes_after=len(new_bytes),
            mode_before=_fmt_mode(mode) if raw else "",
            mode_after=_fmt_mode(mode),
            line=line, diff=diff, diff_truncated=truncated,
            updated_bumped=bumped, dry_run=dry_run,
            extra=dict(extra or {}),
        )
        if dry_run or not changed:
            return result
        self._atomic_write(path, new_bytes, mode)
        return result


__all__ = ["EditEngine", "EditError", "EditResult", "PROTECTED_PAGES", "MAX_PAGE_BYTES"]