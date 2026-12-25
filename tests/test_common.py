import asyncio
import logging
import os
import re
import sqlite3
import subprocess
import sys
import sysconfig
import time
import typing as t
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from redbot_orm import (
    MigrationError,
    create_migrations,
    get_env,
    register_cog,
    reverse_migration,
    run_migrations,
    run_shell,
)
from redbot_orm.scaffold import create_scaffold

TABLES = """
from piccolo.columns import Varchar
from piccolo.table import Table


class Example(Table):
    {column} = Varchar()
"""


@pytest.fixture
def cog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A scaffolded SQLite cog with one table and no migrations"""
    for key in list(os.environ):
        if key == "PICCOLO_CONF" or key.startswith("POSTGRES_"):
            monkeypatch.delenv(key)
    path = tmp_path / "mycog"
    create_scaffold(path)
    write_tables(path, "name")
    return path


def write_tables(cog: Path, column: str) -> None:
    (cog / "db" / "tables.py").write_text(TABLES.format(column=column))


def new_migration(cog: Path, description: str, is_shell: bool) -> str:
    """Create a migration and return the contents of the new file"""
    folder = cog / "db" / "migrations"
    before = set(folder.glob("mycog_*.py"))
    asyncio.run(create_migrations(cog, description=description, is_shell=is_shell))
    created = set(folder.glob("mycog_*.py")) - before
    assert len(created) == 1, "Expected one new migration file"
    return created.pop().read_text()


@contextmanager
def stdin_text(text: str, tmp_path: Path) -> t.Iterator[None]:
    """Make subprocesses that inherit stdin read the given text"""
    source = tmp_path / "stdin.txt"
    source.write_text(text)
    saved = os.dup(0)
    try:
        with source.open() as file:
            os.dup2(file.fileno(), 0)
        yield
    finally:
        os.dup2(saved, 0)
        os.close(saved)


@pytest.mark.parametrize("is_shell", [True, False])
def test_description_with_spaces_is_saved_in_full(cog: Path, is_shell: bool) -> None:
    migration = new_migration(cog, "two words", is_shell)
    assert 'DESCRIPTION = "two words"' in migration


def test_four_word_description_still_asks_about_rename(
    cog: Path, tmp_path: Path
) -> None:
    new_migration(cog, "initial", False)
    write_tables(cog, "title")
    with stdin_text("y\n", tmp_path):
        migration = new_migration(cog, "renamed name to title", True)
    assert "manager.rename_column(" in migration
    assert "manager.drop_column(" not in migration


def run_build(cog: Path, path: str) -> str:
    """Run build.py in a Python process where no Red config is loaded

    Checks that the cog has one migration afterwards and returns the output.
    """
    result = subprocess.run(
        [sys.executable, "build.py"],
        cwd=cog,
        env={**os.environ, "PATH": path},
        input="initial\n",
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert len(list((cog / "db" / "migrations").glob("mycog_*.py"))) == 1, output
    return output


@pytest.mark.parametrize("on_path", [True, False])
def test_build_script_works_without_a_bot(
    cog: Path, tmp_path: Path, on_path: bool
) -> None:
    run_build(cog, sysconfig.get_path("scripts") if on_path else str(tmp_path))


def test_build_script_works_with_abc_module_in_cog(cog: Path, tmp_path: Path) -> None:
    (cog / "abc.py").write_text("raise ImportError('Shadowed the standard library')")
    run_build(cog, str(tmp_path))


def test_build_script_reports_no_changes_only_when_true(
    cog: Path, tmp_path: Path
) -> None:
    output = run_build(cog, str(tmp_path))
    assert "No migration changes detected" not in output
    assert "No changes detected" not in output
    output = run_build(cog, str(tmp_path))
    assert "No changes detected" in output


def test_other_piccolo_on_path_is_not_used(
    cog: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "other_python"
    folder.mkdir()
    for name in ("piccolo", "piccolo.exe"):
        (folder / name).write_text("#!/bin/sh\nexit 1\n")
        (folder / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(folder), prepend=os.pathsep)
    new_migration(cog, "initial", False)


def test_piccolo_can_import_from_the_current_sys_path(
    cog: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "cog_requirement.py").touch()
    monkeypatch.setattr(sys, "path", [*sys.path, str(lib)])
    tables = cog / "db" / "tables.py"
    tables.write_text("import cog_requirement\n" + tables.read_text())
    new_migration(cog, "initial", False)


def test_captured_command_gets_no_input(cog: Path, tmp_path: Path) -> None:
    command = [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"]
    with stdin_text("typed into the bot's terminal", tmp_path):
        output = asyncio.run(run_shell(cog, command, False))
    assert output.strip() == "''"


def has_example_table(cog: Path) -> bool:
    with closing(sqlite3.connect(cog / "db.sqlite")) as db:
        query = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'example'"
        return db.execute(query).fetchone() is not None


def test_reverse_migration_undoes_a_migration_that_ran(cog: Path) -> None:
    migration = new_migration(cog, "initial", False)
    migration_id = re.search(r'^ID = "(.+)"$', migration, re.MULTILINE)
    assert migration_id is not None
    asyncio.run(run_migrations(cog))
    assert has_example_table(cog)
    output = asyncio.run(reverse_migration(cog, timestamp=migration_id[1]))
    assert not has_example_table(cog), output


def new_failing_migration(cog: Path) -> None:
    """Create a migration for a table that is already in the database"""
    new_migration(cog, "initial", False)
    with closing(sqlite3.connect(cog / "db.sqlite")) as db:
        db.execute("CREATE TABLE example (id INTEGER)")


@pytest.mark.parametrize("trace", [True, False])
def test_register_cog_raises_when_a_migration_fails(cog: Path, trace: bool) -> None:
    new_failing_migration(cog)
    with pytest.raises(MigrationError, match="already exists"):
        asyncio.run(register_cog(cog, [], trace=trace))


def test_register_cog_logs_a_failed_migration_as_an_error(
    cog: Path, caplog: pytest.LogCaptureFixture
) -> None:
    new_failing_migration(cog)
    with pytest.raises(MigrationError):
        asyncio.run(register_cog(cog, []))
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "already exists" in errors[0]


def test_register_cog_raises_when_piccolo_crashes(cog: Path) -> None:
    # Piccolo does not catch this one, so the error is only written to stderr
    (cog / "db" / "tables.py").write_text("class Example(")
    with pytest.raises(MigrationError, match="SyntaxError"):
        asyncio.run(register_cog(cog, []))


def new_stuck_migration(cog: Path) -> None:
    """Create a migration that takes a minute to run"""
    new_migration(cog, "initial", False)
    file = next((cog / "db" / "migrations").glob("mycog_*.py"))
    migration = file.read_text()
    start = "async def forwards():\n"
    assert start in migration
    file.write_text(
        migration.replace(start, f"{start}    import time\n\n    time.sleep(60)\n")
    )


def test_register_cog_stops_a_stuck_migration(
    cog: Path, caplog: pytest.LogCaptureFixture
) -> None:
    new_stuck_migration(cog)
    started = time.monotonic()
    with pytest.raises(MigrationError, match="longer than 5 seconds"):
        asyncio.run(register_cog(cog, [], migration_timeout=5))
    assert time.monotonic() - started < 50
    assert not has_example_table(cog)
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "longer than 5 seconds" in errors[0]


def test_stopped_command_returns_what_it_printed(cog: Path) -> None:
    command = [sys.executable, "-c", "print('step 1'); import time; time.sleep(60)"]
    started = time.monotonic()
    output = asyncio.run(run_shell(cog, command, False, timeout=3))
    assert time.monotonic() - started < 50
    assert "step 1" in output
    assert "longer than 3 seconds" in output


def test_failed_migration_output_has_no_color_codes(cog: Path) -> None:
    new_failing_migration(cog)
    output = asyncio.run(run_migrations(cog))
    assert "already exists" in output
    assert "\x1b" not in output


def test_sqlite_cog_ignores_postgres_variables(
    cog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_migration(cog, "initial", False)
    # Nothing listens on port 1, so picking Postgres fails on every machine
    monkeypatch.setenv("POSTGRES_HOST", "localhost")
    monkeypatch.setenv("POSTGRES_PORT", "1")
    asyncio.run(register_cog(cog, []))
    assert has_example_table(cog)


def test_own_piccolo_conf_keeps_postgres_variables(
    cog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PICCOLO_CONF", "my_piccolo_conf")
    monkeypatch.setenv("POSTGRES_HOST", "db.example.com")
    assert get_env(cog)["POSTGRES_HOST"] == "db.example.com"
