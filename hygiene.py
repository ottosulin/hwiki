"""Lint hygiene rules for a markdown wiki.

Host-independent by design: pure stdlib, with PyYAML used opportunistically
for frontmatter validation (a small fallback checker takes over when PyYAML
is not installed). No Hermes imports, no provider state, no writes.

``lint(store, config)`` turns a :class:`hwiki.store.WikiStore` plus the
configuration dict into a plain list of findings::

    {"rule_id": "lint/dangling-link", "severity": "error",
     "path": "wiki/concepts/foo.md", "description": "...", ...}

The CLI only renders that list; it holds no rule logic of its own. Counting
rules and the stable rule IDs are documented in ``docs/configuration.md`` and
``docs/design.md``.

The lint is read-only: an overdue review date is computed and reported, never
enforced; nothing is expired, rewritten or deleted.
"""

from __future__ import annotations

import fnmatch
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .store import _FRONTMATTER_RE, _HEADING_RE, Page, WikiStore, slugify

# ---------------------------------------------------------------------------
# Rule catalogue
# ---------------------------------------------------------------------------

RULE_DANGLING_LINK = "lint/dangling-link"
RULE_SLUG_COLLISION = "lint/slug-collision"
RULE_FRONTMATTER_YAML = "lint/frontmatter-yaml"
RULE_FRONTMATTER_REQUIRED = "lint/frontmatter-required"
RULE_OVERDUE = "lint/overdue"
RULE_TITLE_COLLISION = "lint/title-collision"
RULE_ORPHAN = "lint/orphan"

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"

#: (rule_id, severity, short human label) in the order lint prints them.
RULES: Tuple[Tuple[str, str, str], ...] = (
    (RULE_DANGLING_LINK, SEVERITY_ERROR, "Dangling wikilinks"),
    (RULE_SLUG_COLLISION, SEVERITY_ERROR, "Slug collisions"),
    (RULE_FRONTMATTER_YAML, SEVERITY_ERROR, "Frontmatter YAML"),
    (RULE_FRONTMATTER_REQUIRED, SEVERITY_WARNING, "Required frontmatter"),
    (RULE_OVERDUE, SEVERITY_WARNING, "Overdue reviews"),
    (RULE_TITLE_COLLISION, SEVERITY_INFO, "Title collisions"),
    (RULE_ORPHAN, SEVERITY_INFO, "Orphan pages"),
)

RULE_ORDER: Dict[str, int] = {rule_id: i for i, (rule_id, _sev, _label) in enumerate(RULES)}

#: Required frontmatter fields; override with the ``lint_required_fields`` config key.
DEFAULT_REQUIRED_FIELDS: Tuple[str, ...] = (
    "title", "owner", "status", "last_verified", "source", "review_interval_days", "tags",
)
#: Valid values for ``status``; override with ``lint_status_values``.
DEFAULT_STATUS_VALUES: Tuple[str, ...] = ("verified", "draft", "superseded")

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------

def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value).strip()


def _is_empty(value: object) -> bool:
    """True for a missing/blank field. An explicit ``[]`` or ``{}`` is present."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def _parse_iso_date(value: object) -> Optional[date]:
    """Parse a strict ISO ``YYYY-MM-DD`` value (or a YAML date) into a date."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not _ISO_DATE_RE.match(text):
            return None
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    return None


def _parse_positive_number(value: object) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    return number if number > 0 else None


def _first_h1(body: str) -> str:
    """The first level-1 heading of a page body, or ``""``."""
    for line in body.splitlines():
        match = _HEADING_RE.match(line)
        if match and len(match.group(1)) == 1:
            return match.group(2).strip()
    return ""


def _normalise_title(title: str) -> str:
    return " ".join(title.split()).casefold()


# ---------------------------------------------------------------------------
# Frontmatter YAML validation
# ---------------------------------------------------------------------------

def _load_yaml():
    """Return the ``yaml`` module when installed, else ``None``."""
    try:
        import yaml  # type: ignore
    except Exception:
        return None
    return yaml


