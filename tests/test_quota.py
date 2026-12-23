"""Tests for the SQLite token-bucket quota service.

The concurrency tests are the security-critical regressions: they fire more
``consume_token`` calls than the bucket can satisfy, from one connection, from
several connections, and from several processes, and assert the grant count never
exceeds capacity.
"""

import asyncio
import multiprocessing
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from multiprocessing.synchronize import Barrier
from pathlib import Path

import aiosqlite
import pytest

from image_gen.config import Settings
from image_gen.db import engine, migrations, repository
from image_gen.services.quota import QuotaService


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    """A migrated, isolated SQLite connection for quota tests."""
    conn = await engine.connect(tmp_path / "quota-test.db")
    await migrations.run_migrations(conn)
    try:
        yield conn
    finally:
        await conn.close()


def _settings(tmp_path: Path, *, max_tokens: int, refill_rate: float) -> Settings:
    return Settings(
        google_api_key="test-key",
        auth_enabled=False,
        data_dir=tmp_path / "data",
        quota_max_tokens=max_tokens,
        quota_refill_rate=refill_rate,
    )


async def test_concurrent_consume_never_over_grants(
    db: aiosqlite.Connection, tmp_path: Path
) -> None:
    max_tokens = 10
    # refill_rate=0 so capacity is exactly max_tokens for the duration of the test.
    settings = _settings(tmp_path, max_tokens=max_tokens, refill_rate=0.0)
    svc = QuotaService(db, settings)
    user = "race-user"

    # Pre-seed the bucket at full capacity so the race under test is purely the
    # read -> check -> update consumption gate (not the separate creation race);
    # this isolates the documented "tokens < 1.0" over-grant defect.
    now = datetime.now(UTC).isoformat()
    await db.execute(
        "INSERT INTO quota_buckets (user_id, tokens, last_refill_at) VALUES (?, ?, ?)",
        (user, float(max_tokens), now),
    )
    await db.commit()

    attempts = max_tokens + 5
    results = await asyncio.gather(*(svc.consume_token(user) for _ in range(attempts)))

    granted = sum(results)
    assert granted == max_tokens, f"over-grant: expected {max_tokens} grants, got {granted}"
    assert results.count(False) == attempts - max_tokens


async def test_independent_users_have_independent_buckets(
    db: aiosqlite.Connection, tmp_path: Path
) -> None:
    settings = _settings(tmp_path, max_tokens=2, refill_rate=0.0)
    svc = QuotaService(db, settings)

    # Two users racing together should each get exactly their own capacity.
    calls = [svc.consume_token("alice") for _ in range(4)] + [
        svc.consume_token("bob") for _ in range(4)
    ]
    results = await asyncio.gather(*calls)
    assert sum(results) == 4  # 2 for alice + 2 for bob


async def test_refill_adds_tokens_proportional_to_elapsed(
    db: aiosqlite.Connection, tmp_path: Path
) -> None:
    settings = _settings(tmp_path, max_tokens=10, refill_rate=0.5)  # 0.5 tokens/sec
    svc = QuotaService(db, settings)
    four_seconds_ago = datetime.now(UTC) - timedelta(seconds=4)

    new_tokens, _now = svc._refill(0.0, four_seconds_ago)

    assert 1.9 <= new_tokens <= 2.1  # ~4s * 0.5 tokens/s


async def test_refill_caps_at_max_tokens(db: aiosqlite.Connection, tmp_path: Path) -> None:
    settings = _settings(tmp_path, max_tokens=10, refill_rate=1.0)
    svc = QuotaService(db, settings)
    long_ago = datetime.now(UTC) - timedelta(seconds=10_000)

    new_tokens, _now = svc._refill(5.0, long_ago)

    assert new_tokens == 10


async def test_consume_succeeds_again_after_refill(
    db: aiosqlite.Connection, tmp_path: Path
) -> None:
    settings = _settings(tmp_path, max_tokens=2, refill_rate=1.0)
    svc = QuotaService(db, settings)
    user = "refill-user"

    assert await svc.consume_token(user) is True
    assert await svc.consume_token(user) is True
    assert await svc.consume_token(user) is False  # bucket depleted

    # Rewind the persisted refill timestamp to simulate elapsed time.
    past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    await db.execute("UPDATE quota_buckets SET last_refill_at = ? WHERE user_id = ?", (past, user))
    await db.commit()

    assert await svc.consume_token(user) is True  # refilled, consume succeeds


async def test_multiple_connections_never_over_grant(tmp_path: Path) -> None:
    """Two services on separate connections stand in for two worker processes."""
    db_path = tmp_path / "shared.db"
    settings = _settings(tmp_path, max_tokens=5, refill_rate=0.0)
    first, second = await engine.connect(db_path), await engine.connect(db_path)
    try:
        await migrations.run_migrations(first)
        services = [QuotaService(first, settings), QuotaService(second, settings)]
        results = await asyncio.gather(
            *(svc.consume_token("shared-user") for svc in services for _ in range(10))
        )
    finally:
        await first.close()
        await second.close()

    assert sum(results) == 5


