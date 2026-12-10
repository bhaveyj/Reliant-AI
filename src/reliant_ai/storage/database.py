from collections.abc import Iterator
from contextlib import closing, contextmanager
from importlib.resources import files
from pathlib import Path
import sqlite3
from time import monotonic, sleep


SCHEMA_VERSION = 1
BUSY_TIMEOUT_SECONDS = 5


class UnsupportedSchemaError(RuntimeError):
    """The database was created by a different schema version."""


@contextmanager
def connect_database(
    path: str | Path, *, create: bool = False
) -> Iterator[sqlite3.Connection]:
    mode = "rwc" if create else "rw"
    uri = f"{Path(path).resolve().as_uri()}?mode={mode}"
    with closing(sqlite3.connect(
        uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS, autocommit=True,
    )) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        yield connection


@contextmanager
def write_transaction(connection: sqlite3.Connection) -> Iterator[None]:
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _enable_wal(connection: sqlite3.Connection) -> None:
    # The journal-mode transition can return SQLITE_BUSY without waiting
    # when another process is opening the same new database.
    deadline = monotonic() + BUSY_TIMEOUT_SECONDS
    while True:
        try:
            mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
            sleep(0.025)
        else:
            if mode != "wal":
                raise sqlite3.OperationalError("The database could not enable write-ahead logging.")
            return


def initialize_database(path: str | Path) -> None:
    database_path = Path(path)
    database_path.parent.mkdir(parents=True, exist_ok=True)

    with connect_database(database_path, create=True) as connection:
        _enable_wal(connection)
        with write_transaction(connection):
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            if version != 0:
                raise UnsupportedSchemaError(f"Unsupported SQLite schema version {version}.")

            migration = files("reliant_ai.storage").joinpath("migrations", "001_initial.sql")
            connection.executescript(migration.read_text(encoding="utf-8"))
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
