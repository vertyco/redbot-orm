import asyncio
import logging
import os
import sqlite3
import threading
import typing as t
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from aiosqlite import Connection
from discord.ext import commands
from piccolo.engine.sqlite import (
    Atomic,
    SQLiteEngine,
    SQLiteTransaction,
    TransactionType,
)
from piccolo.table import Table
from redbot.core.data_manager import cog_data_path

from .common import (
    DIAGNOSE_TIMEOUT,
    MIGRATION_TIMEOUT,
    get_piccolo_command,
    get_root,
    is_unc_path,
    run_shell,
)
from .errors import DirectoryError, MigrationError, UNCPathError

log = logging.getLogger("red.orm.sqlite")

READERS = 4


class PooledSQLiteEngine(SQLiteEngine):
    """A SQLite engine that keeps its connections open between queries

    Piccolo's own engine opens and closes the file for every query, which takes
    longer than most queries do. This one sends writes through one connection,
    so they queue up instead of locking each other out, and spreads reads over a
    few others. Write-ahead logging (WAL) lets both run at the same time.

    Transactions, batches and other statements still get their own connection.
    A raw PRAGMA or BEGIN therefore cannot change how later queries behave.
    """

    def __init__(self, path: str) -> None:
        super().__init__(path=path)
        self._pragmas = ""
        self._writer: ThreadPoolExecutor | None = None
        self._readers: ThreadPoolExecutor | None = None
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []

    async def start_connection_pool(self) -> None:
        """Set up the database file. Connections open when they are first needed"""
        wal = await asyncio.to_thread(self._enable_wal)
        # 256 MB of memory-mapped reads. The memory is shared with the system's
        # file cache, so a bigger cache_size for each connection adds nothing.
        self._pragmas = (
            "PRAGMA foreign_keys = 1;"
            "PRAGMA temp_store = MEMORY;"
            "PRAGMA mmap_size = 268435456;"
        )
        if wal:
            # Without WAL this could corrupt the database in a power loss
            self._pragmas += "PRAGMA synchronous = NORMAL;"
        self._writer = ThreadPoolExecutor(1, "redbot-orm-writer")
        self._readers = ThreadPoolExecutor(READERS, "redbot-orm-reader")

    async def close_connection_pool(self) -> None:
        """Finish running queries and close the file

        Queries still work afterwards, with a new connection for each.
        """
        writer, self._writer = self._writer, None
        readers, self._readers = self._readers, None
        if writer and readers:
            await asyncio.to_thread(self._close, writer, readers)

    def _enable_wal(self) -> bool:
        """Turn on write-ahead logging, which the database file remembers"""
        try:
            with closing(sqlite3.connect(self.path)) as connection:
                query = "PRAGMA journal_mode = WAL"
                return connection.execute(query).fetchone()[0] == "wal"
        except sqlite3.OperationalError as e:
            log.warning(f"Write-ahead logging is not available for {self.path}: {e}")
            return False

    def _close(self, *executors: ThreadPoolExecutor) -> None:
        for executor in executors:
            executor.shutdown()
        while self._connections:
            self._connections.pop().close()
        self._local = threading.local()

    def _run_in_pool(self, query: str, args: list[t.Any]) -> list[dict[str, t.Any]]:
        """Run a query on the connection that belongs to the current thread"""
        connection = getattr(self._local, "connection", None)
        if connection is None:
            # Closed from another thread, after this one has stopped
            connection = sqlite3.connect(
                **self.connection_kwargs, check_same_thread=False
            )
            connection.executescript(self._pragmas)
            self._connections.append(connection)
            self._local.connection = connection
        # An open cursor would keep the connection on an old view of the data
        with closing(connection.execute(query, args)) as cursor:
            names = [column[0] for column in cursor.description or ()]
            return [dict(zip(names, row)) for row in cursor]

    def _needs_inserted_pk(self, query_type: str) -> bool:
        """Whether SQLite is too old for RETURNING, which Piccolo has to work around"""
        return query_type == "insert" and self.get_version_sync() < 3.35

    async def _run_in_new_connection(
        self,
        query: str,
        args: list[t.Any] | None = None,
        query_type: str = "generic",
        table: type[Table] | None = None,
    ) -> list[dict[str, t.Any]]:
        executor = {
            "SELECT": self._readers,
            "INSERT": self._writer,
            "UPDATE": self._writer,
            "DELETE": self._writer,
        }.get(query.lstrip()[:6].upper())
        if executor is None or self._needs_inserted_pk(query_type):
            return await super()._run_in_new_connection(query, args, query_type, table)
        return await asyncio.get_running_loop().run_in_executor(
            executor, self._run_in_pool, query, args or []
        )

    async def _run_in_existing_connection(
        self,
        connection: Connection,
        query: str,
        args: list[t.Any] | None = None,
        query_type: str = "generic",
        table: type[Table] | None = None,
    ) -> list[dict[str, t.Any]]:
        if self._needs_inserted_pk(query_type):
            return await super()._run_in_existing_connection(
                connection, query, args, query_type, table
            )
        # One trip to the connection's thread, where Piccolo makes four
        rows = await connection.execute_fetchall(query, args or [])
        # Piccolo's row factory returns dicts, which aiosqlite's types don't know
        return t.cast(list[dict[str, t.Any]], rows)

    async def get_connection(self) -> Connection:
        connection = await super().get_connection()
        await connection.executescript(self._pragmas)
        return connection

    # A deferred transaction that reads and then writes fails right away if
    # another write came in between. An immediate one waits for its turn.
    def transaction(
        self,
        transaction_type: TransactionType = TransactionType.immediate,
        allow_nested: bool = True,
    ) -> SQLiteTransaction:
        return super().transaction(transaction_type, allow_nested)

    def atomic(
        self, transaction_type: TransactionType = TransactionType.immediate
    ) -> Atomic:
        return super().atomic(transaction_type)


