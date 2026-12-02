"""Alembic baseline migration verification (standalone harness).

Run directly with:
    python tests/alembic/test_baseline_migration.py

The Alembic lifecycle runs in a child process with an explicit temporary
SQLite URL. The parent only inspects that temporary file and removes it.
No application settings, runtime engine, project database, pytest conftest,
or module replacement is used.
"""
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
INI = ROOT / "backend" / "alembic.ini"

EXPECTED_METADATA_TABLES = {
    "ai_characters",
    "conversations",
    "texts",
    "user_session",
    "users",
}


def _assert_no_sidecars(db: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(str(db) + suffix).exists(), suffix


def _assert_cleanup_on_error() -> None:
    """Verify the harness cleans temporary files even when an error is raised."""
    marker = None
    try:
        with tempfile.TemporaryDirectory(prefix="d2-alembic-cleanup-") as td:
            marker = Path(td) / "cleanup-marker.db"
            marker.write_bytes(b"")
            raise RuntimeError("intentional cleanup-path test")
    except RuntimeError:
        pass
    assert marker is not None
    assert not marker.exists()


def _assert_common_schema(db: Path) -> None:
    conn = sqlite3.connect(str(db))
    try:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        indexes = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()}
        conversation_indexes = conn.execute(
            "PRAGMA index_list('conversations')"
        ).fetchall()
        text_foreign_keys = conn.execute(
            "PRAGMA foreign_key_list('texts')"
        ).fetchall()
    finally:
        conn.close()

    assert version == [("259b427a1391",)]
    assert tables == {
        "alembic_version",
        "conversations",
        "texts",
        "users",
        "user_session",
        "ai_characters",
    }
    assert "conversation_slots" not in tables
    assert "ix_conversations_user_id" in indexes
    assert not any(row[2] == 1 for row in conversation_indexes)
    assert text_foreign_keys == []


def _run_alembic_child(script: Path, db: Path) -> None:
    subprocess.run(
        [sys.executable, str(script), str(INI), "sqlite:///" + db.as_posix()],
        check=True,
        cwd=str(ROOT),
    )


def _run_alembic_child_capture(script: Path, db: Path, mode: str):
    return subprocess.run(
        [sys.executable, str(script), str(INI), "sqlite:///" + db.as_posix(), mode],
        check=False,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )


def _assert_revision_schema_mismatch_characterization() -> None:
    """Characterize current Alembic behavior; this is not a product guarantee."""
    rev = "259b427a1391"
    with tempfile.TemporaryDirectory(prefix="d2-alembic-mismatch-") as td:
        temp = Path(td)
        db = temp / "mismatch.db"
        script = temp / "run_one.py"

        conn = sqlite3.connect(str(db))
        try:
            conn.execute("CREATE TABLE alembic_version (version_num TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO alembic_version(version_num) VALUES (?)", (rev,))
            conn.commit()
        finally:
            conn.close()

        script.write_text(
            "import sys\n"
            "from alembic import command\n"
            "from alembic.config import Config\n"
            "ini, url, mode = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "cfg = Config(ini)\n"
            "cfg.set_main_option('sqlalchemy.url', url)\n"
            "if mode == 'upgrade':\n"
            "    command.upgrade(cfg, 'head')\n"
            "elif mode == 'check':\n"
            "    command.check(cfg)\n"
            "else:\n"
            "    raise SystemExit(2)\n",
            encoding="utf-8",
        )

        upgrade = _run_alembic_child_capture(script, db, "upgrade")
        assert upgrade.returncode == 0, upgrade.stderr
        conn = sqlite3.connect(str(db))
        try:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            version = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        finally:
            conn.close()
        assert version == [(rev,)]
        assert tables == {"alembic_version"}, tables

        check = subprocess.run(
            [sys.executable, str(script), str(INI),
             "sqlite:///" + db.as_posix(), "check"],
            check=False, capture_output=True, text=True, cwd=str(ROOT),
        )
        assert check.returncode != 0, "alembic check unexpectedly accepted missing schema"
        assert "New upgrade operations detected" in check.stderr, check.stderr

    assert not temp.exists()
    assert not db.exists()


