"""Offline tests for the deliberate-edit engine (store_edit.py).

Runs without the Hermes gateway and without pytest:

    python3 tests/test_store_edit.py

Every case here corresponds to a documented failure mode or a guard in the
design plan. The adversarial ones matter most: an edit tool that quietly
corrupts a page is worse than no edit tool at all.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import _hwiki_path  # noqa: F401,E402  (registers the repo root as package `hwiki`)

from hwiki.store import WikiStore  # noqa: E402
from hwiki.store_edit import (  # noqa: E402
    EditEngine,
    EditError,
    MAX_PAGE_BYTES,
    PROTECTED_PAGES,
)

PASS = FAIL = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}  {detail}")


def raises(label: str, fn, *, contains: str = "") -> None:
    """Assert that fn raises EditError, optionally with a message fragment."""
    global PASS, FAIL
    try:
        fn()
    except EditError as exc:
        if contains and contains.lower() not in str(exc).lower():
            FAIL += 1
            print(f"  FAIL  {label}  (raised, but message lacks {contains!r}: {exc})")
        else:
            PASS += 1
            print(f"  PASS  {label}")
        return
    except Exception as exc:  # noqa: BLE001
        FAIL += 1
        print(f"  FAIL  {label}  (wrong exception {type(exc).__name__}: {exc})")
        return
    FAIL += 1
    print(f"  FAIL  {label}  (no exception)")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mode_of(path: Path) -> str:
    return f"{stat.S_IMODE(path.stat().st_mode):04o}"


PAGE = """---
title: Career Roadmap
spine: career
type: plan
status: active
updated: 2026-01-01
---

# Career Roadmap

Intro text about the roadmap.

## Decision

The chosen track is the security leadership fork.

## Table

| Item | Value |
|---|---|
| Alpha | 1,400 |
| Beta | 900 \\
| Gamma | 300 |

## Code

```bash
# not a heading, do not treat as one
echo "career roadmap"
```

## Related

