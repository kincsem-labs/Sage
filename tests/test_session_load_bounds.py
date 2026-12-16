from __future__ import annotations

"""SAGE-PERF-05 residual slice: GET /api/sessions/{id} message bounds.

The retrieval-caches batch (#50) covered PERF-01, bounded /excerpts paging,
and the load_full N+1 fix, deliberately leaving message loading untouched.
These pins lock the additive ?limit / ?since bounds on the session payload.
"""

import pytest

from app.services.sessions import SessionService


def _msg_ids(payload: dict) -> list[str]:
    """Message ids from load_full output; entries are Message models at the
    service layer and plain dicts after JSON serialization."""
    return [m["id"] if isinstance(m, dict) else m.id for m in payload["messages"]]


@pytest.fixture
def four_message_session(conn, settings):
    sessions = SessionService(conn, settings)
    session = sessions.create(goal="learn fractions", file_ids=[])
    for i in range(4):
        conn.execute(
            "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
            " VALUES (?, ?, 'user', 'text', ?, 0, ?)",
            (f"m{i}", session.id, f"message {i}", f"2026-12-16T00:00:{i:02d}.000Z"),
        )
    conn.commit()
    return sessions, session


class TestLoadFullBounds:
    def test_default_payload_is_complete_and_reports_total(self, four_message_session):
        sessions, session = four_message_session
        full = sessions.load_full(session.id)
        assert _msg_ids(full) == ["m0", "m1", "m2", "m3"]
        assert full["messages_total"] == 4

    def test_limit_returns_most_recent_window_in_order(self, four_message_session):
        sessions, session = four_message_session
        bounded = sessions.load_full(session.id, limit=2)
        assert _msg_ids(bounded) == ["m2", "m3"]
        assert bounded["messages_total"] == 4

    def test_since_cursor_returns_only_later_messages(self, four_message_session):
        sessions, session = four_message_session
        delta = sessions.load_full(session.id, since="m1")
        assert _msg_ids(delta) == ["m2", "m3"]
        combo = sessions.load_full(session.id, since="m0", limit=1)
        # limit bounds to the most recent window after the cursor
        assert _msg_ids(combo) == ["m3"]

    def test_since_tie_breaks_on_rowid_not_timestamp_alone(self, conn, settings):
        sessions = SessionService(conn, settings)
        session = sessions.create(goal="tie test", file_ids=[])
        same_ts = "2026-12-16T00:00:00.000Z"
        for msg_id in ("t0", "t1", "t2"):
            conn.execute(
                "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
                " VALUES (?, ?, 'user', 'text', 'x', 0, ?)",
                (msg_id, session.id, same_ts),
            )
        conn.commit()
        delta = sessions.load_full(session.id, since="t1")
        assert _msg_ids(delta) == ["t2"]

    def test_partial_markers_stay_hidden_under_bounds(self, conn, settings):
        sessions = SessionService(conn, settings)
        session = sessions.create(goal="markers", file_ids=[])
        for i in range(2):
            conn.execute(
                "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
                " VALUES (?, ?, 'user', 'text', ?, 0, ?)",
                (f"v{i}", session.id, f"visible {i}", f"2026-12-16T00:00:0{i}.000Z"),
            )
        conn.execute(
            "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
            " VALUES ('p0', ?, 'assistant', 'text', '', 1, '2026-12-16T00:00:09.000Z')",
            (session.id,),
        )
        conn.commit()
        full = sessions.load_full(session.id, limit=10)
        assert full["messages_total"] == 2
        assert all(i != "p0" for i in _msg_ids(full))

    def test_unknown_cursor_raises_not_found(self, four_message_session):
        sessions, session = four_message_session
        with pytest.raises(Exception) as exc_info:
            sessions.load_full(session.id, since="ghost")
        assert getattr(exc_info.value, "status_code", None) == 404


class TestSessionGetEndpoint:
    @pytest.fixture
    def seeded(self, client, conn, settings):
        sessions = SessionService(conn, settings)
        session = sessions.create(goal="endpoint bounds", file_ids=[])
        for i in range(3):
            conn.execute(
                "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
                " VALUES (?, ?, 'user', 'text', ?, 0, ?)",
                (f"e{i}", session.id, f"endpoint message {i}", f"2026-12-16T00:00:0{i}.000Z"),
            )
        conn.commit()
        return session

    def test_bare_get_is_back_compatible(self, seeded, client):
        body = client.get(f"/api/sessions/{seeded.id}").json()
        assert [m["id"] for m in body["messages"]] == ["e0", "e1", "e2"]
        assert body["messages_total"] == 3

    def test_endpoint_accepts_limit(self, seeded, client):
        bounded = client.get(f"/api/sessions/{seeded.id}", params={"limit": 1}).json()
        assert [m["id"] for m in bounded["messages"]] == ["e2"]
        assert bounded["messages_total"] == 3

    def test_endpoint_accepts_since_delta(self, seeded, client):
        delta = client.get(f"/api/sessions/{seeded.id}", params={"since": "e0"}).json()
        assert [m["id"] for m in delta["messages"]] == ["e1", "e2"]

    def test_bad_params_rejected(self, seeded, client):
        assert client.get(
            f"/api/sessions/{seeded.id}", params={"limit": 0}
        ).status_code == 422
        assert client.get(
            f"/api/sessions/{seeded.id}", params={"since": "nope"}
        ).status_code == 404