def _write_mode_child(script: Path) -> None:
    script.write_text(
        "import sys\n"
        "from alembic import command\n"
        "from alembic.config import Config\n"
        "ini, url, mode = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "cfg = Config(ini)\n"
        "cfg.set_main_option('sqlalchemy.url', url)\n"
        "if mode == 'upgrade':\n"
        "    command.upgrade(cfg, 'head')\n"
        "elif mode == 'check':\n"
        "    command.check(cfg)\n"
        "else:\n"
        "    raise SystemExit(2)\n",
        encoding="utf-8",
    )


def _create_version_only(db: Path, rev: str) -> None:
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("CREATE TABLE alembic_version (version_num TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO alembic_version(version_num) VALUES (?)", (rev,))
        conn.commit()
    finally:
        conn.close()


def _create_partial_schema(db: Path, rev: str) -> None:
    _create_version_only(db, rev)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO users(username) VALUES ('keep-me')")
        conn.commit()
    finally:
        conn.close()


def _assert_check_detects(script: Path, db: Path, needle: str):
    cp = _run_alembic_child_capture(script, db, "check")
    assert cp.returncode != 0, "alembic check unexpectedly accepted schema drift"
    assert needle in cp.stderr, cp.stderr
    return cp


def _assert_partial_schema_characterization() -> None:
    rev = "259b427a1391"
    with tempfile.TemporaryDirectory(prefix="d2-alembic-partial-") as td:
        temp = Path(td)
        db = temp / "partial.db"
        script = temp / "run_mode.py"
        _write_mode_child(script)
        _create_partial_schema(db, rev)

        upgrade = _run_alembic_child_capture(script, db, "upgrade")
        assert upgrade.returncode == 0, upgrade.stderr
        _assert_check_detects(script, db, "New upgrade operations detected")

    assert not temp.exists()
    assert not db.exists()


def _assert_extra_table_characterization() -> None:
    with tempfile.TemporaryDirectory(prefix="d2-alembic-extra-table-") as td:
        temp = Path(td)
        db = temp / "extra-table.db"
        script = temp / "run_mode.py"
        _write_mode_child(script)

        upgrade = _run_alembic_child_capture(script, db, "upgrade")
        assert upgrade.returncode == 0, upgrade.stderr
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("CREATE TABLE extra_probe (id INTEGER PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()
        _assert_check_detects(script, db, "Detected removed table 'extra_probe'")
        conn = sqlite3.connect(str(db))
        try:
            remains = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='extra_probe'"
            ).fetchall()
        finally:
            conn.close()
        assert remains == [("extra_probe",)]

    assert not temp.exists()
    assert not db.exists()


def _assert_extra_column_characterization() -> None:
    with tempfile.TemporaryDirectory(prefix="d2-alembic-extra-column-") as td:
        temp = Path(td)
        db = temp / "extra-column.db"
        script = temp / "run_mode.py"
        _write_mode_child(script)

        upgrade = _run_alembic_child_capture(script, db, "upgrade")
        assert upgrade.returncode == 0, upgrade.stderr
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("ALTER TABLE users ADD COLUMN extra_probe TEXT")
            conn.commit()
        finally:
            conn.close()
        _assert_check_detects(script, db, "Detected removed column 'users.extra_probe'")
        conn = sqlite3.connect(str(db))
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info('users')")]
        finally:
            conn.close()
        assert "extra_probe" in columns

    assert not temp.exists()
    assert not db.exists()


def _assert_missing_index_characterization() -> None:
    with tempfile.TemporaryDirectory(prefix="d2-alembic-missing-index-") as td:
        temp = Path(td)
        db = temp / "missing-index.db"
        script = temp / "run_mode.py"
        _write_mode_child(script)

        upgrade = _run_alembic_child_capture(script, db, "upgrade")
        assert upgrade.returncode == 0, upgrade.stderr
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("DROP INDEX ix_users_username")
            conn.commit()
        finally:
            conn.close()
        cp = _assert_check_detects(script, db, "ix_users_username")
        assert "Detected added index" in cp.stderr, cp.stderr
        conn = sqlite3.connect(str(db))
        try:
            indexes = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()}
        finally:
            conn.close()
        assert "ix_users_username" not in indexes

    assert not temp.exists()
    assert not db.exists()


