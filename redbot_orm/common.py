import asyncio
import inspect
import os
import re
import subprocess
import sys
import typing as t
from pathlib import Path

from discord.ext import commands
from redbot.core.data_manager import cog_data_path

from .errors import MigrationError

# Default limits in seconds. A migration that rewrites a large table can take
# minutes, so its limit is only meant to catch one that is stuck.
MIGRATION_TIMEOUT = 600
DIAGNOSE_TIMEOUT = 60


def get_root(cog_instance: commands.Cog | Path) -> Path:
    """Get the root path of the cog"""
    if isinstance(cog_instance, Path):
        return cog_instance
    return Path(inspect.getfile(cog_instance.__class__)).parent


def is_unc_path(path: Path) -> bool:
    """Check if path is a UNC path"""
    return path.is_absolute() and str(path).startswith("\\\\")


def is_windows() -> bool:
    """Check if the OS is Windows"""
    return os.name == "nt"


def find_piccolo_executable() -> Path:
    """Find the piccolo executable in the system's PATH."""
    for path in os.environ["PATH"].split(os.pathsep):
        for executable_name in ["piccolo", "piccolo.exe"]:
            executable = Path(path) / executable_name
            if executable.exists():
                return executable

    # Fetch the lib path from downloader
    lib_path = cog_data_path(raw_name="Downloader") / "lib"
    if lib_path.exists():
        for folder in lib_path.iterdir():
            for executable_name in ["piccolo", "piccolo.exe"]:
                executable = folder / executable_name
                if executable.exists():
                    return executable

    # Check if lib was installed manually in the venv
    default_path = Path(sys.executable).parent / "piccolo"
    if default_path.exists():
        return default_path

    raise FileNotFoundError("Piccolo package not found!")


def get_piccolo_command() -> list[str]:
    """Get the command prefix used to execute Piccolo CLI commands.

    Piccolo runs as a module of the current Python, and get_env passes on the
    current sys.path, so it is the same Piccolo install this process uses.
    """
    return [sys.executable, "-m", "piccolo.main"]


def get_env(
    cog_instance: commands.Cog | Path,
    postgres_config: dict[str, t.Any] | None = None,
) -> dict[str, t.Any]:
    """Create mock environment for subprocess"""
    env = os.environ.copy()
    if "PICCOLO_CONF" not in env:
        # Dont want to overwrite the user's config
        env["PICCOLO_CONF"] = "db.piccolo_conf"
        if postgres_config is None:
            # The scaffolded config picks Postgres if any of these are set
            for key in [key for key in env if key.startswith("POSTGRES_")]:
                del env[key]
    env["APP_NAME"] = get_root(cog_instance).stem

    # Let the subprocess import everything this process can. In a running bot,
    # sys.path includes the folder where Downloader installs cog requirements.
    # The cog's folder is left out because PYTHONPATH comes before the standard
    # library, so a module such as abc.py in the cog would replace Python's own.
    root = get_root(cog_instance).resolve()
    paths = [*sys.path, *env.get("PYTHONPATH", "").split(os.pathsep)]
    env["PYTHONPATH"] = os.pathsep.join(
        dict.fromkeys(
            os.path.abspath(path)
            for path in paths
            if path and Path(path).resolve() != root
        )
    )
    if isinstance(cog_instance, Path):
        env["DB_PATH"] = str(cog_instance / "db.sqlite")
    else:
        env["DB_PATH"] = str(cog_data_path(cog_instance) / "db.sqlite")
    if is_windows():
        env["PYTHONIOENCODING"] = "utf-8"
    # Otherwise a command that gets stopped loses the output it had buffered
    env["PYTHONUNBUFFERED"] = "1"
    if postgres_config is not None:
        env["POSTGRES_USER"] = postgres_config.get("user", "postgres")
        env["POSTGRES_PASSWORD"] = postgres_config.get("password", "postgres")
        env["POSTGRES_DATABASE"] = postgres_config.get("database", "postgres")
        env["POSTGRES_HOST"] = postgres_config.get("host", "localhost")
        env["POSTGRES_PORT"] = str(postgres_config.get("port", "5432"))
    return env


def _sanitize_output(text: str) -> str:
    """Remove color codes, and emojis that can cause encoding issues on some terminals"""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    replacements = {
        "👍": "[OK]",
        "🚀": "[LAUNCH]",
        "✅": "[DONE]",
        "❌": "[FAIL]",
        "⚠️": "[WARN]",
        "🔧": "[FIX]",
    }
    for emoji, replacement in replacements.items():
        text = text.replace(emoji, replacement)
    return text


async def run_shell(
    cog_instance: commands.Cog | Path,
    commands: list[str],
    is_shell: bool,
    postgres_config: dict[str, t.Any] | None = None,
    *,
    check: bool = False,
    timeout: float | None = None,
) -> str:
    """Run a command in a separate thread

    With is_shell=True the output goes straight to the terminal and the return
    value is an empty string. With is_shell=False the command gets no input, so
    one that asks a question fails instead of waiting for an answer.

    With check=True a command that fails raises MigrationError with everything
    it printed. Otherwise a failure looks the same as success to the caller.

    A command that runs longer than timeout seconds is stopped and counts as
    failed. A line that says so is added to the output.
    """

    def _exe() -> str:
        # Passing the list without a shell keeps arguments with spaces intact
        try:
            res = subprocess.run(
                commands,
                stdin=None if is_shell else subprocess.DEVNULL,
                stdout=sys.stdout if is_shell else subprocess.PIPE,
                stderr=sys.stdout if is_shell else subprocess.PIPE,
                cwd=str(get_root(cog_instance)),
                env=get_env(cog_instance, postgres_config),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            notice = f"\nStopped because it ran longer than {timeout:g} seconds\n"
            output = (e.stdout or b"") + notice.encode()
            res = subprocess.CompletedProcess(commands, 1, output, e.stderr)
        if check and res.returncode != 0:
            # Piccolo prints most errors to stdout, but a crash goes to stderr
            output = (res.stdout or b"") + (res.stderr or b"")
            raise MigrationError(
                _sanitize_output(output.decode(encoding="utf-8", errors="ignore"))
            )
        if not res.stdout:
            return ""
        return _sanitize_output(res.stdout.decode(encoding="utf-8", errors="ignore"))

    return await asyncio.to_thread(_exe)
