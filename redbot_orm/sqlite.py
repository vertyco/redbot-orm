import logging
import os
from pathlib import Path

from discord.ext import commands
from piccolo.engine.sqlite import SQLiteEngine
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
    db = SQLiteEngine(path=str(save_path / "db.sqlite"))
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