def _fallback_yaml_error(raw: str) -> Optional[str]:
    """Best-effort YAML sanity check for hosts without PyYAML.

    Not a full parser. It catches the breakage that actually shows up in
    hand-written frontmatter: an unquoted scalar containing ``": "`` (the
    Issue #8 pattern, e.g. ``title: Alpha: Beta``), tab indentation and lines
    that are neither ``key: value`` nor list items.
    """
    for lineno, line in enumerate(raw.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[:1] in (" ", "-"):
            continue  # nested mappings and list items are not judged here
        key, sep, value = line.partition(":")
        if not sep or not key.strip():
            return f"expected 'key: value' on line {lineno}"
        value = value.strip()
        if not value or value[0] in ("'", '"', "[", "{", "|", ">", "#"):
            continue
        if ": " in value:
            return f"unquoted value contains ': ' on line {lineno} ({key.strip()})"
    return None


def _yaml_error(raw: str, yaml_module=None) -> Optional[str]:
    """Return a short error text when ``raw`` is not valid YAML, else ``None``."""
    if yaml_module is None:
        return _fallback_yaml_error(raw)
    try:
        data = yaml_module.safe_load(raw)
    except Exception as exc:  # yaml.YAMLError and anything the loader raises
        text = " ".join(str(exc).split())
        return text[:160] or exc.__class__.__name__
    if data is not None and not isinstance(data, dict):
        return f"frontmatter is not a YAML mapping (got {type(data).__name__})"
    return None


# ---------------------------------------------------------------------------
# Store scoping (config-driven, no hardcoded profile or folder names)
# ---------------------------------------------------------------------------

def _in_memory_zone(store: WikiStore, rel: str) -> bool:
    memory_dir = store.memory_dir.strip("/")
    if not memory_dir:
        return False
    return rel == memory_dir or rel.startswith(memory_dir + "/")


def _in_untrusted_zone(store: WikiStore, rel: str) -> bool:
    parts = rel.split("/")
    return any(part in store.untrusted_dirs for part in parts)


def _matches_any(rel: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatch(rel, pattern) for pattern in patterns)


def _is_memory_page(store: WikiStore, page: Page) -> bool:
    """Memory-zone pages (and ``status: auto`` pages) are provider-maintained."""
    return _in_memory_zone(store, page.path) or page.status.strip().casefold() == "auto"


def orphan_candidates(store: WikiStore, config: Optional[Dict[str, Any]] = None) -> List[Page]:
    """Curated, indexed wiki pages that may be reported as orphans.

    Never candidates: pages below the configured ``memory_dir``, untrusted
    directories (``raw/`` etc.), excluded paths, and technical root files
    (depth 0, e.g. ``index.md``, ``MOC.md``, ``README.md``). Extra root-relative
    globs can be added with the optional ``lint_orphan_exclude`` config key.
    """
    extra = [str(p) for p in (config or {}).get("lint_orphan_exclude") or [] if str(p).strip()]
    candidates: List[Page] = []
    for page in store.iter_pages():
        rel = page.path
        if _in_memory_zone(store, rel) or _in_untrusted_zone(store, rel):
            continue
        if "/" not in rel:  # technical root file
            continue
        if extra and _matches_any(rel, extra):
            continue
        candidates.append(page)
    return candidates


# ---------------------------------------------------------------------------
# Graph helpers
# ---------------------------------------------------------------------------

def _link_index(pages: Sequence[Page]) -> Dict[str, List[Page]]:
    """Map a slugified key (page slug or title) to the page(s) carrying it."""
    index: Dict[str, List[Page]] = {}
    for page in pages:
        keys = {slugify(page.slug), slugify(page.title)}
        for key in keys:
            bucket = index.setdefault(key, [])
            if page not in bucket:
                bucket.append(page)
    return index


def _backlinks(pages: Sequence[Page], index: Dict[str, List[Page]]) -> Dict[str, List[str]]:
    """Incoming links per target page path; self-references are ignored."""
    backlinks: Dict[str, List[str]] = {}
    for page in pages:
        for target in page.links():
            for target_page in index.get(slugify(target), []):
                if target_page.path == page.path:
                    continue
                backlinks.setdefault(target_page.path, []).append(page.path)
    return backlinks


def _finding(
    rule_id: str, severity: str, path: str, description: str, **extra: Any,
) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "rule_id": rule_id,
        "severity": severity,
        "path": path,
        "description": description,
    }
    item.update(extra)
    return item


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def _check_dangling_links(
    pages: Sequence[Page], index: Dict[str, List[Page]],
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    for page in pages:
        for target in page.links():
            if slugify(target) not in index:
                findings.append(_finding(
                    RULE_DANGLING_LINK, SEVERITY_ERROR, page.path,
                    f"[[{target}]] does not resolve to a page",
                    target=target,
                ))
    return findings


def _check_slug_collisions(pages: Sequence[Page]) -> List[Dict[str, Any]]:
    groups: Dict[str, List[Page]] = {}
    for page in pages:
        groups.setdefault(slugify(page.slug), []).append(page)
    findings: List[Dict[str, Any]] = []
    for slug, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        paths = sorted(m.path for m in members)
        for page in sorted(members, key=lambda p: p.path):
            others = [p for p in paths if p != page.path]
            findings.append(_finding(
                RULE_SLUG_COLLISION, SEVERITY_ERROR, page.path,
                f"slug '{slug}' is shared with: {', '.join(others)}",
                slug=slug, paths=paths,
            ))
    return findings


def _check_frontmatter_yaml(pages: Sequence[Page], yaml_module) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    for page in pages:
        try:
            text = page.abspath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = _FRONTMATTER_RE.match(text)
        if not match:
            continue
        error = _yaml_error(match.group(1), yaml_module)
        if error:
            findings.append(_finding(
                RULE_FRONTMATTER_YAML, SEVERITY_ERROR, page.path,
                f"invalid frontmatter YAML: {error}",
                error=error,
            ))
    return findings


def _check_frontmatter_required(
    store: WikiStore, pages: Sequence[Page], config: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    config = config or {}
    required = config.get("lint_required_fields")
    if required is None:
        required = list(DEFAULT_REQUIRED_FIELDS)
    required = [str(f).strip() for f in required if str(f).strip()]
    status_values = [
        str(s).strip().casefold()
        for s in (config.get("lint_status_values") or DEFAULT_STATUS_VALUES)
        if str(s).strip()
    ]

    findings: List[Dict[str, Any]] = []
    for page in pages:
        if _is_memory_page(store, page):
            continue
        frontmatter = page.frontmatter
        missing: List[str] = []
        invalid: Dict[str, str] = {}
        for field in required:
            value = frontmatter.get(field)
            if field not in frontmatter or _is_empty(value):
                missing.append(field)
                continue
            if field == "status":
                text = _as_text(value).casefold()
                if text not in status_values:
                    invalid[field] = f"'{_as_text(value)}' is not one of {'|'.join(status_values)}"
            elif field == "last_verified":
                if _parse_iso_date(value) is None:
                    invalid[field] = f"'{_as_text(value)}' is not an ISO date (YYYY-MM-DD)"
            elif field == "review_interval_days":
                if _parse_positive_number(value) is None:
                    invalid[field] = f"'{_as_text(value)}' is not a positive number"
        if not missing and not invalid:
            continue
        parts: List[str] = []
        if missing:
            parts.append("missing: " + ", ".join(missing))
        if invalid:
            parts.append("invalid: " + "; ".join(f"{k} {v}" for k, v in sorted(invalid.items())))
        findings.append(_finding(
            RULE_FRONTMATTER_REQUIRED, SEVERITY_WARNING, page.path,
            "; ".join(parts),
            missing=missing, invalid=invalid,
        ))
    return findings


def _check_overdue(pages: Sequence[Page], today: date) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    for page in pages:
        frontmatter = page.frontmatter
        verified = _parse_iso_date(frontmatter.get("last_verified"))
        interval = _parse_positive_number(frontmatter.get("review_interval_days"))
        if verified is None or interval is None:
            continue
        due = verified + timedelta(days=interval)
        if due >= today:
            continue
        overdue_days = (today - due).days
        interval_text = int(interval) if float(interval).is_integer() else interval
        findings.append(_finding(
            RULE_OVERDUE, SEVERITY_WARNING, page.path,
            f"review due {due.isoformat()} (last_verified {verified.isoformat()}, "
            f"interval {interval_text}d) - {overdue_days} day(s) overdue",
            due_date=due.isoformat(),
            last_verified=verified.isoformat(),
            review_interval_days=interval_text,
            days_overdue=overdue_days,
        ))
    return findings


def _check_title_collisions(pages: Sequence[Page]) -> List[Dict[str, Any]]:
    groups: Dict[str, List[Page]] = {}
    for page in pages:
        heading = _first_h1(page.body)
        if heading:
            groups.setdefault(_normalise_title(heading), []).append(page)
    findings: List[Dict[str, Any]] = []
    for _key, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        paths = sorted(m.path for m in members)
        for page in sorted(members, key=lambda p: p.path):
            heading = _first_h1(page.body)
            others = [p for p in paths if p != page.path]
            findings.append(_finding(
                RULE_TITLE_COLLISION, SEVERITY_INFO, page.path,
                f"H1 title '{heading}' is shared with: {', '.join(others)}",
                title=heading, paths=paths,
            ))
    return findings


def _check_orphans(
    store: WikiStore, pages: Sequence[Page], backlinks: Dict[str, List[str]],
    config: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    for page in orphan_candidates(store, config):
        incoming = backlinks.get(page.path, [])
        if incoming:
            continue
        findings.append(_finding(
            RULE_ORPHAN, SEVERITY_INFO, page.path,
            "curated page has no incoming wikilinks",
            backlinks=0,
        ))
    return findings


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def lint(
    store: WikiStore,
    config: Optional[Dict[str, Any]] = None,
    *,
    today: Optional[date] = None,
    yaml_module=None,
) -> List[Dict[str, Any]]:
    """Run every hygiene rule over ``store`` and return the findings.

    ``config`` is the plain hwiki config dict (``None`` = defaults).
    ``today`` pins the reference date for ``lint/overdue`` (defaults to the
    current date); ``yaml_module`` lets tests force the PyYAML or the fallback
    validator (default: PyYAML when importable).
    """
    pages = list(store.iter_pages())
    index = _link_index(pages)
    backlinks = _backlinks(pages, index)
    if yaml_module is None:
        yaml_module = _load_yaml()

    findings: List[Dict[str, Any]] = []
    findings.extend(_check_dangling_links(pages, index))
    findings.extend(_check_slug_collisions(pages))
    findings.extend(_check_frontmatter_yaml(pages, yaml_module))
    findings.extend(_check_frontmatter_required(store, pages, config))
    findings.extend(_check_overdue(pages, today or date.today()))
    findings.extend(_check_title_collisions(pages))
    findings.extend(_check_orphans(store, pages, backlinks, config))

    findings.sort(key=lambda f: (
        RULE_ORDER.get(f["rule_id"], len(RULES)), f["path"], f["description"],
    ))
    return findings


def summarize(findings: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """Count findings per severity (``error``, ``warning``, ``info``)."""
    counts = {SEVERITY_ERROR: 0, SEVERITY_WARNING: 0, SEVERITY_INFO: 0}
    for finding in findings:
        severity = finding.get("severity", "")
        counts[severity] = counts.get(severity, 0) + 1
    return counts


def findings_for(findings: Sequence[Dict[str, Any]], rule_id: str) -> List[Dict[str, Any]]:
    """All findings of one rule, in the order ``lint`` returned them."""
    return [f for f in findings if f.get("rule_id") == rule_id]
