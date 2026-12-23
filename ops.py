"""Database operations with the plugin's rules. Shared by the agent tools and ``hermes sql``.

* **One account per connection, per profile.** The connection list, the limits
  and every password come from the profile being served, at call time. Nothing
  is cached across calls except a Passbolt value, for a few minutes, in memory.
* **Free unless the connection says otherwise.** A connection's ``access`` is
  ``full`` by default: the agent may run whatever its database user may,
  several statements at once included. ``write`` narrows that to single
  statements that change rows (no schema changes), ``read`` to reading, which
  the database itself then enforces. A single reading statement always runs in
  the database's read-only mode with rows streamed, whatever the ``access``:
  that costs nothing and keeps a huge result out of memory.
* **One connection per call.** Opened, used for one statement, closed. No pool,
  no state left for the next call or the next profile.
* **Bounded.** Results are cut to ``max_rows`` rows and ``max_chars``
  characters, long values are shortened, and the database stops a statement
  after ``timeout`` seconds.
* **Audit.** Every statement and every export is logged (JSON lines, in the
  profile's plugin-data folder) with the profile and session. Never a password.
"""
from __future__ import annotations

import contextvars
import csv
import datetime as _dt
import decimal
import json
import math
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import credentials, drivers, env_scrub, sqlguard
from .account import Account, ConfigError, Connection, is_local, profile_home, profile_name
from .credentials import CredentialError
from .drivers import DatabaseError, Session, Target

VERSION = "2.1.1"
_CELL_CHARS = 500
_TABLE_CAP = 300
_DETAIL_CAP = 20
_INLINE_COLUMNS = 12


class PolicyError(Exception):
    """The plugin's settings or rules do not allow this. Safe to show."""


_SESSION: contextvars.ContextVar[str] = contextvars.ContextVar("sql_session", default="")


def set_session(session_id: str) -> contextvars.Token:
    """The Hermes session a tool call belongs to (tool handlers receive it as ``session_id``)."""
    return _SESSION.set(session_id or "")


