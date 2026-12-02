"""SQLite schema, connection policy and repository operations."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_days (
    quota_day TEXT PRIMARY KEY,
    daily_limit INTEGER NOT NULL CHECK (daily_limit >= 0)
);

CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    client_key TEXT NOT NULL,
    prompt_hash TEXT NOT NULL CHECK (length(prompt_hash) = 64),
    quota_day TEXT NOT NULL REFERENCES quota_days(quota_day),
    accepted_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('accepted', 'succeeded', 'failed')),
    result TEXT,
    error TEXT,
    UNIQUE (user_id, client_key),
    CHECK (
        (state = 'accepted' AND result IS NULL AND error IS NULL)
        OR (state = 'succeeded' AND result IS NOT NULL AND error IS NULL)
        OR (state = 'failed' AND result IS NULL AND error IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_requests_user_quota_day
    ON requests(user_id, quota_day);

CREATE TABLE IF NOT EXISTS usage_events (
    request_id TEXT PRIMARY KEY
        REFERENCES requests(request_id) ON DELETE RESTRICT,
    accepted_at TEXT NOT NULL,
    credits INTEGER NOT NULL CHECK (credits = 1)
);

CREATE TRIGGER IF NOT EXISTS usage_events_reject_update
BEFORE UPDATE ON usage_events
BEGIN
    SELECT RAISE(ABORT, 'usage_events are immutable');
END;

CREATE TRIGGER IF NOT EXISTS usage_events_reject_delete
BEFORE DELETE ON usage_events
BEGIN
    SELECT RAISE(ABORT, 'usage_events are immutable');
END;
"""


class Database:
    """Own SQLite connections while keeping transactions caller-controlled."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def connect(self) -> sqlite3.Connection:
        """Open one configured SQLite connection."""

        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)

        connection = sqlite3.connect(
            str(self.path),
            timeout=1.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA busy_timeout = 1000")
        return connection

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        """Close a connection and roll back any unfinished transaction."""

        connection = self.connect()
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        """Create the schema without changing existing records."""

        with self.session() as connection:
            connection.executescript(SCHEMA)

    @staticmethod
    def get_or_create_quota_day(
        connection: sqlite3.Connection,
        *,
        quota_day: str,
        daily_limit: int,
    ) -> int:
        """Return the first limit stored for a UTC quota day."""

        connection.execute(
            """
            INSERT INTO quota_days (quota_day, daily_limit)
            VALUES (?, ?)
            ON CONFLICT (quota_day) DO NOTHING
            """,
            (quota_day, daily_limit),
        )
        row = connection.execute(
            "SELECT daily_limit FROM quota_days WHERE quota_day = ?",
            (quota_day,),
        ).fetchone()
        if row is None:
            raise RuntimeError("quota day could not be loaded")
        return int(row["daily_limit"])

    @staticmethod
    def get_request(
        connection: sqlite3.Connection,
        *,
        user_id: str,
        client_key: str,
    ) -> sqlite3.Row | None:
        """Find a request by its user-scoped idempotency key."""

        return connection.execute(
            """
            SELECT request_id, user_id, client_key, prompt_hash, quota_day,
                   accepted_at, state, result, error
            FROM requests
            WHERE user_id = ? AND client_key = ?
            """,
            (user_id, client_key),
        ).fetchone()

    @staticmethod
    def insert_request(
        connection: sqlite3.Connection,
        *,
        request_id: str,
        user_id: str,
        client_key: str,
        prompt_hash: str,
        quota_day: str,
        accepted_at: str,
    ) -> None:
        """Insert a newly accepted request."""

        connection.execute(
            """
            INSERT INTO requests (
                request_id, user_id, client_key, prompt_hash, quota_day,
                accepted_at, state, result, error
            )
            VALUES (?, ?, ?, ?, ?, ?, 'accepted', NULL, NULL)
            """,
            (
                request_id,
                user_id,
                client_key,
                prompt_hash,
                quota_day,
                accepted_at,
            ),
        )

    @staticmethod
    def insert_usage_event(
        connection: sqlite3.Connection,
        *,
        request_id: str,
        accepted_at: str,
    ) -> None:
        """Append the immutable one-credit evidence for an admission."""

        connection.execute(
            """
            INSERT INTO usage_events (request_id, accepted_at, credits)
            VALUES (?, ?, 1)
            """,
            (request_id, accepted_at),
        )

    @staticmethod
    def count_usage(
        connection: sqlite3.Connection,
        *,
        user_id: str,
        quota_day: str,
    ) -> int:
        """Count durable charges for one user and quota day."""

        row = connection.execute(
            """
            SELECT COUNT(*) AS consumed
            FROM usage_events AS usage
            JOIN requests AS request
              ON request.request_id = usage.request_id
            WHERE request.user_id = ? AND request.quota_day = ?
            """,
            (user_id, quota_day),
        ).fetchone()
        if row is None:
            raise RuntimeError("usage count could not be loaded")
        return int(row["consumed"])

    def read_usage_snapshot(
        self,
        *,
        user_id: str,
        quota_day: str,
        configured_limit: int,
    ) -> tuple[int, int]:
        """Persist the day's policy and read usage in one transaction."""

        with self.session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            daily_limit = self.get_or_create_quota_day(
                connection,
                quota_day=quota_day,
                daily_limit=configured_limit,
            )
            consumed = self.count_usage(
                connection,
                user_id=user_id,
                quota_day=quota_day,
            )
        return daily_limit, consumed

    @staticmethod
    def update_request_outcome(
        connection: sqlite3.Connection,
        *,
        request_id: str,
        state: str,
        result: str | None = None,
        error: str | None = None,
    ) -> bool:
        """Record one terminal result for a currently accepted request."""

        if state == "succeeded":
            if result is None or error is not None:
                raise ValueError("a successful outcome requires only a result")
        elif state == "failed":
            if error is None or result is not None:
                raise ValueError("a failed outcome requires only an error")
        else:
            raise ValueError("terminal state must be 'succeeded' or 'failed'")

        cursor = connection.execute(
            """
            UPDATE requests
            SET state = ?, result = ?, error = ?
            WHERE request_id = ? AND state = 'accepted'
            """,
            (state, result, error, request_id),
        )
        return cursor.rowcount == 1