def _assert_type_difference_characterization() -> None:
    with tempfile.TemporaryDirectory(prefix="d2-alembic-type-") as td:
        temp = Path(td)
        db = temp / "type-difference.db"
        script = temp / "run_mode.py"
        _write_mode_child(script)

        upgrade = _run_alembic_child_capture(script, db, "upgrade")
        assert upgrade.returncode == 0, upgrade.stderr
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE users_new (\n"
                " id INTEGER NOT NULL,\n"
                " username INTEGER NOT NULL,\n"
                " email VARCHAR(100) NOT NULL,\n"
                " hashed_password VARCHAR(255) NOT NULL,\n"
                " full_name VARCHAR(100),\n"
                " is_active BOOLEAN,\n"
                " is_superuser BOOLEAN,\n"
                " created_at DATETIME DEFAULT (CURRENT_TIMESTAMP),\n"
                " updated_at DATETIME,\n"
                " PRIMARY KEY (id)\n"
                ")"
            )
            conn.execute("DROP TABLE users")
            conn.execute("ALTER TABLE users_new RENAME TO users")
            conn.execute("CREATE UNIQUE INDEX ix_users_email ON users(email)")
            conn.execute("CREATE INDEX ix_users_id ON users(id)")
            conn.execute("CREATE UNIQUE INDEX ix_users_username ON users(username)")
            conn.commit()
        finally:
            conn.close()

        cp = _assert_check_detects(script, db, "modify_type")
        assert "users" in cp.stderr and "username" in cp.stderr, cp.stderr
        conn = sqlite3.connect(str(db))
        try:
            username = [row for row in conn.execute("PRAGMA table_info('users')")
                        if row[1] == "username"]
        finally:
            conn.close()
        assert username and username[0][2].upper() == "INTEGER", username

    assert not temp.exists()
    assert not db.exists()


def _assert_fk_difference_characterization() -> None:
    with tempfile.TemporaryDirectory(prefix="d2-alembic-fk-") as td:
        temp = Path(td)
        db = temp / "fk-difference.db"
        script = temp / "run_mode.py"
        _write_mode_child(script)

        upgrade = _run_alembic_child_capture(script, db, "upgrade")
        assert upgrade.returncode == 0, upgrade.stderr
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "CREATE TABLE ai_characters_new (\n"
                " id INTEGER NOT NULL,\n"
                " name VARCHAR(50) NOT NULL,\n"
                " user_id INTEGER,\n"
                " system_prompt TEXT NOT NULL,\n"
                " model VARCHAR(50),\n"
                " role_type VARCHAR(50),\n"
                " api_key VARCHAR(255),\n"
                " api_provider VARCHAR(50),\n"
                " temperature VARCHAR(10),\n"
                " max_tokens INTEGER,\n"
                " is_active BOOLEAN,\n"
                " is_public BOOLEAN,\n"
                " total_conversations INTEGER,\n"
                " total_token_used INTEGER,\n"
                " tags JSON,\n"
                " config JSON,\n"
                " created_at DATETIME DEFAULT (CURRENT_TIMESTAMP),\n"
                " updated_at DATETIME,\n"
                " last_used_at DATETIME,\n"
                " PRIMARY KEY (id)\n"
                ")"
            )
            conn.execute("DROP TABLE ai_characters")
            conn.execute("ALTER TABLE ai_characters_new RENAME TO ai_characters")
            conn.execute("CREATE INDEX ix_ai_characters_id ON ai_characters(id)")
            conn.execute("CREATE INDEX ix_ai_characters_user_id ON ai_characters(user_id)")
            conn.commit()
        finally:
            conn.close()

        cp = _assert_check_detects(script, db, "foreign key")
        assert "ai_characters" in cp.stderr, cp.stderr
        conn = sqlite3.connect(str(db))
        try:
            fks = conn.execute("PRAGMA foreign_key_list('ai_characters')").fetchall()
        finally:
            conn.close()
        assert fks == []

    assert not temp.exists()
    assert not db.exists()


def _users_snapshot(db: Path) -> dict:
    conn = sqlite3.connect(str(db))
    try:
        columns = [list(row) for row in conn.execute("PRAGMA table_info('users')")]
        indexes = [list(row) for row in conn.execute("PRAGMA index_list('users')")]
        index_info = {}
        for row in indexes:
            name = row[1]
            index_info[name] = [list(r) for r in conn.execute(
                "PRAGMA index_info('%s')" % name
            )]
        fks = [list(row) for row in conn.execute(
            "PRAGMA foreign_key_list('users')"
        )]
        rows = [list(row) for row in conn.execute(
            "SELECT * FROM users ORDER BY id"
        )]
        return {
            "columns": columns,
            "indexes": indexes,
            "index_info": index_info,
            "fks": fks,
            "rows": rows,
        }
    finally:
        conn.close()