def requester() -> Dict[str, str]:
    """Who asked: the profile and the Hermes session (its transcript names the person).
    From a shell, Hermes also exports the session's platform and user."""
    out: Dict[str, str] = {"profile": profile_name()}
    session = _SESSION.get()
    if session:
        out["session"] = session
    for name in ("HERMES_SESSION_PLATFORM", "HERMES_SESSION_USER_NAME", "HERMES_SESSION_USER_ID",
                 "HERMES_SESSION_CHAT_ID", "HERMES_SESSION_ID"):
        value = os.environ.get(name, "")
        if value:
            out[name.replace("HERMES_SESSION_", "").lower() or "session"] = value
    return out


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def plain(value: Any) -> Any:
    """A database value as JSON can carry it, in full (exports)."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            return str(value)
        if value == value.to_integral_value() and value.as_tuple().exponent >= 0:
            return int(value)
        as_float = float(value)
        return as_float if decimal.Decimal(repr(as_float)) == value else str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        try:
            text = data.decode("utf-8")
            if text.isprintable() or all(ch.isprintable() or ch in "\r\n\t" for ch in text):
                return text
        except UnicodeDecodeError:
            pass
        return "0x" + data.hex()
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(v) for v in value]
    return str(value)


def cell(value: Any) -> Any:
    """A value for the agent: like ``plain``, with long texts and nested values shortened."""
    value = plain(value)
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, default=str)
        if len(text) <= _CELL_CHARS:
            return value
        value = text
    if isinstance(value, str) and len(value) > _CELL_CHARS:
        return value[:_CELL_CHARS] + f"…(+{len(value) - _CELL_CHARS} chars)"
    return value


class SQL:
    def __init__(self, acct: Account, via: str = "tool"):
        self.acct = acct
        self.via = via
        self._lookup = credentials.Lookup(acct.profile, acct.secret, profile_home())

    # ------------------------------------------------------------------ sessions
    def _target(self, conn: Connection) -> Target:
        user, password = credentials.user_and_password(conn, self._lookup)
        return Target(conn.engine, conn.host, conn.port, conn.database, user, password, conn.tls, conn.ca_file,
                      self.acct.timeout)

    def _open(self, conn: Connection, read_only: bool) -> Session:
        driver = drivers.get(conn.engine)
        try:
            return driver.open(self._target(conn), read_only=read_only)
        except DatabaseError as exc:
            refs = [r for r in (conn.password_ref, conn.user) if credentials.is_reference(r)
                    and credentials.cached(r)]
            if exc.kind != "auth" or not refs:
                raise
            for ref in refs:  # the value may have been rotated since it was fetched: one fresh try
                credentials.forget(ref, self._lookup)
            return driver.open(self._target(conn), read_only=read_only)

    def _audit(self, action: str, conn: Connection, details: Dict[str, Any]) -> None:
        path = self.acct.audit_path
        if path is None:
            return
        entry = {"time": _now(), "by": requester(), "via": self.via, "action": action, "connection": conn.name,
                 "engine": conn.engine, **details}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _audited(self, action: str, conn: Connection, sql: str, fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        started = time.monotonic()
        details: Dict[str, Any] = {"sql": sql[:2000]}
        try:
            out = fn()
            details["rows"] = out.get("row_count", out.get("rows"))
            if "rows_changed" in out:
                details["rows_changed"] = out["rows_changed"]
            return out
        except (DatabaseError, CredentialError) as exc:
            details["error"] = str(exc)[:300]
            raise
        finally:
            details["ms"] = int((time.monotonic() - started) * 1000)
            self._audit(action, conn, details)

    # ------------------------------------------------------------------ status
    def _password_source(self, conn: Connection) -> str:
        ref = conn.password_ref
        scheme, _, what = ref.partition(":")
        if scheme.lower() == "env":
            return f"{ref} ({'set' if self.acct.secret(what.strip()) else 'MISSING'})"
        return ref

    def status(self, test: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        """The profile's connections and limits. ``test``: connection names to log in to (``[]`` = none,
        ``None`` = none, ``["*"]`` = all)."""
        wanted = {t.lower() for t in test or []}
        warnings: List[str] = []
        conns = []
        for conn in self.acct.connections():
            item = conn.summary()
            try:
                conn.validate()
            except ConfigError as exc:
                item["problem"] = str(exc)
                conns.append(item)
                continue
            item["password"] = self._password_source(conn)
            if "MISSING" in item["password"]:
                warnings.append(f"{conn.name}: its password secret is not set in this profile")
            if conn.tls == "off" and not is_local(conn.host):
                warnings.append(f"{conn.name}: tls is off for {conn.host}; the password and the data cross the "
                                "network unencrypted. Use it only on a trusted private network.")
            if "*" in wanted or conn.name.lower() in wanted:
                try:
                    with self._open(conn, True) as session:
                        item["login"] = "ok"
                        item["server"] = session.version
                        warnings.extend(f"{conn.name}: {w}" for w in session.warnings)
                except (DatabaseError, CredentialError) as exc:
                    item["login"] = f"FAILED: {exc}"
            conns.append(item)
        covered = env_scrub.covered()
        if covered is False:
            warnings.append("database passwords kept as profile secrets are visible in the agent's shell "
                            f"environment: {env_scrub.reason()}")
        return {"profile": self.acct.profile, "connections": conns, "max_rows": self.acct.max_rows,
                "timeout_seconds": self.acct.timeout, "audit_log": str(self.acct.audit_path or "off"),
                "warnings": warnings, "plugin_version": VERSION}

    # ------------------------------------------------------------------ schema
    def schema(self, connection: str = "", table: str = "") -> Dict[str, Any]:
        conn = self.acct.connection(connection)
        table = (table or "").strip()
        with self._open(conn, True) as session:
            tables = session.tables(table)
            out: Dict[str, Any] = {"connection": conn.name, "engine": conn.engine, "server": session.version}
            if table:
                exact = [t for t in tables if table.lower() in (t["name"].lower(),
                                                                f"{t['schema']}.{t['name']}".lower())]
                chosen = exact or tables[:_DETAIL_CAP]
                if not chosen:
                    raise PolicyError(f"no table or view named like {table!r} that this database user can read "
                                      f"on {conn.name}")
                session.columns(chosen)
                out["tables"] = chosen
                if not exact and len(tables) > len(chosen):
                    out["note"] = (f"{len(tables)} tables match {table!r}; the first {len(chosen)} are shown. "
                                   "Give the exact name.")
                return out
            if len(tables) <= _INLINE_COLUMNS:
                session.columns(tables)
            else:
                out["note"] = "Pass table to see a table's columns, keys and references."
            if len(tables) > _TABLE_CAP:
                out["note"] = (f"{len(tables)} tables; the first {_TABLE_CAP} are shown. Pass table (part of a "
                               "name) to find others and to see columns.")
            out["tables"] = tables[:_TABLE_CAP]
            return out

    # ------------------------------------------------------------------ query
    def _check(self, check: Callable[[], str]) -> str:
        try:
            return check()
        except sqlguard.UnsafeSQL as exc:
            raise PolicyError(str(exc)) from None

    def query(self, connection: str, sql: str, max_rows: Optional[int] = None) -> Dict[str, Any]:
        """Run SQL on a connection, as far as its ``access`` allows.

        A single reading statement always runs in the database's read-only mode, with rows streamed.
        Anything else runs as it is on a ``full`` connection, as one checked row-changing statement on a
        ``write`` connection, and is refused on a ``read`` connection."""
        conn = self.acct.connection(connection)
        limit = max(1, min(int(max_rows or self.acct.max_rows), self.acct.max_rows))
        try:
            text: Optional[str] = sqlguard.check_read(sql, conn.engine)
            why_not = ""
        except sqlguard.UnsafeSQL as exc:
            text, why_not = None, str(exc)

        if text is not None:
            def read() -> Dict[str, Any]:
                with self._open(conn, True) as session:
                    result = session.fetch(text, limit)
                return self._result(conn, result.columns, result.rows, result.truncated, limit)

            try:
                return self._audited("query", conn, text, read)
            except DatabaseError as exc:
                # a SELECT that changes something (a function that writes): only a full connection goes on
                if exc.kind != "read_only" or conn.access != "full":
                    raise
        if conn.access == "read":
            raise PolicyError((why_not or "this statement changes something") + f". The connection {conn.name!r} "
                              "is read only (access: read), which a person set.")
        if conn.access == "write":
            free = self._check(lambda: sqlguard.check_write(sql, conn.engine))
        else:
            free = sql.strip()
            if not free:
                raise PolicyError("the SQL is empty")

        def run() -> Dict[str, Any]:
            with self._open(conn, False) as session:
                result = session.run(free, limit)
            out = self._result(conn, result.columns, result.rows, result.truncated, limit) if result.columns \
                else {"connection": conn.name}
            out["done"] = True
            if result.changed is not None:
                out["rows_changed"] = result.changed
            return out

        return self._audited("execute", conn, free, run)

    def _result(self, conn: Connection, columns: List[Dict[str, str]], rows: List[List[Any]], truncated: bool,
                limit: int) -> Dict[str, Any]:
        shown = [[cell(v) for v in row] for row in rows]
        budget = self.acct.max_chars
        size = 0
        kept: List[List[Any]] = []
        for row in shown:
            size += len(json.dumps(row, ensure_ascii=False, default=str)) + 2
            if size > budget and kept:
                break
            kept.append(row)
        out: Dict[str, Any] = {"connection": conn.name, "columns": columns, "rows": kept, "row_count": len(kept)}
        if truncated or len(kept) < len(shown):
            out["truncated"] = True
            out["note"] = (f"Only the first {len(kept)} rows are shown; the statement has more. Aggregate in SQL "
                           "(COUNT, SUM, GROUP BY) or narrow it rather than reading more rows"
                           + ("." if self.via == "tool" else "; `--out FILE` writes a full result to a file."))
        return out

    def export(self, connection: str, sql: str, dest: Path, fmt: str = "csv") -> Dict[str, Any]:
        """Write a full result (up to ``export_rows`` rows) to a file. Values are not shortened."""
        conn = self.acct.connection(connection)
        text = self._check(lambda: sqlguard.check_read(sql, conn.engine))
        if fmt not in ("csv", "json"):
            raise PolicyError("format must be csv or json")
        dest = Path(dest).expanduser()
        limit = self.acct.export_rows

        def run() -> Dict[str, Any]:
            count = 0
            truncated = False
            with self._open(conn, True) as session:
                columns, rows = session.rows(text)
                names = [c["name"] for c in columns]
                with open(dest, "w", encoding="utf-8", newline="") as fh:
                    writer = csv.writer(fh) if fmt == "csv" else None
                    if writer is not None:
                        writer.writerow(names)
                    else:
                        fh.write("[")
                    for row in rows:
                        if count >= limit:
                            truncated = True
                            break
                        values = [plain(v) for v in row]
                        if writer is not None:
                            writer.writerow(["" if v is None else json.dumps(v, ensure_ascii=False)
                                             if isinstance(v, (dict, list)) else v for v in values])
                        else:
                            fh.write(("," if count else "") + "\n"
                                     + json.dumps(dict(zip(names, values)), ensure_ascii=False, default=str))
                        count += 1
                    if writer is None:
                        fh.write("\n]\n")
            out: Dict[str, Any] = {"connection": conn.name, "file": str(dest), "format": fmt, "rows": count,
                                   "columns": names}
            if truncated:
                out["truncated"] = True
                out["note"] = f"Stopped at the export_rows limit ({limit}); the statement has more rows."
            return out

        return self._audited("export", conn, text, run)
