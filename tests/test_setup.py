from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys


def test_installed_cli_checks_the_environment():
    result = subprocess.run(
        [sys.executable, "-m", "reliant_ai", "doctor"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )

    assert "Python " in result.stdout
    assert "SQLite " in result.stdout
    assert "Setup check passed." in result.stdout


def test_reviewed_schema_applies_to_a_fresh_database(tmp_path):
    root = Path(__file__).resolve().parents[1]
    schema = (root / "docs" / "contracts" / "schema.sql").read_text(encoding="utf-8")

    with closing(sqlite3.connect(tmp_path / "setup.sqlite3")) as database:
        database.executescript(schema)

        assert database.execute("PRAGMA user_version").fetchone() == (1,)
        assert database.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert database.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert database.execute("PRAGMA integrity_check").fetchone() == ("ok",)
