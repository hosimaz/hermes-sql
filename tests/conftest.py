"""Fixtures: the plugin bound as ``hermes_sql``, a stand-in for Hermes, and a fake database driver.

The fake driver models what the real drivers do (checked on PostgreSQL 16,
MariaDB 10.11, MySQL 8.4 and ClickHouse 25.8): one statement per session, a
read-only session refuses changes, rows arrive as an iterator, a wrong password
is an ``auth`` error. It records who connected and what was sent.
``test_drivers_live.py`` runs the real drivers against real servers when their
addresses are given.

No network and no Hermes install needed. This directory has no ``__init__.py``
on purpose, so it can never shadow the plugin package.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PKG = "hermes_sql"


def _bind():
    if PKG in sys.modules:
        return sys.modules[PKG]
    spec = importlib.util.spec_from_file_location(PKG, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = mod
    spec.loader.exec_module(mod)
    return mod


_bind()

from hermes_sql import account, credentials, drivers  # noqa: E402
from hermes_sql.drivers.base import DatabaseError, Driver, Session  # noqa: E402

_WRITES = ("insert", "update", "delete", "create", "drop", "alter", "truncate")


class FakeDatabase(Driver):
    """One fake server for every engine."""

    def __init__(self):
        self.users = {}          # user -> password
        self.opened = []         # (engine, host, user, password, read_only)
        self.statements = []     # (user, read_only, sql)
        self.rows = [[i, f"c{i}"] for i in range(1, 2001)]
        self.columns = [{"name": "id", "type": "int4"}, {"name": "customer", "type": "text"}]
        self.table_list = [{"schema": "public", "name": "orders", "kind": "table", "rows": 2000},
                           {"schema": "public", "name": "order_items", "kind": "table", "rows": 9000}]
        self.closed = 0
        self.fail = None         # a DatabaseError to raise on the next statement

    def open(self, target, *, read_only=True):
        self.opened.append((target.engine, target.host, target.user, target.password, read_only))
        if self.users.get(target.user) != target.password:
            raise DatabaseError(f"the database refused the login of {target.user}", "auth")
        return FakeSession(self, target, read_only)


class FakeSession(Session):
    version = "Fake 1.0"

    def __init__(self, db, target, read_only):
        self.db, self.target, self.read_only = db, target, read_only

    def _sent(self, sql):
        self.db.statements.append((self.target.user, self.read_only, sql))
        if self.db.fail is not None:
            error, self.db.fail = self.db.fail, None
            raise error
        if "nosuchcol" in sql:
            raise DatabaseError('column "nosuchcol" does not exist', "query")

    def rows(self, sql, params=None):
        self._sent(sql)
        if self.read_only and (sql.split()[0].lower() in _WRITES or "writing_function" in sql):
            raise DatabaseError("the database refused the change: this is a read-only session", "read_only")
        return list(self.db.columns), iter(self.db.rows)

    def execute(self, sql):
        if self.read_only:
            raise DatabaseError("this is a read-only session", "read_only")
        self._sent(sql)
        return 3

    def run(self, sql, limit):
        from hermes_sql.drivers.base import Result
        if self.read_only:
            raise DatabaseError("this is a read-only session", "read_only")
        self._sent(sql)
        if sql.split()[0].lower() in ("select", "with"):
            return Result(list(self.db.columns), [list(r) for r in self.db.rows[:limit]], len(self.db.rows) > limit)
        return Result([], [], False, 3)

    def tables(self, contains=""):
        return [dict(t) for t in self.db.table_list if contains.lower() in t["name"].lower()]

    def columns(self, tables):
        for t in tables:
            t["columns"] = [{"name": "id", "type": "integer", "primary_key": True}]

    def close(self):
        self.db.closed += 1


@pytest.fixture
def db(monkeypatch):
    fake = FakeDatabase()
    monkeypatch.setattr(drivers, "_DRIVERS", {engine: fake for engine in account.ENGINES})
    return fake


class FakeHermes:
    """Stands in for Hermes: per-profile settings (``plugins.entries.sql.settings``),
    per-profile secrets (``.env``), plugin data folders, and which profile is being served."""

    def __init__(self, root: Path):
        self.root = root
        self.settings = {}
        self.secrets = {}
        self.active = "default"

    @property
    def profile_name(self):
        return self.active

    def home(self, name):
        return self.root / ".hermes" if name == "default" else self.root / ".hermes" / "profiles" / name

    def get_config(self, key, default=None):
        return self.settings.get(self.active, {}).get(key, default)

    def set_config(self, key, value):
        """Like Hermes: a mapping is merged into the one already there (and ``None`` over a mapping is
        ignored), so a plugin cannot remove a key from a mapping it wrote. Anything else replaces."""
        settings = self.settings.setdefault(self.active, {})
        settings[key] = _merge(settings.get(key), value)

    def get_secret(self, name):
        return self.secrets.get(self.active, {}).get(name)

    def data_dir(self):
        path = self.home(self.active) / "plugin-data" / "sql"
        path.mkdir(parents=True, exist_ok=True)
        return path


def _merge(old, new):
    if isinstance(old, dict) and isinstance(new, dict):
        return {**old, **{k: _merge(old.get(k), v) for k, v in new.items()}}
    if isinstance(old, dict) and new is None:
        return old
    return new


def hermes() -> FakeHermes:
    """The FakeHermes bound to the plugin for the running test."""
    return account._CTX


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("SQL_") or key == "HERMES_HOME" or key.startswith("HERMES_SESSION_"):
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    account.bind(FakeHermes(home))
    monkeypatch.setattr(account, "get_secret", lambda name: account._CTX.get_secret(name))
    monkeypatch.setattr(account, "data_dir", lambda: account._CTX.data_dir())
    monkeypatch.setattr(account, "profile_home", lambda: account._CTX.home(account._CTX.active))
    from hermes_sql import ops
    monkeypatch.setattr(ops, "profile_home", lambda: account._CTX.home(account._CTX.active))
    credentials.forget()
    yield home
    credentials.forget()
    account.bind(None)


def connection(engine="postgres", **spec):
    """A connection as a person would write it. ``access`` is left out unless given: the default is full."""
    return {"engine": engine, "host": "db.example.test", "database": "shop", "user": "agent", **spec}


def configure(name, connections, *, secrets=None, **settings):
    """Configure profile ``name`` and serve it."""
    h = hermes()
    settings.setdefault("max_rows", 100)  # small for the tests; test_generous_defaults checks the real one
    h.settings[name] = {"connections": connections, **settings}
    h.secrets[name] = dict(secrets or {})
    h.active = name
    return h.home(name)


def use(name):
    hermes().active = name
