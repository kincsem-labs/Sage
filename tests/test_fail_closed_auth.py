"""SEC-001 regressions: Sage must fail closed at boot when no password is set.

Before the guard, an empty SAGE_PASSWORD disabled AuthMiddleware entirely and
the app served the full API (including /api/update) unauthenticated on whatever
bind address the deploy picked. These tests pin the three required behaviors:

1. empty password -> boot raises AuthNotConfiguredError (refuse, don't serve)
2. SAGE_ALLOW_NO_AUTH=true -> boots anyway, with a loud warning
3. a normal password -> boot unaffected, gate still enforced
"""
from __future__ import annotations

import logging
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.security import AuthNotConfiguredError

REPO_ROOT = str(__import__("pathlib").Path(__file__).resolve().parents[1])


def _base_settings(tmp_path, **overrides) -> Settings:
    kwargs = dict(
        data_dir=tmp_path / "data",
        api_key="test-key",
        api_url="http://127.0.0.1:9/v1",
        model="test-model",
        streaming=True,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def test_empty_password_boot_refuses_without_opt_in(tmp_path):
    settings = _base_settings(tmp_path, sage_password="", sage_allow_no_auth=False)
    with pytest.raises(AuthNotConfiguredError) as excinfo:
        create_app(settings)
    msg = str(excinfo.value)
    assert "SAGE_PASSWORD" in msg
    assert "SAGE_ALLOW_NO_AUTH" in msg  # error must name the escape hatch


def test_whitespace_only_password_is_treated_as_empty(tmp_path):
    settings = _base_settings(tmp_path, sage_password="   ", sage_allow_no_auth=False)
    with pytest.raises(AuthNotConfiguredError):
        create_app(settings)


def test_allow_no_auth_boots_with_loud_warning(tmp_path, caplog):
    settings = _base_settings(tmp_path, sage_password="", sage_allow_no_auth=True)
    with caplog.at_level(logging.WARNING, logger="app"):
        app = create_app(settings)
    assert app is not None
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    joined = "\n".join(warnings)
    assert "SAGE_ALLOW_NO_AUTH" in joined
    assert "WITHOUT authentication" in joined


def test_normal_password_boot_unaffected(tmp_path):
    settings = _base_settings(
        tmp_path, sage_password="correct-horse-battery", sage_allow_no_auth=False
    )
    app = create_app(settings)
    with TestClient(app) as c:
        # open path stays open, gated path stays gated
        assert c.get("/api/health").status_code == 200
        assert c.get("/api/sessions", follow_redirects=False).status_code == 401


def _run_boot_subprocess(env_overrides: dict, data_dir: str) -> subprocess.CompletedProcess:
    """Boot attempt in a clean interpreter: uvicorn resolves app.main:app."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SAGE_")}
    env.update(
        {
            "DATA_DIR": data_dir,
            "PYTHONPATH": REPO_ROOT,
            "API_KEY": "test-key",
            "MODEL": "test-model",
            "API_URL": "http://127.0.0.1:9/v1",
            "SAGE_PASSWORD": "",
        }
    )
    env.update(env_overrides)
    code = (
        "import app.main as m; app_obj = m.app;"
        "print('BOOT_OK', type(app_obj).__name__)"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_subprocess_boot_fails_closed_without_password(tmp_path):
    result = _run_boot_subprocess({}, str(tmp_path / "data"))
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "AuthNotConfiguredError" in combined
    assert "SAGE_PASSWORD" in combined


def test_subprocess_boot_honors_allow_no_auth_with_warning(tmp_path):
    result = _run_boot_subprocess({"SAGE_ALLOW_NO_AUTH": "true"}, str(tmp_path / "data"))
    assert result.returncode == 0, result.stderr
    assert "BOOT_OK" in result.stdout
    assert "WITHOUT authentication" in result.stderr + result.stdout


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("gate_expected", [True, False])
def test_live_http_probe_before_and_after_guard(gate_expected, tmp_path):
    """Spin uvicorn on a throwaway 127.0.0.1 port and curl it.

    gate_expected=True  -> real password set: unauthenticated /api/sessions 401s
    gate_expected=False -> SAGE_ALLOW_NO_AUTH=true: unauthenticated requests pass
    The pre-guard behavior (empty password serving everything) can no longer
    occur: without either variable the process refuses to boot at all.
    """
    proc = None
    try:
        port = _free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("SAGE_")}
        env.update(
            {
                "DATA_DIR": str(tmp_path / "data"),
                "PYTHONPATH": REPO_ROOT,
                "API_KEY": "test-key",
                "MODEL": "test-model",
                "API_URL": "http://127.0.0.1:9/v1",
                "SAGE_PASSWORD": "",
            }
        )
        if gate_expected:
            env["SAGE_PASSWORD"] = "***"
        else:
            env["SAGE_ALLOW_NO_AUTH"] = "true"
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "app.main:app",
                "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
            ],
            cwd=REPO_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.time() + 60
        last_err = None
        while time.time() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                pytest.fail(f"server exited early ({proc.returncode}):\n{out}")
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/health", timeout=2
                ) as resp:
                    assert resp.status == 200
                    break
            except Exception as err:  # noqa: BLE001 - retry until up
                last_err = err
                time.sleep(0.5)
        else:
            pytest.fail(f"server never came up: {last_err}")

        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/sessions")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status = resp.status
        except urllib.error.HTTPError as err:
            status = err.code
        expected = 401 if gate_expected else 200
        assert status == expected, f"unauthenticated /api/sessions -> {status}"
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)