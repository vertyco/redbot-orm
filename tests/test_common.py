import asyncio
import os
import typing as t
from contextlib import contextmanager
from pathlib import Path

import pytest

from redbot_orm import create_migrations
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
