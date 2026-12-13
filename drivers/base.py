"""What every database driver provides.

A driver opens a **session**: one connection, used for one operation and closed
again. Nothing is pooled or kept between calls, so no session state (a role, a
search path, an open transaction) can leak from one call, or one Hermes profile,
to the next.

``open(target, read_only=…)``
    Connects and prepares the session: the statement timeout, and for
    ``read_only`` the database's own read-only mode (a read-only transaction on
    PostgreSQL, MySQL and MariaDB; ``readonly`` on ClickHouse).

``session.rows(sql, params)``
    Runs ONE statement and returns ``(columns, iterator of rows)``. Rows are
    fetched as they are read, never the whole result at once, so the caller can
    stop early; ``close()`` then drops the rest.

``session.run(sql, limit)``
    Only in a session opened with ``read_only=False``: runs the SQL as it is,
    without restrictions, and commits. Several statements in one call run as one
    transaction where the engine can (PostgreSQL, MySQL, MariaDB): all of them
    take effect or none. Returns the rows of the last statement that produced
    any (at most ``limit``) and the number of rows changed.

``session.execute(sql)``
    Runs a changing statement, commits it and returns the number of rows it
    changed (``None`` when the database does not say). A small helper; the
    plugin's own operations use ``run``.

``session.tables(contains)`` / ``session.columns(tables)``
    The schema, from the database's own catalogue.

``rows`` must refuse more than one statement per call: a reading session is
where the limits are enforced. No driver may ever put the password in an error.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

CONNECT_TIMEOUT = 10


class DatabaseError(Exception):
    """A database call failed. Safe to show. ``kind``: driver (package missing), connect, auth, tls,
    timeout, read_only (the database refused a change), query (the statement is wrong)."""

    def __init__(self, message: str, kind: str = "query"):
        super().__init__(message)
        self.kind = kind


@dataclass
class Target:
    """Where and how to connect. ``password`` is only ever held here, in memory, for one call."""
    engine: str
    host: str
    port: int
    database: str
    user: str
    password: str = field(repr=False, default="")
    tls: str = "on"            # verify | on | off
    ca_file: Optional[str] = None
    timeout: int = 60          # seconds a statement may run

    def redact(self, text: str) -> str:
        return text.replace(self.password, "***") if len(self.password) >= 4 else text


@dataclass
class Result:
    columns: List[Dict[str, str]]
    rows: List[List[Any]]
    truncated: bool = False
    changed: Optional[int] = None   # rows changed, for a statement that returns none (``run``)


class Session:
    """One open connection. Use as a context manager; it always closes."""

    version: str = ""
    warnings: Sequence[str] = ()   # what the operator should know about this login (shown by status)

    def rows(self, sql: str, params: Any = None) -> Tuple[List[Dict[str, str]], Iterator[Sequence[Any]]]:
        raise NotImplementedError

    def execute(self, sql: str) -> Optional[int]:
        raise NotImplementedError

    def run(self, sql: str, limit: int) -> Result:
        raise NotImplementedError

    def tables(self, contains: str = "") -> List[Dict[str, Any]]:
        raise NotImplementedError

    def columns(self, tables: List[Dict[str, Any]]) -> None:
        """Add ``columns`` (and keys) to each of ``tables`` in place."""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def fetch(self, sql: str, limit: int, params: Any = None) -> Result:
        """At most ``limit`` rows; ``truncated`` when the statement had more."""
        columns, it = self.rows(sql, params)
        out: List[List[Any]] = []
        truncated = False
        for row in it:
            if len(out) >= limit:
                truncated = True
                break
            out.append(list(row))
        return Result(columns, out, truncated)

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            self.close()
        except Exception:  # closing must never hide the real error
            pass


class Driver:
    engine = ""
    package = ""  # what to tell the operator to install when the import fails

    def open(self, target: Target, *, read_only: bool = True) -> Session:
        raise NotImplementedError


def missing(package: str, engine: str, exc: Exception) -> DatabaseError:
    return DatabaseError(
        f"the Python package {package!r}, which this plugin uses for {engine}, is not installed in Hermes' "
        f"environment ({type(exc).__name__}). Reinstall the plugin and accept its dependencies "
        "(`hermes plugins install … --yes-deps`).", "driver")