def _consume_in_process(
    db_path: Path, settings: Settings, barrier: Barrier, attempts: int
) -> list[bool]:
    async def run() -> list[bool]:
        conn = await engine.connect(db_path)
        try:
            svc = QuotaService(conn, settings)
            barrier.wait(timeout=30)
            return [await svc.consume_token("shared-user") for _ in range(attempts)]
        finally:
            await conn.close()

    return asyncio.run(run())


async def test_multiple_processes_never_over_grant(tmp_path: Path) -> None:
    db_path = tmp_path / "shared.db"
    settings = _settings(tmp_path, max_tokens=30, refill_rate=0.0)
    conn = await engine.connect(db_path)
    await migrations.run_migrations(conn)
    await conn.close()

    workers, attempts = 4, 25
    ctx = multiprocessing.get_context("spawn")
    with ctx.Manager() as manager, ctx.Pool(workers) as pool:
        barrier = manager.Barrier(workers)
        args = [(db_path, settings, barrier, attempts)] * workers
        batches = await asyncio.to_thread(pool.starmap, _consume_in_process, args, 1)

    assert sum(granted for batch in batches for granted in batch) == 30


@pytest.mark.parametrize(
    ("tokens", "age_seconds", "expected_tokens"),
    [
        (0.0, 3, 0.5),  # 3s at 0.5/s refills 1.5, less the one consumed
        (3.0, 10_000, 4.0),  # refill is capped at max_tokens
        (0.0, 1, None),  # only half a token has accrued: denied
    ],
)
async def test_consume_refills_and_decrements_in_one_step(
    db: aiosqlite.Connection,
    tmp_path: Path,
    tokens: float,
    age_seconds: int,
    expected_tokens: float | None,
) -> None:
    svc = QuotaService(db, _settings(tmp_path, max_tokens=5, refill_rate=0.5))
    past = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
    await db.execute("INSERT INTO quota_buckets VALUES (?, ?, ?)", ("u", tokens, past))
    await db.commit()

    granted = await svc.consume_token("u")

    cursor = await db.execute("SELECT tokens, last_refill_at FROM quota_buckets")
    row = await cursor.fetchone()
    assert row is not None
    if expected_tokens is None:
        assert granted is False
        assert row["last_refill_at"] == past  # elapsed time still counts next time
    else:
        assert granted is True
        assert row["tokens"] == pytest.approx(expected_tokens, abs=0.1)
        assert row["last_refill_at"] > past


async def test_clock_behind_stored_timestamp_neither_drains_nor_rewinds(
    db: aiosqlite.Connection, tmp_path: Path
) -> None:
    svc = QuotaService(db, _settings(tmp_path, max_tokens=5, refill_rate=1.0))
    future = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    await db.execute("INSERT INTO quota_buckets VALUES (?, ?, ?)", ("u", 2.0, future))
    await db.commit()

    assert (await svc.get_status("u")).remaining_tokens == 2.0
    assert await svc.consume_token("u") is True

    cursor = await db.execute("SELECT tokens, last_refill_at FROM quota_buckets")
    row = await cursor.fetchone()
    assert row is not None
    assert (row["tokens"], row["last_refill_at"]) == (1.0, future)


async def test_denied_consume_releases_the_write_lock(
    db: aiosqlite.Connection, tmp_path: Path
) -> None:
    svc = QuotaService(db, _settings(tmp_path, max_tokens=0, refill_rate=0.0))
    assert await svc.consume_token("u") is False
    assert db.in_transaction is False


async def test_consume_does_not_break_other_commits_on_the_shared_connection(
    db: aiosqlite.Connection, tmp_path: Path
) -> None:
    """Requests share one connection, so a commit can land in the middle of a consume."""
    svc = QuotaService(db, _settings(tmp_path, max_tokens=1000, refill_rate=0.0))

    async def request(index: int) -> None:
        await asyncio.sleep(index * 0.0005)
        assert await svc.consume_token("u")
        await repository.create_generation(
            db, user_id="u", name="n", prompt="p", aspect_ratio="1:1", resolution="1K"
        )

    await asyncio.gather(*(request(i) for i in range(400)))


async def test_lock_timeout_does_not_leave_the_connection_unable_to_write(tmp_path: Path) -> None:
    db_path = tmp_path / "shared.db"
    conn, other = await engine.connect(db_path), await engine.connect(db_path)
    try:
        await migrations.run_migrations(conn)
        await conn.execute("PRAGMA busy_timeout=50")
        svc = QuotaService(conn, _settings(tmp_path, max_tokens=5, refill_rate=0.0))
        assert await svc.consume_token("u") is True

        await other.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await svc.consume_token("u")
        assert conn.in_transaction is False
        await svc.get_status("u")
        await other.execute("UPDATE quota_buckets SET tokens = 3")
        await other.commit()

        assert await svc.consume_token("u") is True
        assert (await svc.get_status("u")).remaining_tokens == 2.0
    finally:
        await conn.close()
        await other.close()
