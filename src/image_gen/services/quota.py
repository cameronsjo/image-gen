"""Token bucket rate limiter backed by SQLite."""

from datetime import UTC, datetime

import aiosqlite
import structlog

from image_gen.config import Settings
from image_gen.models import QuotaStatus

logger = structlog.get_logger()


# Refill and decrement in one statement. SQLite allows one writer at a time across
# processes, so no caller can act on a token count another caller is changing.
# MAX(0, ...) and the CASE guard against a caller whose :now is older than the stored
# timestamp: it must neither drain the bucket nor move the timestamp back, which
# would let the same interval refill twice.
_CONSUME_SQL = """
UPDATE quota_buckets
SET tokens = refilled.tokens - 1,
    last_refill_at = CASE
        WHEN julianday(:now) > julianday(last_refill_at) THEN :now ELSE last_refill_at
    END
FROM (
    SELECT MIN(
        :max_tokens,
        tokens + MAX(0, (julianday(:now) - julianday(last_refill_at)) * 86400) * :refill_rate
    ) AS tokens
    FROM quota_buckets WHERE user_id = :user_id
) AS refilled
WHERE user_id = :user_id AND refilled.tokens >= 1
RETURNING tokens
"""


class QuotaService:
    """Token bucket rate limiter persisted in SQLite.

    Each user gets a bucket with max_tokens capacity that refills
    at refill_rate tokens per second.

    ``consume_token`` is atomic in SQL, so it stays correct when several
    coroutines, connections, or worker processes share the database file.
    """

    def __init__(self, db: aiosqlite.Connection, settings: Settings) -> None:
        self._db = db
        self._max_tokens = settings.quota_max_tokens
        self._refill_rate = settings.quota_refill_rate

    async def _get_or_create_bucket(self, user_id: str) -> tuple[float, datetime]:
        """Fetch the user's bucket, creating one at max capacity if missing."""
        cursor = await self._db.execute(
            "SELECT tokens, last_refill_at FROM quota_buckets WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()

        if row:
            return float(row["tokens"]), datetime.fromisoformat(row["last_refill_at"])

        now = datetime.now(UTC)
        # INSERT OR IGNORE so a first-touch race (e.g. get_status racing
        # consume_token for a brand-new user) can't hit the PK and raise
        # IntegrityError. Re-read afterwards in case a concurrent caller won.
        try:
            await self._db.execute(
                "INSERT OR IGNORE INTO quota_buckets (user_id, tokens, last_refill_at) "
                "VALUES (?, ?, ?)",
                (user_id, float(self._max_tokens), now.isoformat()),
            )
        finally:
            await self._db.commit()  # see consume_token
        cursor = await self._db.execute(
            "SELECT tokens, last_refill_at FROM quota_buckets WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        if row is None:  # pragma: no cover - INSERT OR IGNORE guarantees the row exists
            msg = "quota bucket missing immediately after INSERT OR IGNORE"
            raise RuntimeError(msg)
        return float(row["tokens"]), datetime.fromisoformat(row["last_refill_at"])

    def _refill(self, tokens: float, last_refill: datetime) -> tuple[float, datetime]:
        """Calculate refilled token count based on elapsed time."""
        now = datetime.now(UTC)
        # Another process may have stored a slightly later timestamp than our clock.
        elapsed = max(0.0, (now - last_refill).total_seconds())
        new_tokens = min(self._max_tokens, tokens + elapsed * self._refill_rate)
        return new_tokens, now

    async def consume_token(self, user_id: str) -> bool:
        """Atomically refill the bucket and consume one token. Returns True if granted."""
        # Seeds the row for a new user; the values read here are used only for logging.
        tokens, last_refill = await self._get_or_create_bucket(user_id)

        try:
            # execute_fetchall, not execute + fetchone: a RETURNING statement stays active
            # until it is fetched, and every other coroutine's commit on this shared
            # connection would fail in between.
            rows = list(
                await self._db.execute_fetchall(
                    _CONSUME_SQL,
                    {
                        "user_id": user_id,
                        "now": datetime.now(UTC).isoformat(),
                        "max_tokens": self._max_tokens,
                        "refill_rate": self._refill_rate,
                    },
                )
            )
        finally:
            # Commit even when no row matched, which still takes the write lock, or when
            # the UPDATE failed. sqlite3 has already issued BEGIN by then, and leaving it
            # open would pin an old snapshot that makes every later write fail. A rollback
            # would discard writes other coroutines have pending on this connection.
            await self._db.commit()

        if not rows:
            tokens, _now = self._refill(tokens, last_refill)
            logger.warning(
                "Quota exceeded",
                user_id=user_id,
                tokens=tokens,
                max_tokens=self._max_tokens,
            )
            return False

        logger.info(
            "Quota token consumed",
            user_id=user_id,
            remaining=rows[0]["tokens"],
            max_tokens=self._max_tokens,
        )
        return True

    async def get_status(self, user_id: str) -> QuotaStatus:
        """Get current quota status for a user."""
        tokens, last_refill = await self._get_or_create_bucket(user_id)
        tokens, _now = self._refill(tokens, last_refill)

        # Calculate when next token will be available if depleted
        next_token_at = None
        if tokens < 1.0:
            seconds_until_token = (1.0 - tokens) / self._refill_rate
            next_token_at = datetime.fromtimestamp(
                datetime.now(UTC).timestamp() + seconds_until_token, tz=UTC
            )

        return QuotaStatus(
            user_id=user_id,
            remaining_tokens=tokens,
            max_tokens=self._max_tokens,
            refill_rate=self._refill_rate,
            next_token_at=next_token_at,
        )