See [[portfolio-data]] and [[certification-strategy#Certs|cert]].
"""


def build(root: Path) -> WikiStore:
    (root / "wiki" / "entities").mkdir(parents=True)
    (root / "wiki" / "concepts").mkdir(parents=True)
    (root / "raw").mkdir(parents=True)
    (root / "assets" / "resume" / "raw").mkdir(parents=True)
    (root / "logs").mkdir(parents=True)

    page = root / "wiki" / "entities" / "career-roadmap.md"
    page.write_text(PAGE, encoding="utf-8")
    os.chmod(page, 0o444)          # the wiki's accidental-edit guard

    (root / "wiki" / "concepts" / "portfolio-data.md").write_text(
        "---\ntitle: Portfolio\n---\n\n# Portfolio\n\nTotal is 373,591.\n"
        "Links to [[career-roadmap]].\n",
        encoding="utf-8",
    )
    (root / "index.md").write_text("# Index\n\n- [[career-roadmap]]\n", encoding="utf-8")
    (root / "SCHEMA.md").write_text("# Schema\n", encoding="utf-8")
    (root / "log.md").write_text(
        "# Log\n\n> newest first\n\n## [2026-02-01] update | newest\n\nbody\n\n"
        "## [2026-01-01] update | older\n\nbody\n",
        encoding="utf-8",
    )
    (root / "raw" / "poison.md").write_text("# untrusted\n", encoding="utf-8")
    (root / "assets" / "resume" / "raw" / "01-profile.md").write_text(
        "# resume source\n", encoding="utf-8"
    )
    (root / "logs" / "dreaming-report.md").write_text("# report\n", encoding="utf-8")

    return WikiStore(root, include=["**/*.md"], exclude=[".bench/**", "logs/**"],
                     untrusted_dirs=["raw"], memory_dir="wiki/memory")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="hwedit-"))
    try:
        store = build(tmp)
        eng = EditEngine(store)
        page = tmp / "wiki" / "entities" / "career-roadmap.md"
        original = page.read_bytes()

        print("\n[1] replace on a unique anchor preserves everything around it")
        before_mode = mode_of(page)
        # 0444 page, so confirm is required by the mode policy.
        res = eng.replace("career-roadmap", "The chosen track is the security leadership fork.",
                          "The chosen track is the **AI security** fork.", confirm=True)
        after = page.read_bytes()
        check("mode 0444 preserved", mode_of(page) == before_mode, mode_of(page))
        # The reported line must actually contain the new text.
        reported = page.read_text().splitlines()[res.line - 1]
        check("reports the line the change landed on", "**AI security**" in reported, repr(reported))
        check("diff present", "AI security" in res.diff, res.diff[:80])
        check("sha changed", res.sha256_before != res.sha256_after)
        # Compare with the date bump excluded: exactly one content line changed.
        check("outside bytes intact",
              after.replace(b"**AI security**", b"security leadership")
                   .replace(b"updated: 2026-12-12", b"updated: 2026-01-01") == original,
              repr(after[:200]))
        check("frontmatter updated bumped", b"updated: 2026-12-12" in after, repr(after[:170]))
        # Exactly two lines may differ: the edited sentence and the updated: bump.
        differing = [i for i, (a, b) in enumerate(zip(original.splitlines(), after.splitlines()))
                     if a != b]
        check("only the edit and the date bump changed", len(differing) == 2, repr(differing))

        print("\n[2] a missing anchor refuses and leaves the file byte-identical")
        snapshot = page.read_bytes()
        # confirm=True so the refusal can only come from the anchor, not the mode gate.
        raises("missing anchor refused",
               lambda: eng.replace("career-roadmap", "text that is not there", "x", confirm=True),
               contains="anchor not found")
        check("file untouched", page.read_bytes() == snapshot)

        print("\n[3] a duplicated anchor refuses and lists the line numbers")
        (tmp / "wiki" / "concepts" / "dupes.md").write_text(
            "# Dupes\n\nsame text\n\nsame text\n", encoding="utf-8")
        raises("duplicate anchor refused",
               lambda: eng.replace("dupes", "same text", "different"),
               contains="appears 2 times")
        check("duplicate file untouched",
              (tmp / "wiki" / "concepts" / "dupes.md").read_text().count("same text") == 2)
        res = eng.replace("dupes", "same text", "different", occurrences="all", confirm=True)
        check("occurrences=all replaces every match",
              (tmp / "wiki" / "concepts" / "dupes.md").read_text().count("different") == 2)
        check("occurrences=all reports both", res.extra.get("occurrences") == "all")

        print("\n[4] traversal and exclusions are refused before anything is written")
        # Each refusal just has to name why; the wording differs by rule.
        cases = [
            ("../../etc/passwd", "escapes"),
            ("/etc/passwd", ""),
            (".git/config", ""),
            ("raw/poison.md", "untrusted"),
            ("assets/resume/raw/01-profile.md", "untrusted"),
            ("logs/dreaming-report.md", "excluded"),
        ]
        for bad, fragment in cases:
            raises(f"refused: {bad}", lambda b=bad: eng.replace(b, "x", "y"), contains=fragment)

        print("\n[5] the untrusted zone holds for every direction")
        raises("write into nested raw/ refused",
               lambda: eng.replace("assets/resume/raw/01-profile.md", "resume", "x"),
               contains="untrusted")
        raises("move INTO raw/ refused",
               lambda: eng.move("portfolio-data", "raw/portfolio.md", confirm=True,
                                expect_sha256=sha(tmp / "wiki" / "concepts" / "portfolio-data.md")),
               contains="untrusted")
        # Move OUT of raw/ cannot even start, because the source is unwritable.
        raises("move OUT of raw/ refused",
               lambda: eng.move("assets/resume/raw/01-profile.md", "wiki/concepts/x.md",
                                confirm=True, expect_sha256="0"),
               contains="untrusted")

        print("\n[6] the file mode is the confirmation trigger, not a bypass")
        raises("0444 page: replace without confirm refused",
               lambda: eng.replace("career-roadmap", "Intro text", "New intro"),
               contains="confirm")
        res = eng.replace("career-roadmap", "Intro text", "New intro", confirm=True)
        check("0444 page: replace with confirm allowed", "New intro" in page.read_text())
        res = eng.insert_at("career-roadmap", "## Table", "- New bullet\n", before=True)
        check("0444 page: insert allowed without confirm", "- New bullet" in page.read_text())
        check("0444 page: mode after insert still 0444", mode_of(page) == "0444", mode_of(page))
        raises("delete with confirm but no sha refused",
               lambda: eng.delete("dupes", confirm=True),
               contains="expect_sha256")

        print("\n[7] root-file rules")
        raises("append on log.md refused",
               lambda: eng.append("log", "## [2026-03-01] update | new\n"),
               contains="newest-first")
        res = eng.insert_at("log", "## [2026-02-01] update | newest",
                            "## [2026-03-01] update | newest\n\nbody\n", before=True)
        log_text = (tmp / "log.md").read_text()
        check("log.md: insert before newest heading works",
              log_text.index("2026-03-01") < log_text.index("2026-02-01"), log_text[:120])
        for name in PROTECTED_PAGES:
            raises(f"{name}: delete refused",
                   lambda n=name: eng.delete(n, confirm=True, expect_sha256="0"),
                   contains="structural")

        print("\n[8] a failed write leaves the target untouched and the lock released")
        target = tmp / "wiki" / "concepts" / "atomic.md"
        target.write_text("# Atomic\n\nkeep me\n", encoding="utf-8")
        real_replace = os.replace

        class Boom(Exception):
            pass

        def explode(src, dst):
            raise Boom("simulated crash after the content write")

        os.replace = explode
        try:
            raised = False
            try:
                eng.replace("atomic", "keep me", "lost")
            except Boom:
                raised = True
            check("write failure propagates", raised)
        finally:
            os.replace = real_replace
        check("original content intact", "keep me" in target.read_text())
        check("no temp files left", not list(tmp.rglob("~hwiki-*")))
        res = eng.replace("atomic", "keep me", "kept")
        check("next edit succeeds after the failure", "kept" in target.read_text())

        print("\n[9] two processes appending cannot lose a write")
        conc = tmp / "wiki" / "concepts" / "conc.md"
        conc.write_text("# Conc\n\nseed\n", encoding="utf-8")
        script = tmp / "worker.py"
        script.write_text(
            "import sys, types, importlib.util\n"
            "from pathlib import Path\n"
            "TESTS = Path(%r)\n"
            "sys.path.insert(0, str(TESTS))\n"
            "import _hwiki_path  # registers the plugin as package `hwiki`\n"
            "from hwiki.store import WikiStore\n"
            "from hwiki.store_edit import EditEngine\n"
            "root, tag, n = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])\n"
            "e = EditEngine(WikiStore(root, include=['**/*.md'], exclude=['.bench/**','logs/**'],"
            " untrusted_dirs=['raw'], memory_dir='wiki/memory'))\n"
            "for i in range(n):\n"
            "    e.append('conc', f'- {tag}-{i}')\n" % str(Path(__file__).resolve().parent)
        )
        procs = [
            subprocess.Popen([sys.executable, str(script), str(tmp), tag, "5"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for tag in ("A", "B")
        ]
        outs = [p.communicate() for p in procs]
        check("both writers exited cleanly",
              all(p.returncode == 0 for p in procs),
              repr([(p.returncode, o[1][-200:]) for p, o in zip(procs, outs)]))
        text = conc.read_text()
        found = [f"- {t}-{i}" for t in "AB" for i in range(5)]
        check("all 10 appended bullets survived", all(f in text for f in found),
              repr([f for f in found if f not in text]))
        check("no interleaved line", not any(
            ln.count("- A-") > 1 or ln.count("- B-") > 1 for ln in text.splitlines()))

        print("\n[10] dry_run returns the diff and writes nothing")
        snapshot = page.read_bytes()
        res = eng.replace("career-roadmap", "New intro", "Dry intro", confirm=True, dry_run=True)
        check("dry_run reports the change", "Dry intro" in res.diff)
        check("dry_run sets the flag", res.dry_run is True)
        check("dry_run wrote nothing", page.read_bytes() == snapshot)

        print("\n[11] batch validates every op before writing any")
        multi = tmp / "wiki" / "concepts" / "multi.md"
        multi.write_text("# Multi\n\nalpha\n\nbeta\n", encoding="utf-8")
        snapshot = multi.read_bytes()
        results = eng.batch([
            {"op": "replace", "page": "multi", "anchor": "alpha", "text": "ALPHA"},
            {"op": "replace", "page": "multi", "anchor": "nope", "text": "X"},
        ])
        check("batch reports the failure", any(r.get("success") is False for r in results), str(results))
        check("batch applied nothing", multi.read_bytes() == snapshot,
              multi.read_text()[:80])
        results = eng.batch([
            {"op": "replace", "page": "multi", "anchor": "alpha", "text": "ALPHA"},
            {"op": "insert_after", "page": "multi", "anchor": "ALPHA", "text": "inserted"},
        ])
        check("valid batch applies in order",
              "ALPHA" in multi.read_text() and "inserted" in multi.read_text(),
              multi.read_text()[:120])

        print("\n[12] expect_sha256 blocks a stale write")
        stale = "0" * 64
        raises("mismatched sha refused",
               lambda: eng.replace("portfolio-data", "373,591", "1", expect_sha256=stale),
               contains="changed since you read it")
        raises("rewrite without sha refused",
               lambda: eng.rewrite("portfolio-data", "# x\n"),
               contains="expect_sha256 is required")

        print("\n[13] set_section respects real headings and fenced code")
        res = eng.set_section("career-roadmap", "Decision", "Replaced decision body.")
        text = page.read_text()
        check("section body replaced", "Replaced decision body." in text)
        check("heading preserved", "## Decision" in text)
        check("other sections intact", "## Table" in text and "## Code" in text)
        check("fenced bash comment not treated as a heading",
              'echo "career roadmap"' in text and "# not a heading" in text)
        # Duplicate headings must refuse: a page with two '## Notes' sections.
        (tmp / "wiki" / "concepts" / "twice.md").write_text(
            "# Twice\n\n## Notes\n\nfirst\n\n## Notes\n\nsecond\n", encoding="utf-8")
        raises("duplicate heading refused",
               lambda: eng.set_section("twice", "Notes", "x"),
               contains="appears 2 times")
        check("duplicate-heading page untouched",
              (tmp / "wiki" / "concepts" / "twice.md").read_text().count("## Notes") == 2)

        print("\n[14] metacharacters round-trip byte-identically")
        special = r"backslash \1 and \g<0>, ampersand & <tag>, em dash —, quote ’, C:\Users"
        eng.replace("career-roadmap", "Replaced decision body.", special, confirm=True)
        check("metacharacters written verbatim", special in page.read_text())

        print("\n[15] frontmatter surgery never invents or corrupts blocks")
        root_no_fm = tmp / "wiki" / "concepts" / "nofm.md"
        root_no_fm.write_text("# No FM\n\nbody\n", encoding="utf-8")
        raises("set_frontmatter on a page without frontmatter refused",
               lambda: eng.set_frontmatter("nofm", "status", "active"),
               contains="no frontmatter")
        check("no frontmatter block invented", root_no_fm.read_text().startswith("# No FM"))
        # index.md has no frontmatter either: a bump must not create one.
        before_index = (tmp / "index.md").read_text()
        eng.insert_at("index", "- [[career-roadmap]]", "- [[portfolio-data]]")
        check("index.md gained no frontmatter block",
              not (tmp / "index.md").read_text().startswith("---"),
              (tmp / "index.md").read_text()[:40])
        # A block list must not be flattened into a scalar.
        (tmp / "wiki" / "concepts" / "blocklist.md").write_text(
            "---\ntitle: B\nsources:\n  - one\n  - two\n---\n\n# B\n", encoding="utf-8")
        raises("block list refuses scalar coercion",
               lambda: eng.set_frontmatter("blocklist", "sources", "three"),
               contains="block list")
        check("block list intact",
              "- one" in (tmp / "wiki" / "concepts" / "blocklist.md").read_text())

        print("\n[16] the secret guard applies to inserted text only")
        # A page that legitimately discusses key formats must stay editable...
        (tmp / "wiki" / "concepts" / "secrets.md").write_text(
            "# Secrets\n\nNever paste a key: AKIA-shaped strings are refused.\n",
            encoding="utf-8")
        res = eng.replace("secrets", "Never paste a key",
                          "Never commit a key")
        check("a page discussing key formats is editable",
              "Never commit a key" in (tmp / "wiki" / "concepts" / "secrets.md").read_text())
        # ...but inserting an actual key is refused.
        raises("secret-shaped insert refused",
               lambda: eng.replace("secrets", "Never commit a key",
                                   "key AKIAIOSFODNN7EXAMPLE"),
               contains="secret")
        check("page clean after refusal",
              "AKIAIOSFODNN7EXAMPLE" not in (tmp / "wiki" / "concepts" / "secrets.md").read_text())

        print("\n[17] CRLF and BOM are preserved byte-for-byte")
        crlf = tmp / "wiki" / "concepts" / "crlf.md"
        crlf.write_bytes(b"# CRLF\r\n\r\nline one\r\nline two\r\n")
        eng.replace("crlf", "line two", "LINE TWO")
        data = crlf.read_bytes()
        check("all CRLF endings preserved", data.count(b"\r\n") == 4 and b"\n" not in data.replace(b"\r\n", b""),
              repr(data))
        bom = tmp / "wiki" / "concepts" / "bom.md"
        bom.write_bytes(b"\xef\xbb\xbf# BOM\r\n\r\nbody\r\n")
        eng.replace("bom", "body", "BODY")
        check("BOM retained at byte 0", bom.read_bytes().startswith(b"\xef\xbb\xbf"),
              repr(bom.read_bytes()[:6]))
        check("BOM page body replaced", b"BODY" in bom.read_bytes())

        print("\n[18] hygiene: no lock or temp residue inside the wiki")
        leftovers = sorted(p.name for p in tmp.rglob("*")
                           if p.is_file() and (p.name.endswith(".lock") or p.name.startswith("~hwiki-")))
        check("no lock/temp files under the wiki root", leftovers == [], repr(leftovers))

        print("\n[19] create / move / delete round-trip")
        res = eng.create("wiki/concepts/brand-new", "# Brand New\n\nbody\n",
                         frontmatter={"title": "Brand New", "type": "concept"})
        created = tmp / "wiki" / "concepts" / "brand-new.md"
        check("create wrote the file", created.is_file())
        check("create emitted frontmatter", created.read_text().startswith("---\ntitle: Brand New"))
        raises("create refuses an existing page",
               lambda: eng.create("wiki/concepts/brand-new", "x"), contains="already exists")
        h = sha(created)
        res = eng.move("brand-new", "wiki/entities/brand-new", confirm=True, expect_sha256=h)
        moved = tmp / "wiki" / "entities" / "brand-new.md"
        check("move relocated the file", moved.is_file() and not created.exists())
        check("move reports links to fix", isinstance(res.extra.get("links_to_fix"), list))
        h = sha(moved)
        res = eng.delete("wiki/entities/brand-new", confirm=True, expect_sha256=h)
        check("delete removed the file", not moved.exists())

        print("\n[20] pagination metadata on a large page")
        big = tmp / "wiki" / "concepts" / "big.md"
        big.write_text("# Big\n\n" + ("x" * 200_000), encoding="utf-8")
        res = eng.append("big", "tail")
        check("large page edited", big.read_text().endswith("tail\n"))
        check("edit ceiling above the corpus max", MAX_PAGE_BYTES > 200_000)

        print(f"\n{'=' * 58}\n  {PASS} passed, {FAIL} failed\n{'=' * 58}")
        return 1 if FAIL else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