# The engine in use for each database file. A cog that did not close its engine
# when it was unloaded gets it closed when it is loaded again.
_engines: dict[str, PooledSQLiteEngine] = {}


async def register_cog(
    cog_instance: commands.Cog | Path,
    tables: list[type[Table]],
    *,
    trace: bool = False,
    skip_migrations: bool = False,
    migration_timeout: float | None = MIGRATION_TIMEOUT,
) -> SQLiteEngine:
    """Registers a Discord cog with a database connection and runs migrations.

    Args:
        cog_instance (commands.Cog | Path): The instance/path of the cog to register.
        tables (list[type[Table]]): List of Piccolo Table classes to associate with the database engine.
        trace (bool, optional): Whether to enable tracing for migrations. Defaults to False.
        skip_migrations (bool, optional): Whether to skip running migrations. Defaults to False.
        migration_timeout (float | None, optional): Seconds the migrations may run before they are stopped. None means no limit. Defaults to 600.

    Raises:
        TypeError: If the cog instance is not a subclass of discord.ext.commands.Cog or a valid directory path.
        UNCPathError: If the cog path is a UNC path, which is not supported.
        DirectoryError: If the cog files are not in a valid directory.
        MigrationError: If the migrations fail to run or run too long.

    Returns:
        SQLiteEngine: The database engine associated with the registered cog.
    """
    assert isinstance(
        cog_instance, (commands.Cog, Path)
    ), "cog_instance must be a Cog instance or a Path to the cog directory"
    if isinstance(cog_instance, commands.Cog):
        save_path = cog_data_path(cog_instance)
    elif cog_instance.is_dir():
        save_path = cog_instance
    else:
        # Must be a cog instance or directory
        raise TypeError(
            f"Invalid cog instance: {cog_instance}, must be a cog or directory path"
        )
    if is_unc_path(save_path):
        raise UNCPathError(
            f"UNC paths are not supported, please move the cog's location: {save_path}"
        )
    if not save_path.is_dir():
        raise DirectoryError(f"Cog files are not in a valid directory: {save_path}")
    if not os.access(save_path, os.R_OK | os.W_OK):
        raise DirectoryError(f"Cannot read/write to the cog directory: {save_path}")

    # Only validate piccolo_app.py on disk when the user is relying on the
    # default scaffolded config.  When PICCOLO_CONF is already set the user
    # manages their own Piccolo configuration (e.g. via an installed package).
    if "PICCOLO_CONF" not in os.environ:
        cog_path = get_root(cog_instance)
        db_folder = cog_path / "db"
        has_piccolo_app = (db_folder / "piccolo_app.py").exists() or (
            cog_path / "piccolo_app.py"
        ).exists()
        if not has_piccolo_app:
            raise DirectoryError(
                f"Missing piccolo_app.py in {cog_path} - run `redbot-orm scaffold` first"
            )

    if not skip_migrations:
        log.info("Running migrations, if any")
        try:
            result = await run_migrations(
                cog_instance, trace, check=True, timeout=migration_timeout
            )
        except MigrationError as e:
            diagnoses = await diagnose_issues(cog_instance)
            log.error(f"One or more migrations failed to run!\n{e}\n{diagnoses}")
            raise
        if "No migrations need to be run" in result:
            log.info("No migrations needed ✓")
        else:
            log.info(f"Migration result...\n{result}")

    log.debug("Fetching database engine")
    path = str(save_path / "db.sqlite")
    if path in _engines:
        await _engines.pop(path).close_connection_pool()
    db = PooledSQLiteEngine(path)
    await db.start_connection_pool()
    _engines[path] = db
    for table_class in tables:
        table_class._meta.db = db
    return db


