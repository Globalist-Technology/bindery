"""Durable buffer for inbound changes, in the gate's own PostgreSQL database.

A webhook is written here before the gate answers the remote system, so it survives
a Redis restart or an Odoo outage. Rows are delivered to Odoo as pending inbound
bindery.event records, then kept for `retention_days` for inspection. The inbox is
a transit area: the sync state (bindings, events, outcomes) lives only in Odoo.
"""
from contextlib import contextmanager
from typing import Any, ContextManager, Iterator, Protocol

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SCHEMA = """
CREATE TABLE IF NOT EXISTS bindery_inbox (
    id              bigserial PRIMARY KEY,
    backend_code    text        NOT NULL,
    source          text        NOT NULL CHECK (source IN ('webhook', 'api')),
    received_at     timestamptz NOT NULL DEFAULT now(),
    headers         jsonb       NOT NULL DEFAULT '{}',
    body            bytea,
    changes         jsonb,
    state           text        NOT NULL DEFAULT 'received'
                    CHECK (state IN ('received', 'parsed', 'delivered', 'rejected')),
    attempts        integer     NOT NULL DEFAULT 0,
    last_error      text,
    last_attempt_at timestamptz,
    delivered_at    timestamptz,
    odoo_event_ids  jsonb
);
CREATE INDEX IF NOT EXISTS bindery_inbox_due_idx
    ON bindery_inbox (received_at) WHERE state IN ('received', 'parsed');
CREATE INDEX IF NOT EXISTS bindery_inbox_purge_idx
    ON bindery_inbox (received_at) WHERE state IN ('delivered', 'rejected');
"""

# Not worth keeping, and not needed to authenticate a webhook later.
DROPPED_HEADERS = {'cookie', 'proxy-authorization'}


def keep_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items() if k.lower() not in DROPPED_HEADERS}


class ClaimedRow(Protocol):
    id: int
    backend_code: str
    headers: dict[str, str]
    body: bytes | None
    changes: list[dict] | None

    def save_changes(self, changes: list[dict]) -> None: ...
    def deliver(self, event_ids: list[int]) -> None: ...
    def reject(self, error: str) -> None: ...
    def fail(self, error: str) -> None: ...


class InboxStore(Protocol):
    def add(self, backend_code: str, source: str, headers: dict, body: bytes | None,
            changes: list[dict] | None = None) -> int: ...
    def save_changes(self, inbox_id: int, changes: list[dict]) -> None: ...
    def reject(self, inbox_id: int, error: str) -> None: ...
    def claim(self, inbox_id: int) -> ContextManager[ClaimedRow | None]: ...
    def due(self, min_age_seconds: int, limit: int) -> list[int]: ...
    def purge(self, retention_days: int) -> int: ...


class _PgClaimedRow:
    def __init__(self, conn: psycopg.Connection, row: dict[str, Any]):
        self._conn = conn
        self.id = row['id']
        self.backend_code = row['backend_code']
        self.headers = row['headers'] or {}
        self.body = bytes(row['body']) if row['body'] is not None else None
        self.changes = row['changes']

    def save_changes(self, changes):
        self.changes = changes
        self._conn.execute(
            "UPDATE bindery_inbox SET changes = %s, state = 'parsed' WHERE id = %s", (Jsonb(changes), self.id),
        )

    def deliver(self, event_ids):
        self._conn.execute(
            "UPDATE bindery_inbox SET state = 'delivered', delivered_at = now(), odoo_event_ids = %s,"
            " attempts = attempts + 1, last_attempt_at = now(), last_error = NULL WHERE id = %s",
            (Jsonb(event_ids), self.id),
        )

    def reject(self, error):
        self._conn.execute(
            "UPDATE bindery_inbox SET state = 'rejected', last_error = %s,"
            " attempts = attempts + 1, last_attempt_at = now() WHERE id = %s",
            (error, self.id),
        )

    def fail(self, error):
        self._conn.execute(
            "UPDATE bindery_inbox SET last_error = %s, attempts = attempts + 1, last_attempt_at = now() WHERE id = %s",
            (error, self.id),
        )


class Inbox:
    """PostgreSQL implementation. One short connection per operation."""

    def __init__(self, dsn: str):
        self.dsn = dsn

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.dsn, row_factory=dict_row)

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(SCHEMA)

    def add(self, backend_code, source, headers, body, changes=None):
        with self._connect() as conn:
            row = conn.execute(
                "INSERT INTO bindery_inbox (backend_code, source, headers, body, changes, state)"
                " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    backend_code, source, Jsonb(headers), body,
                    Jsonb(changes) if changes is not None else None,
                    'parsed' if changes is not None else 'received',
                ),
            ).fetchone()
            return row['id']

    def save_changes(self, inbox_id, changes):
        with self._connect() as conn:
            conn.execute(
                "UPDATE bindery_inbox SET changes = %s, state = 'parsed' WHERE id = %s AND state = 'received'",
                (Jsonb(changes), inbox_id),
            )

    def reject(self, inbox_id, error):
        with self._connect() as conn:
            conn.execute(
                "UPDATE bindery_inbox SET state = 'rejected', last_error = %s, last_attempt_at = now()"
                " WHERE id = %s AND state IN ('received', 'parsed')",
                (error, inbox_id),
            )

    @contextmanager
    def claim(self, inbox_id) -> Iterator[_PgClaimedRow | None]:
        """Lock one undelivered row for the duration of the block; None if delivered, rejected or locked."""
        with self._connect() as conn, conn.transaction():
            row = conn.execute(
                "SELECT id, backend_code, headers, body, changes FROM bindery_inbox"
                " WHERE id = %s AND state IN ('received', 'parsed') FOR UPDATE SKIP LOCKED",
                (inbox_id,),
            ).fetchone()
            yield _PgClaimedRow(conn, row) if row else None

    def due(self, min_age_seconds, limit):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM bindery_inbox WHERE state IN ('received', 'parsed')"
                " AND received_at < now() - make_interval(secs => %s)"
                " AND (last_attempt_at IS NULL OR last_attempt_at < now() - make_interval(secs => %s))"
                " ORDER BY id LIMIT %s",
                (min_age_seconds, min_age_seconds, limit),
            ).fetchall()
            return [row['id'] for row in rows]

    def purge(self, retention_days):
        with self._connect() as conn:
            return conn.execute(
                "DELETE FROM bindery_inbox WHERE state IN ('delivered', 'rejected')"
                " AND received_at < now() - make_interval(days => %s)",
                (retention_days,),
            ).rowcount

    def get(self, inbox_id) -> dict | None:
        """For inspection and tests."""
        with self._connect() as conn:
            return conn.execute("SELECT * FROM bindery_inbox WHERE id = %s", (inbox_id,)).fetchone()

