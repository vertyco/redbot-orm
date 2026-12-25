import os
import re
import uuid
from pathlib import Path
from unittest import TestCase, mock

import asyncpg
from dotenv import load_dotenv
from piccolo.engine.postgres import PostgresEngine
from piccolo.utils.sync import run_sync

from redbot_orm import (
    MigrationError,
    create_migrations,
    diagnose_issues,
    register_cog,
    reverse_migration,
    run_migrations,
)
from redbot_orm.postgres import (
    acquire_db_engine,
    db_name,
    ensure_database_exists,
)
from tests_postgres.tables import TABLES, Thing

load_dotenv()


cog_instance = Path(__file__).parent
migration_dir = cog_instance / "migrations"


def get_connection_info():
    return {
        "user": os.environ.get("POSTGRES_USER"),
        "password": os.environ.get("POSTGRES_PASSWORD"),
        "database": os.environ.get("POSTGRES_DATABASE"),
        "host": os.environ.get("POSTGRES_HOST"),
        "port": os.environ.get("POSTGRES_PORT"),
    }


LOCKED_TABLE_MIGRATION = """
from piccolo.apps.migrations.auto.migration_manager import MigrationManager

from tests_postgres.tables import Thing

ID = "2100-01-01T00:00:00:000000"


async def forwards():
    async def add_column():
        await Thing.raw("ALTER TABLE thing ADD COLUMN extra INTEGER")

    manager = MigrationManager(migration_id=ID, app_name="tests_postgres")
    manager.add_raw(add_column)
    return manager
"""