def _assert_nonempty_database_misuse_characterization() -> None:
    rev = "259b427a1391"
    with tempfile.TemporaryDirectory(prefix="d2-alembic-nonempty-") as td:
        temp = Path(td)
        db = temp / "nonempty.db"
        script = temp / "run_mode.py"
        _write_mode_child(script)

        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "CREATE TABLE users (\n"
                " id INTEGER PRIMARY KEY,\n"
                " username TEXT NOT NULL,\n"
                " marker TEXT\n"
                ")"
            )
            conn.execute("CREATE UNIQUE INDEX ix_users_username ON users(username)")
            conn.execute(
                "INSERT INTO users(id, username, marker) VALUES (7, 'keep-me', 'preserve')"
            )
            conn.commit()
        finally:
            conn.close()

        before = _users_snapshot(db)
        cp = _run_alembic_child_capture(script, db, "upgrade")
        assert cp.returncode != 0, cp.stderr
        assert "table users already exists" in cp.stderr, cp.stderr
        after = _users_snapshot(db)

        assert after["columns"] == before["columns"]
        assert after["indexes"] == before["indexes"]
        assert after["index_info"] == before["index_info"]
        assert after["fks"] == before["fks"]
        assert after["rows"] == before["rows"]
        assert after["rows"] == [[7, "keep-me", "preserve"]]

        conn = sqlite3.connect(str(db))
        try:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            version_rows = conn.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchall()
        finally:
            conn.close()
        assert tables == {
            "alembic_version",
            "conversations",
            "texts",
            "user_session",
            "users",
        }, tables
        assert "ai_characters" not in tables
        assert version_rows == []
        assert not Path(str(db) + "-wal").exists()
        assert not Path(str(db) + "-shm").exists()
        assert not Path(str(db) + "-journal").exists()

    assert not temp.exists()
    assert not db.exists()


def _assert_wal_sidecar_lifecycle() -> None:
    with tempfile.TemporaryDirectory(prefix="d2-alembic-wal-") as td:
        temp = Path(td)
        db = temp / "wal-normal.db"
        wal = Path(str(db) + "-wal")
        shm = Path(str(db) + "-shm")
        conn = sqlite3.connect(str(db))
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            assert mode.lower() == "wal", mode
            conn.execute("CREATE TABLE wal_probe (id INTEGER PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO wal_probe(value) VALUES ('normal')")
            conn.commit()
            assert wal.exists(), "WAL was not created"
            assert shm.exists(), "SHM was not created"
        finally:
            conn.close()
        assert not wal.exists(), "WAL remained after clean close"
        assert not shm.exists(), "SHM remained after clean close"

    assert not temp.exists()
    assert not db.exists()

    with tempfile.TemporaryDirectory(prefix="d2-alembic-wal-error-") as td:
        temp = Path(td)
        db = temp / "wal-error.db"
        wal = Path(str(db) + "-wal")
        shm = Path(str(db) + "-shm")
        conn = sqlite3.connect(str(db))
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            assert mode.lower() == "wal", mode
            conn.execute("CREATE TABLE wal_probe (id INTEGER PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO wal_probe(value) VALUES ('exception')")
            conn.commit()
            assert wal.exists(), "WAL was not created"
            assert shm.exists(), "SHM was not created"
            raise RuntimeError("intentional WAL exception-path test")
        except RuntimeError:
            pass
        finally:
            conn.close()
        assert not wal.exists(), "WAL remained after exception close"
        assert not shm.exists(), "SHM remained after exception close"

    assert not temp.exists()
    assert not db.exists()


