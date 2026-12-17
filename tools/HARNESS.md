# Verification harness

Static hygiene checks for the Sage repo. Stdlib-only, deterministic: same tree
always yields the same verdict. Runs in under a second; no network, no writes.

## Run it

```sh
python3 tools/repo_hygiene.py          # human-readable PASS/FAIL + findings
python3 tools/repo_hygiene.py --json   # machine-readable
```

Exit codes: `0` clean, `1` violations found, `2` internal error.

## How it is enforced

CI (`.github/workflows/tests.yml`) runs `python -m pytest -q` on every PR and
push to main. `tests/test_repo_hygiene.py` executes this harness as part of
that suite, so a violation fails CI with no workflow changes needed. The test
module also proves each checker can fail (dirty-tree self-check) and that the
verdict JSON is stable across repeated runs.

## Checks

| check | guards |
| --- | --- |
| `requirements-pins` | every requirement line is an exact `==` pin (extras allowed) or an `-r` include; follows the bump policy in `requirements.txt` comments |
| `markdown-fences` | balanced, non-empty code fences in tracked markdown — broken fences render as garbage on Pages/quartz |
| `conftest-env-gate` | `tests/conftest.py` forces `SAGE_PASSWORD=""` / `SAGE_ALLOW_NO_AUTH=true` *before* importing `app.*`, so tests never inherit local credentials |

Adding a check: implement `check_<name>(root) -> list[str]` returning one
finding per violation, register it in `CHECKS`, and it is automatically covered
by the pytest bridge. Keep checks pure-static so CI stays deterministic.