async def run_migrations(
    cog_instance: commands.Cog | Path,
    trace: bool = False,
    *,
    check: bool = False,
    timeout: float | None = MIGRATION_TIMEOUT,
) -> str:
    """Runs database migrations for the cog

    Args:
        cog_instance (commands.Cog | Path): The instance of the cog for which to run migrations.
        trace (bool, optional): Whether to enable tracing for migrations. Defaults to False.
        check (bool, optional): Whether to raise MigrationError on failure. Defaults to False.
        timeout (float | None, optional): Seconds to wait before stopping it. None means no limit. Defaults to 600.

    Returns:
        str: The result of the migration process, including any output messages.
    """
    commands = [
        *get_piccolo_command(),
        "migrations",
        "forwards",
        get_root(cog_instance).stem,
    ]
    if trace:
        commands.append("--trace")
    return await run_shell(cog_instance, commands, False, check=check, timeout=timeout)


async def reverse_migration(
    cog_instance: commands.Cog | Path,
    timestamp: str,
    trace: bool = False,
    *,
    timeout: float | None = MIGRATION_TIMEOUT,
) -> str:
    """Reverses database migrations for the cog

    Args:
        cog_instance (commands.Cog | Path): The instance of the cog for which to reverse the migration.
        timestamp (str): The timestamp of the migration to reverse to.
        trace (bool, optional): Whether to enable tracing for migrations. Defaults to False.
        timeout (float | None, optional): Seconds to wait before stopping it. None means no limit. Defaults to 600.

    Returns:
        str: The result of the migration process, including any output messages.
    """
    commands = [
        *get_piccolo_command(),
        "migrations",
        "backwards",
        get_root(cog_instance).stem,
        timestamp,
        "--auto_agree",
    ]
    if trace:
        commands.append("--trace")
    return await run_shell(cog_instance, commands, False, timeout=timeout)


async def create_migrations(
    cog_instance: commands.Cog | Path,
    trace: bool = False,
    description: str | None = None,
    *,
    is_shell: bool = True,
) -> str:
    """Creates new database migrations for the cog

    THIS SHOULD BE RUN MANUALLY!

    Args:
        cog_instance (commands.Cog | Path): The instance of the cog to create migrations for.
        description (str | None, optional): Description of the migration. Defaults to None.
        is_shell (bool, optional): Whether to stream output directly to the shell. Defaults to True.

    Returns:
        str: The result of the migration process, including any output messages.
    """
    commands = [
        *get_piccolo_command(),
        "migrations",
        "new",
        get_root(cog_instance).stem,
        "--auto",
    ]
    if trace:
        commands.append("--trace")
    if description is not None:
        commands.append(f"--desc={description}")
    return await run_shell(cog_instance, commands, is_shell)


async def diagnose_issues(cog_instance: commands.Cog | Path) -> str:
    """Diagnose issues with the cog's database connection

    Args:
        cog_instance (commands.Cog | Path): The instance of the cog to diagnose.

    Returns:
        str: The result of the diagnosis process, including any output messages.
    """
    diagnoses = await run_shell(
        cog_instance,
        [*get_piccolo_command(), "--diagnose"],
        False,
        timeout=DIAGNOSE_TIMEOUT,
    )
    check = await run_shell(
        cog_instance,
        [*get_piccolo_command(), "migrations", "check"],
        False,
        timeout=DIAGNOSE_TIMEOUT,
    )
    return f"{diagnoses}\n{check}"
