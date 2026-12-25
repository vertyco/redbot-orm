class BaseORMError(Exception):
    """Base class for all ORM-related errors."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class ConnectionTimeoutError(BaseORMError):
    """Raised when connecting to the Postgres database takes too long."""


class UNCPathError(BaseORMError):
    """Raised when the cog is on a network (UNC) path, which is not supported."""


class DirectoryError(BaseORMError):
    """Raised when the cog's folder is missing, not writable or has no piccolo_app.py."""


class MigrationError(BaseORMError):
    """Raised when a cog's migrations fail to run. The message includes Piccolo's output."""
