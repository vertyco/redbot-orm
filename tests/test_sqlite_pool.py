import asyncio
import sqlite3
import subprocess
import sys
import typing as t
from collections.abc import Coroutine
from contextlib import closing
from pathlib import Path

import pytest
from piccolo.columns import UUID, BigInt, ForeignKey
from piccolo.engine.sqlite import SQLiteEngine
from piccolo.table import Table

from redbot_orm import register_cog


class Owner(Table):
    coins = BigInt()


class Pet(Table):
    owner = ForeignKey(Owner)
    token = UUID(null=True, default=None)


@pytest.fixture
def cog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Skips the check for scaffolded files, these tests run no migrations
    monkeypatch.setenv("PICCOLO_CONF", "unused")
    return tmp_path


async def start(cog: Path) -> SQLiteEngine:
    engine = await register_cog(cog, [Owner, Pet], skip_migrations=True)
    assert isinstance(engine, SQLiteEngine)
    await Owner.create_table(if_not_exists=True)
    await Pet.create_table(if_not_exists=True)
    return engine


def run(cog: Path, test: t.Callable[[SQLiteEngine], Coroutine[t.Any, t.Any, None]]):
    """Run a test with a registered engine, and close the engine afterwards"""

    async def main() -> None:
        engine = await start(cog)
        try:
            await test(engine)
        finally:
            await engine.close_connection_pool()

    asyncio.run(main())


async def setting(name: str) -> int:
    return (await Owner.raw(f"SELECT * FROM pragma_{name}"))[0][name]


def test_many_writes_at_once_all_succeed(cog: Path) -> None:
    async def test(_: SQLiteEngine) -> None:
        await asyncio.gather(*(Owner.insert(Owner(coins=i)) for i in range(600)))
        assert await Owner.count() == 600

    run(cog, test)


def test_transactions_that_read_then_write_do_not_conflict(cog: Path) -> None:
    async def test(engine: SQLiteEngine) -> None:
        await Owner.insert(Owner(coins=0))

        async def add_coin() -> None:
            async with engine.transaction():
                owner = await Owner.objects().first()
                assert owner is not None
                owner.coins += 1
                await owner.save()

        await asyncio.gather(*(add_coin() for _ in range(50)))
        assert await Owner.select(Owner.coins) == [{"coins": 50}]

    run(cog, test)


def test_connections_use_the_fast_settings(cog: Path) -> None:
    async def check() -> None:
        assert await setting("journal_mode") == "wal"
        assert await setting("synchronous") == 1  # NORMAL
        assert await setting("temp_store") == 2  # MEMORY
        assert await setting("foreign_keys") == 1

    async def test(engine: SQLiteEngine) -> None:
        await check()
        async with engine.transaction():
            await check()
            assert (await Owner.raw("PRAGMA mmap_size"))[0]["mmap_size"] > 0
        with pytest.raises(sqlite3.IntegrityError):
            await Pet.insert(Pet(owner=999))

    run(cog, test)


def test_inserts_return_the_id_on_old_sqlite_versions(
    cog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Versions before 3.35 do not support RETURNING
    monkeypatch.setattr(SQLiteEngine, "get_version_sync", lambda self: 3.34)

    async def test(engine: SQLiteEngine) -> None:
        assert await Owner.insert(Owner(coins=1)) == [{"id": 1}]
        async with engine.transaction():
            assert await Owner.insert(Owner(coins=2)) == [{"id": 2}]

    run(cog, test)


def test_raw_statements_do_not_change_later_queries(cog: Path) -> None:
    async def test(_: SQLiteEngine) -> None:
        await Owner.insert(Owner(coins=1))
        await Owner.raw("PRAGMA foreign_keys = 0")
        with pytest.raises(sqlite3.IntegrityError):
            await Pet.insert(Pet(owner=999))
        await Owner.raw("BEGIN")
        await Owner.insert(Owner(coins=2))
        with closing(sqlite3.connect(cog / "db.sqlite")) as db:
            assert db.execute("SELECT COUNT(*) FROM owner").fetchone() == (2,)

    run(cog, test)


def test_reads_are_current_after_a_read_that_failed(cog: Path) -> None:
    async def test(_: SQLiteEngine) -> None:
        await Owner.insert(Owner(coins=1))
        await Pet.insert(Pet(owner=1), Pet(owner=1))
        await Pet.raw("UPDATE pet SET token = 'None'")
        # Keeping the error alive also keeps the failed query's objects alive
        errors = await asyncio.gather(
            *(Pet.select() for _ in range(8)), return_exceptions=True
        )
        assert all(isinstance(error, ValueError) for error in errors)
        await Owner.update({Owner.coins: 5}, force=True)
        for _ in range(8):
            assert await Owner.select(Owner.coins) == [{"coins": 5}]

    run(cog, test)


def test_closed_engine_releases_the_file_and_still_works(cog: Path) -> None:
    async def test(engine: SQLiteEngine) -> None:
        await Owner.insert(Owner(coins=1))
        assert await Owner.count() == 1
        await engine.close_connection_pool()
        assert [file.name for file in cog.iterdir()] == ["db.sqlite"]
        await Owner.insert(Owner(coins=2))
        assert await Owner.count() == 2

    run(cog, test)


def test_registering_again_closes_the_previous_connections(cog: Path) -> None:
    async def main() -> None:
        await start(cog)
        await Owner.insert(Owner(coins=1))
        engine = await start(cog)
        assert await Owner.count() == 1
        await engine.close_connection_pool()
        # Windows refuses to delete a file that is still open
        assert [file.name for file in cog.iterdir()] == ["db.sqlite"]
        (cog / "db.sqlite").unlink()

    asyncio.run(main())


def test_register_cog_works_when_wal_is_not_available(cog: Path) -> None:
    with closing(sqlite3.connect(cog / "db.sqlite", isolation_level=None)) as db:
        db.execute("CREATE TABLE owner (id INTEGER PRIMARY KEY, coins INTEGER)")
        db.execute("BEGIN EXCLUSIVE")
        engine = asyncio.run(register_cog(cog, [Owner], skip_migrations=True))

    async def main() -> None:
        assert await setting("journal_mode") == "delete"
        # Skipping syncs is only safe with WAL
        assert await setting("synchronous") == 2  # FULL
        await Owner.insert(Owner(coins=1))
        assert await Owner.count() == 1
        await engine.close_connection_pool()

    asyncio.run(main())


def test_process_exits_when_the_engine_was_not_closed(cog: Path) -> None:
    code = """
import asyncio, sys
from pathlib import Path
from tests.test_sqlite_pool import Owner, start

async def main():
    await start(Path(sys.argv[1]))
    await Owner.insert(Owner(coins=1))
    print("count", await Owner.count())

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(cog)],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "count 1" in result.stdout, result.stderr
    with closing(sqlite3.connect(cog / "db.sqlite")) as db:
        assert db.execute("SELECT coins FROM owner").fetchall() == [(1,)]
