"""Contract pins for the ValueError->HTTP error surface (audit item R-04).

The audit's verification memo claimed these routes emit {"detail": ...} bodies.
That claim was WRONG -- verified empirically 2026-12-16 against live routes:
every service ValueError routed through handle_value_error becomes
HTTPException(400), which register_exception_handlers intercepts and rewrites
into the canonical error ENVELOPE:

    {"error": {"code": "http_error", "message": <str>, "detail": null, "retryable": false}}

These pins lock that ACTUAL shape (structure strict, message content semantic)
so any future refactor of deps.handle_value_error or the HTTPException handler
that changes the wire format fails here first. The frontend workspace reads
this envelope; a silent reshuffle breaks live UI error rendering.

Scope note (R-04 full centralization deliberately NOT done): a GLOBAL
ValueError handler would also catch bare ValueErrors raised by services/files.py
on SECURITY paths (symlink refusal, path-escape rejection) at routes without a
wrapper today -- flipping those from 500 (on_unhandled) to 400 and changing
production error semantics. Centralization must land together with migrating
those paths to typed errors; tracked separately.
"""
from __future__ import annotations

import pytest


ENVELOPE_KEYS = {"code", "message", "detail", "retryable"}


def _assert_envelope(body: dict, *, contains: str | None = None) -> None:
    """Assert the canonical error-envelope shape pinned above."""
    assert isinstance(body, dict), f"body is not a JSON object: {body!r}"
    assert set(body.keys()) == {"error"}, f"top level must be exactly {{error}}: {list(body)}"
    err = body["error"]
    assert isinstance(err, dict)
    assert set(err.keys()) == ENVELOPE_KEYS, f"envelope keys changed: {sorted(err)}"
    assert err["code"] == "http_error"
    assert err["detail"] is None
    assert err["retryable"] is False
    assert isinstance(err["message"], str) and err["message"]
    if contains is not None:
        assert contains in err["message"], (
            f"expected {contains!r} in message, got {err['message']!r}"
        )


@pytest.fixture()
def fresh_session_id(client):
    r = client.post("/api/sessions", json={"goal": "learn algebra", "grounding_mode": "grounded"})
    assert r.status_code == 200, r.text
    j = r.json()
    sid = (j.get("session") or j).get("id")
    assert sid
    return sid


def test_advance_wrong_phase_returns_pinned_envelope(client, fresh_session_id):
    r = client.post(f"/api/sessions/{fresh_session_id}/advance")
    assert r.status_code == 400, r.text
    _assert_envelope(r.json(), contains="advance requires phase")


def test_continue_out_of_remediate_returns_pinned_envelope(client, fresh_session_id):
    r = client.post(f"/api/sessions/{fresh_session_id}/continue")
    assert r.status_code == 400, r.text
    _assert_envelope(r.json(), contains="continue requires phase")


def test_complete_with_nothing_completed_returns_pinned_envelope(client, fresh_session_id):
    r = client.post(f"/api/sessions/{fresh_session_id}/complete")
    assert r.status_code == 400, r.text
    _assert_envelope(r.json(), contains="completed topics")


def test_validation_error_maps_plain_strings_verbatim(client, monkeypatch):
    # ValidationError is the single choke point for wrapped routes since R-04:
    # whatever message the service raises must arrive verbatim in .message of
    # the pinned envelope (previously via deps.handle_value_error).
    from app.errors import ValidationError

    exc = ValidationError("verbatim-marker-123")
    assert exc.status_code == 400
    assert exc.code == "http_error"
    assert exc.message == "verbatim-marker-123"
    assert exc.detail is None
    assert exc.retryable is False


def test_validation_error_envelope_byte_identical_to_legacy_chain():
    # The legacy chain was HTTPException(400, str(exc)) -> on_http_error ->
    # _error_body("http_error", masked_message, None, False). ValidationError +
    # on_sage_error must produce exactly that body -- not merely same-shaped.
    from app.errors import _error_body, ValidationError

    msg = "advance requires phase 'teach', got 'quiz'"
    expected = _error_body("http_error", msg, None, False)
    exc = ValidationError(msg)
    actual = _error_body(exc.code, exc.message, exc.detail, exc.retryable)
    assert actual == expected


def test_review_grade_bad_outcome_keeps_http_exception_surface(client, fresh_session_id):
    # review.py grade validates outcome itself via HTTPException(400); same
    # envelope family, distinct validation origin -- pin both coexist stably.
    r = client.post(f"/api/sessions/{fresh_session_id}/review/x/grade", json={"outcome": "banana"})
    assert r.status_code == 400, r.text
    _assert_envelope(r.json(), contains="outcome must be one of")
