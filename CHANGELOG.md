# Changelog

## 1.1.0

### Changes that can affect your cog

- `register_cog` now raises `MigrationError` when a migration fails. Before, it logged the problem and returned a database whose tables did not match the cog's code. If your cog catches errors from `register_cog` to fall back to SQLite, let `MigrationError` through. The README has an example.
- Migrations that run longer than 10 minutes are stopped and count as failed. Use `migration_timeout` on `register_cog`, or `timeout` on `run_migrations` and `reverse_migration`, to change the limit.
- `register_cog` no longer enables the `uuid-ossp` Postgres extension by default. New `UUID` columns do not need it, and databases that already have it keep it. Pass `extensions=("uuid-ossp",)` if your own SQL uses it.
- SQLite connections now stay open until the cog closes them. Add `await self.db.close_connection_pool()` to `cog_unload`, as Postgres cogs already do. Without it the file stays open until the cog is loaded again or the bot stops.
- SQLite databases switch to write-ahead logging, which adds a `db.sqlite-wal` and a `db.sqlite-shm` file while the cog is loaded. Copy all three files if you back up the database of a running bot.
- SQLite transactions start as `IMMEDIATE` instead of `DEFERRED`.
- Postgres 13 or newer and Piccolo 1.40 or newer are required.
- `orjson`, `ipython` and `uvloop` are no longer installed with the package. If your cog uses one of them, add it to your own requirements.

### Faster SQLite

- Queries reuse open connections instead of opening the file each time. In a test on a 33 MB database, single inserts were about 25 times faster and reads by ID about 5 times faster.
- Reads and writes no longer block each other, and many writes at once no longer fail with `database is locked`.

### Fixes

- Migrations run with the bot's own Python, even when another `piccolo` comes first on `PATH`.
- Migration descriptions with spaces are saved in full. Before, the extra words were read as other options, which could skip Piccolo's rename question and drop the column.
- SQLite cogs no longer migrate a Postgres database when the bot's environment has `POSTGRES_*` variables.
- A Postgres `port` given as a number no longer crashes.
- `reverse_migration` no longer hangs waiting for an answer.
- Failed migrations are logged as errors.
- Captured output no longer contains color codes.
- `build.py` works when no bot is running, and `python-dotenv`, which it needs, is installed with the package.
- The scaffolded `build.py` no longer prints "No migration changes detected." after it creates a migration. This only reaches newly scaffolded cogs. In an existing `build.py`, delete the `if not result:` block and the `print(result)` line after it.
