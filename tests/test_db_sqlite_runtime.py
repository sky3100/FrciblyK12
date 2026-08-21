from __future__ import annotations

from core import db as db_module


def test_sqlite_busy_timeout_and_startup_wal_configuration(tmp_path, monkeypatch):
    database_path = tmp_path / "runtime.db"
    database_engine = db_module.create_database_engine(f"sqlite:///{database_path}")
    monkeypatch.setattr(db_module, "engine", database_engine)

    try:
        with database_engine.connect() as connection:
            timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
            mode_before = connection.exec_driver_sql("PRAGMA journal_mode").scalar_one()

        assert timeout == 30_000
        assert str(mode_before).lower() != "wal"
        assert db_module._configure_sqlite_journal_mode() == "wal"

        with database_engine.connect() as connection:
            mode_after = connection.exec_driver_sql("PRAGMA journal_mode").scalar_one()
        assert str(mode_after).lower() == "wal"
    finally:
        database_engine.dispose()
