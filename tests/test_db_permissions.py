"""Tests for atomic 0600 permissions in db.connect and db.backup_database."""

from __future__ import annotations

import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from health_by import db as db_module


@contextmanager
def _umask(mask: int):
    old = os.umask(mask)
    try:
        yield
    finally:
        os.umask(old)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_connect_creates_new_db_atomically_at_0600_under_0022_umask(tmp_path, monkeypatch):
    db_path = tmp_path / "nested" / "health-by.db"
    observed_before_sqlite: list[int] = []
    real_sqlite_connect = db_module.sqlite3.connect

    def spy_sqlite_connect(database, *args, **kwargs):
        p = Path(database)
        assert p.exists(), "connect should pre-create the database file before sqlite3.connect"
        observed_before_sqlite.append(_mode(p))
        return real_sqlite_connect(database, *args, **kwargs)

    monkeypatch.setattr(db_module.sqlite3, "connect", spy_sqlite_connect)

    with _umask(0o022):
        conn = db_module.connect(db_path)
        try:
            db_module.migrate(conn)
            assert observed_before_sqlite == [0o600]
            assert _mode(db_path) == 0o600
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{db_path}{suffix}")
                if sidecar.exists():
                    assert (_mode(sidecar) & 0o077) == 0
        finally:
            conn.close()


def test_connect_tightens_preexisting_permissive_db_and_sidecars(tmp_path):
    db_path = tmp_path / "health-by.db"
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")

    with _umask(0o022):
        raw_conn = sqlite3.connect(str(db_path))
        raw_conn.execute("PRAGMA journal_mode=WAL")
        raw_conn.execute("CREATE TABLE t (x INT)")
        raw_conn.execute("INSERT INTO t VALUES (1)")
        raw_conn.commit()
        raw_conn.close()

        wal_path.touch()
        shm_path.touch()
        for p in (db_path, wal_path, shm_path):
            os.chmod(p, 0o644)
            assert _mode(p) == 0o644

        conn = db_module.connect(db_path)
        try:
            assert _mode(db_path) == 0o600
            if wal_path.exists():
                assert _mode(wal_path) == 0o600
            if shm_path.exists():
                assert _mode(shm_path) == 0o600
        finally:
            conn.close()


def test_connect_handles_memory_and_uri_without_filesystem_calls(monkeypatch):
    def fail_open(*args, **kwargs):
        raise AssertionError("os.open must not be called for :memory: or URI paths")

    def fail_chmod(*args, **kwargs):
        raise AssertionError("os.chmod must not be called for :memory: or URI paths")

    monkeypatch.setattr(db_module.os, "open", fail_open)
    monkeypatch.setattr(db_module.os, "chmod", fail_chmod)

    conn = db_module.connect(":memory:")
    try:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        conn.close()

    real_sqlite_connect = sqlite3.connect
    called_with: list[str] = []

    def fake_uri_connect(database, *args, **kwargs):
        called_with.append(str(database))
        return real_sqlite_connect(":memory:", *args, **kwargs)

    monkeypatch.setattr(db_module.sqlite3, "connect", fake_uri_connect)
    uri_conn = db_module.connect("file:memdb_perm_test?mode=memory&cache=shared")
    try:
        assert called_with == ["file:memdb_perm_test?mode=memory&cache=shared"]
    finally:
        uri_conn.close()


def test_connect_handles_concurrent_startup_race(tmp_path):
    db_path = tmp_path / "race" / "health-by.db"

    def open_and_close(_idx: int) -> int:
        conn = db_module.connect(db_path)
        try:
            return _mode(db_path)
        finally:
            conn.close()

    with _umask(0o022):
        with ThreadPoolExecutor(max_workers=8) as pool:
            modes = list(pool.map(open_and_close, range(8)))

    assert all(m == 0o600 for m in modes)
    assert _mode(db_path) == 0o600


def test_backup_database_never_exposes_permissive_temp_or_dest_file(tmp_path):
    db_path = tmp_path / "health-by.db"
    dest = tmp_path / "health-by.db.pre-compress.bak"

    with _umask(0o022):
        conn = db_module.connect(db_path)
        try:
            db_module.migrate(conn)
            conn.execute(
                "INSERT INTO raw_days (date, source, fetched_at, payload) VALUES (?, ?, ?, ?)",
                ("2026-06-01", "google-health", "2026-06-01T00:00:00Z", '{"secret":"health-data"}'),
            )
            conn.commit()

            observed_modes: list[tuple[str, int]] = []
            dest_existed_during_backup = False

            class ObservingConn:
                def __init__(self, inner: sqlite3.Connection):
                    self._inner = inner

                def backup(self, target: sqlite3.Connection, *args, **kwargs):
                    nonlocal dest_existed_during_backup
                    for entry in os.scandir(tmp_path):
                        if entry.name.endswith((".bak", ".tmp")):
                            observed_modes.append((entry.name, _mode(Path(entry.path))))
                    if dest.exists():
                        dest_existed_during_backup = True
                    return self._inner.backup(target, *args, **kwargs)

            result = db_module.backup_database(ObservingConn(conn), dest)
        finally:
            conn.close()

    assert result == dest
    assert not dest_existed_during_backup, "backup destination must not appear until os.replace"
    assert observed_modes, "expected to observe temporary backup file during conn.backup()"
    for name, mode in observed_modes:
        assert (mode & 0o077) == 0, f"permissive mode {oct(mode)} on {name}"
    assert _mode(dest) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []

    bak_conn = sqlite3.connect(str(dest))
    try:
        row = bak_conn.execute("SELECT payload FROM raw_days WHERE date = '2026-06-01'").fetchone()
        assert row[0] == '{"secret":"health-data"}'
    finally:
        bak_conn.close()


def test_backup_database_cleans_up_temp_file_on_backup_error(tmp_path):
    db_path = tmp_path / "health-by.db"
    dest = tmp_path / "health-by.db.bak"

    class FailingConn:
        def backup(self, _target: sqlite3.Connection, *args, **kwargs):
            raise sqlite3.OperationalError("simulated backup failure")

    with _umask(0o022):
        with pytest.raises(sqlite3.OperationalError, match="simulated backup failure"):
            db_module.backup_database(FailingConn(), dest)

    assert not dest.exists()
    assert list(tmp_path.glob(".*tmp*")) == []
    assert list(tmp_path.glob("*.tmp")) == []


def test_backup_database_cleans_up_temp_file_on_replace_error(tmp_path, monkeypatch):
    db_path = tmp_path / "health-by.db"
    dest = tmp_path / "health-by.db.bak"

    def fail_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(db_module.os, "replace", fail_replace)

    with _umask(0o022):
        conn = db_module.connect(db_path)
        try:
            db_module.migrate(conn)
            with pytest.raises(OSError, match="simulated replace failure"):
                db_module.backup_database(conn, dest)
        finally:
            conn.close()

    assert not dest.exists()
    assert list(tmp_path.glob(".*tmp*")) == []
    assert list(tmp_path.glob("*.tmp")) == []
