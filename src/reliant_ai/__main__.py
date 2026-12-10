from argparse import ArgumentParser
from collections.abc import Sequence
from contextlib import closing
import sqlite3
import sys


def main(argv: Sequence[str] | None = None) -> int:
    parser = ArgumentParser(prog="python -m reliant_ai")
    parser.add_argument(
        "command",
        choices=("doctor",),
        help="doctor checks the local Python and SQLite setup",
    )
    parser.parse_args(argv)

    print(f"Python {sys.version.split()[0]}")
    print(f"SQLite {sqlite3.sqlite_version}")

    try:
        with closing(sqlite3.connect(":memory:")) as database:
            database.execute("CREATE TABLE probe (value TEXT NOT NULL) STRICT")
            database.execute("SELECT json_valid('{}')").fetchone()
    except sqlite3.Error as error:
        print(f"Setup check failed. SQLite needs STRICT tables and JSON support. {error}", file=sys.stderr)
        return 1

    print("Setup check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