class TestPostgres(TestCase):
    def setUp(self):
        # The Piccolo subprocess imports the config module from the repo root
        env = mock.patch.dict(
            os.environ,
            PICCOLO_CONF="piccolo_conf_pg_test",
            PYTHONPATH=str(cog_instance.parent),
        )
        env.start()
        self.addCleanup(env.stop)
        self.engine = run_sync(acquire_db_engine(get_connection_info(), ()))
        run_sync(
            self.engine._run_in_new_connection(
                "DROP DATABASE IF EXISTS tests_postgres WITH (FORCE)"
            )
        )

    def tearDown(self):
        run_sync(
            self.engine._run_in_new_connection(
                "DROP DATABASE IF EXISTS tests_postgres WITH (FORCE)"
            )
        )
        # Delete everything in the migration folder
        for file in migration_dir.glob("tests_postgres*"):
            file.unlink()

    def test_ensure_database_exists(self):
        created = run_sync(ensure_database_exists(cog_instance, get_connection_info()))
        self.assertTrue(created, "Should return True if database was created")

    def test_create_migrations(self):
        run_sync(ensure_database_exists(cog_instance, get_connection_info()))
        result = run_sync(
            create_migrations(
                cog_instance,
                config=get_connection_info(),
                description="Test migration",
                is_shell=False,
            )
        )
        self.assertIsInstance(result, str, "Should return a string")
        self.assertIn("[LAUNCH] Creating new migration", result)
        # Now make sure the migration file exists
        migration_files = [
            i for i in migration_dir.iterdir() if i.stem.startswith("tests_postgres")
        ]
        self.assertEqual(len(migration_files), 1, "Migration file not created")

    def test_register_cog(self):
        cog_engine = run_sync(
            register_cog(
                cog_instance,
                TABLES,
                config=get_connection_info(),
                max_size=5,
                min_size=1,
            )
        )
        self.assertIsInstance(
            cog_engine, PostgresEngine, "Should return a PostgresEngine instance"
        )

    def test_register_cog_uuid_column_needs_no_extension(self):
        config = get_connection_info()
        run_sync(ensure_database_exists(cog_instance, config))
        run_sync(create_migrations(cog_instance, config=config, is_shell=False))

        async def register_and_insert() -> tuple[uuid.UUID, set[str]]:
            engine = await register_cog(cog_instance, TABLES, config=config)
            try:
                # The id is left out so that Postgres generates it
                rows = await Thing.raw(
                    "INSERT INTO thing (name) VALUES ('a') RETURNING id"
                )
                extensions = await Thing.raw("SELECT extname FROM pg_extension")
            finally:
                await engine.close_connection_pool()
            return rows[0]["id"], {row["extname"] for row in extensions}

        thing_id, extensions = run_sync(register_and_insert())
        self.assertIsInstance(thing_id, uuid.UUID)
        self.assertNotIn("uuid-ossp", extensions)

    def test_register_cog_failed_migration(self):
        config = get_connection_info()
        run_sync(ensure_database_exists(cog_instance, config))
        run_sync(create_migrations(cog_instance, config=config, is_shell=False))
        engine = run_sync(
            acquire_db_engine({**config, "database": db_name(cog_instance)}, ())
        )
        run_sync(engine._run_in_new_connection("CREATE TABLE thing (id INTEGER)"))
        with self.assertLogs("red.orm.postgres", "ERROR") as logs:
            with self.assertRaisesRegex(MigrationError, "already exists"):
                run_sync(register_cog(cog_instance, TABLES, config=config))
        self.assertIn("already exists", logs.output[0])

    def test_register_cog_stops_migration_waiting_on_locked_table(self):
        config = get_connection_info()
        run_sync(ensure_database_exists(cog_instance, config))
        run_sync(create_migrations(cog_instance, config=config, is_shell=False))
        run_sync(run_migrations(cog_instance, config=config))
        (migration_dir / "tests_postgres_locked_table.py").write_text(
            LOCKED_TABLE_MIGRATION
        )

        async def register_while_locked() -> list[str]:
            """Returns the columns of the table after the lock is released"""
            conn = await asyncpg.connect(
                **{**config, "database": db_name(cog_instance)}
            )
            try:
                async with conn.transaction():
                    await conn.execute("LOCK TABLE thing")
                    with self.assertRaisesRegex(MigrationError, "longer than 5 sec"):
                        await register_cog(
                            cog_instance, TABLES, config=config, migration_timeout=5
                        )
                async with conn.transaction():
                    # Postgres still has the stopped migration's statement queued,
                    # and this lock is only granted after that one is dealt with
                    await conn.execute("LOCK TABLE thing")
                    rows = await conn.fetch(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'thing'"
                    )
            finally:
                await conn.close()
            return [row["column_name"] for row in rows]

        with self.assertLogs("red.orm.postgres", "ERROR") as logs:
            columns = run_sync(register_while_locked())
        self.assertIn("longer than 5 seconds", logs.output[0])
        self.assertNotIn("extra", columns)

    def test_make_migrations(self):
        run_sync(ensure_database_exists(cog_instance, get_connection_info()))
        res = run_sync(
            create_migrations(
                cog_instance,
                config=get_connection_info(),
                is_shell=False,
            )
        )
        self.assertIsInstance(res, str, "Should return a string")
        self.assertIn("[LAUNCH] Creating new migration", res)

    def test_run_migrations(self):
        res = run_sync(run_migrations(cog_instance, config=get_connection_info()))
        self.assertIsInstance(res, str, "Should return a string")

    def test_diagnose_issues(self):
        res = run_sync(diagnose_issues(cog_instance, config=get_connection_info()))
        self.assertIsInstance(res, str, "Should return a string")

    def test_run_migrations_port_types(self):
        run_sync(ensure_database_exists(cog_instance, get_connection_info()))
        config = get_connection_info()
        for port in (int(config["port"]), str(config["port"])):
            with self.subTest(port=port):
                res = run_sync(
                    run_migrations(cog_instance, config={**config, "port": port})
                )
                self.assertIn("No migrations need to be run", res)

    def get_table_names(self) -> set[str]:
        """Get the names of the tables in the cog's database"""
        config = {**get_connection_info(), "database": db_name(cog_instance)}
        engine = run_sync(acquire_db_engine(config, ()))
        rows = run_sync(
            engine._run_in_new_connection(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            )
        )
        return {row["tablename"] for row in rows}

    def test_reverse_migration(self):
        config = get_connection_info()
        run_sync(ensure_database_exists(cog_instance, config))
        run_sync(create_migrations(cog_instance, config=config, is_shell=False))
        migration = next(migration_dir.glob("tests_postgres*.py")).read_text()
        migration_id = re.search(r'^ID = "(.+)"$', migration, re.MULTILINE)
        run_sync(run_migrations(cog_instance, config=config))
        self.assertIn("thing", self.get_table_names())
        res = run_sync(
            reverse_migration(cog_instance, config=config, timestamp=migration_id[1])
        )
        self.assertNotIn("thing", self.get_table_names(), res)

    def test_db_name_from_path(self):
        self.assertEqual(
            db_name(cog_instance),
            "tests_postgres",
            "Should return correct db name from Path",
        )

    def test_db_name_from_cog(self):
        class MockCog:
            qualified_name = "TestCog"

        mock_cog = MockCog()
        self.assertEqual(
            db_name(mock_cog), "testcog", "Should return lowercase cog name"
        )
