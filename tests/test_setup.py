import subprocess
import sys

from reliant_ai.storage.database import connect_database, initialize_database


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


def test_packaged_migration_applies_to_a_fresh_database(tmp_path):
    path = tmp_path / "setup.sqlite3"
    initialize_database(path)

    with connect_database(path) as database:
        assert database.execute("PRAGMA user_version").fetchone()[0] == 1
        assert database.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert database.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert database.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