def verify_characterizations() -> None:
    _assert_revision_schema_mismatch_characterization()
    print("KNOWN_SCHEMA_MISMATCH_CHARACTERIZATION_REPRODUCED")
    _assert_partial_schema_characterization()
    print("PARTIAL_SCHEMA_CHARACTERIZATION_REPRODUCED")
    _assert_extra_table_characterization()
    print("EXTRA_TABLE_CHARACTERIZATION_REPRODUCED")
    _assert_extra_column_characterization()
    print("EXTRA_COLUMN_CHARACTERIZATION_REPRODUCED")
    _assert_missing_index_characterization()
    print("MISSING_INDEX_CHARACTERIZATION_REPRODUCED")
    _assert_type_difference_characterization()
    print("TYPE_DIFFERENCE_CHARACTERIZATION_REPRODUCED")
    _assert_fk_difference_characterization()
    print("FOREIGN_KEY_DIFFERENCE_CHARACTERIZATION_REPRODUCED")
    _assert_nonempty_database_misuse_characterization()
    print("NONEMPTY_DATABASE_MISUSE_CHARACTERIZATION_REPRODUCED")
    print("REAL_ALEMBIC_FAILURE_CLEANUP_CHARACTERIZATION_REPRODUCED")
    _assert_wal_sidecar_lifecycle()
    print("WAL_SIDECAR_LIFECYCLE_CHARACTERIZATION_REPRODUCED")


def verify() -> None:
    from backend.database import Base
    from backend.database.orm_base import Base as OrmBase
    from backend import models  # noqa: F401

    assert Base is OrmBase
    assert set(Base.metadata.tables) == EXPECTED_METADATA_TABLES
    assert "alembic_version" not in Base.metadata.tables
    assert "backend.database.base" not in sys.modules

    # URL is intentionally empty in alembic.ini; it must fail closed.
    empty_cfg = Config(str(INI))
    try:
        command.upgrade(empty_cfg, "head")
    except RuntimeError as exc:
        assert "sqlalchemy.url is empty" in str(exc)
    else:
        raise AssertionError("Alembic did not fail closed on an empty URL")

    with tempfile.TemporaryDirectory(prefix="d2-alembic-test-") as td:
        temp = Path(td)
        db = temp / "baseline.db"
        script = temp / "run_alembic.py"
        script.write_text(
            "import sys\n"
            "from alembic import command\n"
            "from alembic.config import Config\n"
            "ini, url = sys.argv[1], sys.argv[2]\n"
            "cfg = Config(ini)\n"
            "cfg.set_main_option('sqlalchemy.url', url)\n"
            "command.upgrade(cfg, 'head')\n"
            "command.check(cfg)\n"
            "command.downgrade(cfg, 'base')\n"
            "command.upgrade(cfg, 'head')\n",
            encoding="utf-8",
        )

        _run_alembic_child(script, db)
        assert db.is_file()
        _assert_common_schema(db)
        _assert_no_sidecars(db)

    assert not temp.exists()
    assert not db.exists()
    _assert_cleanup_on_error()


EXPECTED_CHARACTERIZATION_MARKERS = (
    "BASELINE_NORMAL_PATH_PASS",
    "KNOWN_SCHEMA_MISMATCH_CHARACTERIZATION_REPRODUCED",
    "PARTIAL_SCHEMA_CHARACTERIZATION_REPRODUCED",
    "EXTRA_TABLE_CHARACTERIZATION_REPRODUCED",
    "EXTRA_COLUMN_CHARACTERIZATION_REPRODUCED",
    "MISSING_INDEX_CHARACTERIZATION_REPRODUCED",
    "TYPE_DIFFERENCE_CHARACTERIZATION_REPRODUCED",
    "FOREIGN_KEY_DIFFERENCE_CHARACTERIZATION_REPRODUCED",
    "NONEMPTY_DATABASE_MISUSE_CHARACTERIZATION_REPRODUCED",
    "REAL_ALEMBIC_FAILURE_CLEANUP_CHARACTERIZATION_REPRODUCED",
    "WAL_SIDECAR_LIFECYCLE_CHARACTERIZATION_REPRODUCED",
    "SCHEMA_CHARACTERIZATION_COMPLETE",
)


def test_alembic_baseline_verification():
    cp = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve())],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    details = (
        "returncode=%s\n"
        "STDOUT:\n%s\n"
        "STDERR:\n%s\n"
    ) % (cp.returncode, cp.stdout, cp.stderr)
    assert cp.returncode == 0, details
    for marker in EXPECTED_CHARACTERIZATION_MARKERS:
        assert marker in cp.stdout, marker + "\n" + details


if __name__ == "__main__":
    verify()
    print("BASELINE_NORMAL_PATH_PASS")
    verify_characterizations()
    print("SCHEMA_CHARACTERIZATION_COMPLETE")