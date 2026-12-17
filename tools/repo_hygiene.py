#!/usr/bin/env python3
"""Deterministic static verification harness for kincsem-labs/Sage.

Stdlib-only, no network, no writes; same tree always yields the same result.
Complements the pytest suite (.github/workflows/tests.yml runs ``pytest -q``);
tests/test_repo_hygiene.py executes the checks below on every CI run so a
violation fails the suite instead of hiding in review.

Usage:
    python3 tools/repo_hygiene.py [--json]

Exit codes: 0 = clean, 1 = violation(s) found, 2 = internal error.
See tools/HARNESS.md for what each check guards and how to wire new ones.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS_FILES = ("requirements.txt", "requirements-dev.txt")
FENCE = "```"
PIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?==[^=\s]+$")
INCLUDE_RE = re.compile(r"^-r\s+[A-Za-z0-9._/-]+$")


def iter_md_files(root: Path):
    for rel in sorted(p.relative_to(root).as_posix() for p in root.rglob("*.md")):
        # vendored trees and local scratch never participate
        if rel.startswith(("node_modules/", ".venv/", "venv/", ".git/")):
            continue
        yield root / rel


def check_requirements_pins(root: Path):
    """Every requirement line must be an exact == pin (extras allowed) or -r include."""
    findings = []
    seen: set[str] = set()

    def walk(rel: str) -> None:
        path = root / rel
        if rel in seen or not path.is_file():
            return
        seen.add(rel)
        text = path.read_text(encoding="utf-8")
        for lineno, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if INCLUDE_RE.match(line):
                walk(line.split(None, 1)[1].strip())
                continue
            if not PIN_RE.match(line):
                findings.append(
                    "%s:%d: not an exact == pin or -r include: %r" % (rel, lineno, line)
                )

    for name in REQUIREMENTS_FILES:
        walk(name)
    return findings


def _fence_findings(root: Path, rel: str, text: str):
    findings = []
    open_lang = None
    open_lineno = None
    empties = []
    cur_empty = False
    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if stripped.startswith(FENCE):
            if open_lang is None:
                open_lang = stripped[3:].strip() or "(none)"
                open_lineno = lineno
                cur_empty = True
            else:
                if cur_empty:
                    empties.append(lineno)
                open_lang = None
                open_lineno = None
        elif open_lang is not None and stripped:
            cur_empty = False
    if open_lang is not None:
        findings.append("%s: unclosed ``` fence opened at line %d" % (rel, open_lineno))
    for lineno in empties:
        findings.append("%s:%d: empty fenced block" % (rel, lineno))
    return findings


def check_markdown_fences(root: Path):
    """Balanced, non-empty code fences in tracked markdown (Quartz/Pages render)."""
    findings = []
    checked = 0
    for path in iter_md_files(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        checked += 1
        findings.extend(_fence_findings(root, rel, text))
    return findings, checked


def check_conftest_env_gate(root: Path):
    """tests/conftest.py must force the no-auth gate BEFORE importing app.*.

    Tests must never inherit the local .env password; boot fails closed on an
    empty password unless SAGE_ALLOW_NO_AUTH is opted into. If an app import
    moved above the os.environ assignments, Settings would see developer
    credentials mid-suite.
    """
    path = root / "tests" / "conftest.py"
    if not path.is_file():
        return ["tests/conftest.py: missing"]
    lines = path.read_text(encoding="utf-8").splitlines()
    pw_line = allow_line = app_import_line = None
    for idx, raw in enumerate(lines, 1):
        stripped = raw.strip()
        if pw_line is None and 'SAGE_PASSWORD' in stripped and 'os.environ' in stripped:
            pw_line = idx
        if allow_line is None and 'SAGE_ALLOW_NO_AUTH' in stripped and 'os.environ' in stripped:
            allow_line = idx
        if app_import_line is None and re.match(r"^(from|import)\s+app(\.|\s|$)", stripped):
            app_import_line = idx
    findings = []
    if pw_line is None:
        findings.append("tests/conftest.py: no os.environ['SAGE_PASSWORD'] assignment")
    if allow_line is None:
        findings.append("tests/conftest.py: no os.environ['SAGE_ALLOW_NO_AUTH'] assignment")
    if app_import_line is None:
        findings.append("tests/conftest.py: no app.* import found; gate-order check stale")
    if pw_line is not None and app_import_line is not None and pw_line > app_import_line:
        findings.append(
            "tests/conftest.py: SAGE_PASSWORD forced at line %d AFTER app import at line %d"
            % (pw_line, app_import_line)
        )
    if allow_line is not None and app_import_line is not None and allow_line > app_import_line:
        findings.append(
            "tests/conftest.py: SAGE_ALLOW_NO_AUTH forced at line %d AFTER app import at line %d"
            % (allow_line, app_import_line)
        )
    return findings


CHECKS = {
    "requirements-pins": check_requirements_pins,
    "markdown-fences": check_markdown_fences,
    "conftest-env-gate": check_conftest_env_gate,
}


def run_all(root: Path):
    results = {}
    for name in sorted(CHECKS):
        findings = CHECKS[name](root)
        if isinstance(findings, tuple):  # (findings, extra_info)
            findings, extra = findings
            results[name] = {"status": "ok" if not findings else "fail",
                             "findings": findings, "files_checked": extra}
        else:
            results[name] = {"status": "ok" if not findings else "fail",
                             "findings": findings}
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(ROOT), help="repository root (default: auto)")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        results = run_all(root)
    except OSError as exc:
        print("repo_hygiene: internal error: %s" % exc, file=sys.stderr)
        return 2
    bad = {name: r for name, r in results.items() if r["status"] != "ok"}
    if args.json:
        print(json.dumps({"root": str(root), "results": results}, indent=2, sort_keys=True))
    else:
        for name in sorted(results):
            res = results[name]
            mark = "PASS" if res["status"] == "ok" else "FAIL"
            detail = ""
            if res["status"] != "ok":
                detail = " (%d finding%s)" % (len(res["findings"]), "" if len(res["findings"]) == 1 else "s")
            elif "files_checked" in res:
                detail = " (%d files)" % res["files_checked"]
            print("%s %s%s" % (mark, name, detail))
            for finding in res["findings"]:
                print("  - %s" % finding)
        print("verdict: %s" % ("CLEAN" if not bad else "DIRTY"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())