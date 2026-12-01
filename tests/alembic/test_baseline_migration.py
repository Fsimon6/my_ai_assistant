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


def _assert_common_schema(db: Path) -> None:
    with sqlite3.connect(str(db)) as conn:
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

    assert version == [("259b427a1391",)]
    assert {"conversations", "texts", "users", "user_session", "ai_characters"} <= tables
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


def verify() -> None:
    from backend.database import Base
    from backend.database.orm_base import Base as OrmBase
    from backend import models  # noqa: F401

    assert Base is OrmBase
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

    assert not temp.exists()
    assert not db.exists()


if __name__ == "__main__":
    verify()
    print("alembic baseline verification: PASS")