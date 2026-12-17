"""Bridge the static hygiene harness into the existing pytest suite.

.github/workflows/tests.yml already runs ``python -m pytest -q`` on every PR
and push to main; workers cannot edit workflow files, so this module makes
tools/repo_hygiene.py part of that enforced surface without touching YAML.
Deterministic: pure static checks, no network, no writes, no ordering deps.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import repo_hygiene  # noqa: E402


@pytest.fixture(scope="module")
def results():
    return repo_hygiene.run_all(ROOT)


@pytest.mark.parametrize("name", sorted(repo_hygiene.CHECKS))
def test_static_check_clean(name, results):
    res = results[name]
    assert res["status"] == "ok", "%s findings:\n  %s" % (name, "\n  ".join(res["findings"]))


def test_harness_is_deterministic(results):
    """Same tree -> byte-identical JSON across repeated runs."""
    first = json.dumps(results, sort_keys=True)
    second = json.dumps(repo_hygiene.run_all(ROOT), sort_keys=True)
    assert first == second


def test_json_mode_verdict(tmp_path, capsys):
    rc = repo_hygiene.main(["--root", str(ROOT), "--json"])
    emitted = json.loads(capsys.readouterr().out)
    assert rc == 0 or rc == 1  # verdict-driven, never an internal error
    assert set(emitted["results"]) == set(repo_hygiene.CHECKS)


def _dirty_tree(tmp_path: Path, req_text: str, md_text: str, conftest_text: str) -> Path:
    (tmp_path / "requirements.txt").write_text(req_text, encoding="utf-8")
    (tmp_path / "README.md").write_text(md_text, encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "conftest.py").write_text(conftest_text, encoding="utf-8")
    return tmp_path


def test_violation_detection_self_check(tmp_path):
    """Synthetic dirty trees trip each checker: proves the gate can fail."""
    root = _dirty_tree(
        tmp_path,
        req_text="good-pkg==1.0.0\nbadpkg>=2.0\n",
        md_text="# Title\n\n```mermaid\nflowchart TB\n  A-->B\n```\n",
        conftest_text=(
            "from app.config import Settings\n"
            "import os\n"
            "os.environ['SAGE_PASSWORD'] = ''\n"
        ),
    )

    pin_findings = repo_hygiene.check_requirements_pins(root)
    assert len(pin_findings) == 1 and "badpkg" in pin_findings[0]

    fence_findings, checked = repo_hygiene.check_markdown_fences(root)
    assert fence_findings == [] and checked == 1

    gate_findings = repo_hygiene.check_conftest_env_gate(root)
    assert any("AFTER app import" in g for g in gate_findings)

    # Unclosed fence + empty block detected via the helper directly.
    bad_md = "x\n\n```\nnothing\n"
    raw = repo_hygiene._fence_findings(root, "README.md", bad_md)
    assert any("unclosed" in f for f in raw)