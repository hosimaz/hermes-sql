"""MySQL and MariaDB, through PyMySQL (pure Python).

Checked on MariaDB 10.11 and MySQL 8.4 with PyMySQL 1.2:

* **One statement.** A reading session does not ask the server for
  multi-statement support, so the server refuses a second statement after
  ``;``. A free session (``run``) does ask for it: several statements run in
  one transaction and are committed together. A schema change commits on its
  own in MySQL and MariaDB, whatever the transaction.
* **Read only.** A reading session sets ``SET SESSION TRANSACTION READ ONLY``
  and then runs inside ``START TRANSACTION READ ONLY``. Both are needed: with
  only the transaction, a schema change commits it implicitly and then runs.
  With both, the server refuses row and schema changes (error 1792). A lone
  ``COMMIT`` or ``SET SESSION TRANSACTION READ WRITE`` is still accepted, which
  is harmless in a session that runs a single statement, and ``sqlguard``
  refuses them before they are sent.
* **Bounded.** An unbuffered cursor reads rows as they are asked for; closing
  the connection drops the rest.
* **Timeout.** ``max_statement_time`` (seconds) on MariaDB,
  ``max_execution_time`` (milliseconds, SELECT only) on MySQL, plus a socket
  timeout a little above it for everything else.
* **TLS.** PyMySQL fails when TLS is asked for and the server has none; the
  session also checks ``Ssl_cipher`` so an unencrypted connection is never
  used by mistake. ``tls: off`` means "not required": PyMySQL still encrypts
  when the server offers it (MySQL 8.4 does by default).
"""
from __future__ import annotations

import ssl
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from .base import CONNECT_TIMEOUT, DatabaseError, Driver, Result, Session, Target, missing

_BATCH = 1000

_TABLES = """
select table_schema, table_name, table_type, table_rows, table_comment
from information_schema.tables
where table_schema = database() and (%s = '' or table_name like %s)
order by 1, 2
"""
_COLUMNS = """
select table_name, column_name, column_type, is_nullable, column_key, column_comment
from information_schema.columns
where table_schema = database() and table_name in ({marks})
order by table_name, ordinal_position
"""
_FOREIGN_KEYS = """
select table_name, column_name, referenced_table_schema, referenced_table_name, referenced_column_name
from information_schema.key_column_usage
where table_schema = database() and referenced_table_name is not null and table_name in ({marks})
"""


def _pymysql():
    try:
        import pymysql
        return pymysql
    except Exception as exc:
        raise missing("PyMySQL", "MySQL and MariaDB", exc) from None


def _context(target: Target) -> Optional[ssl.SSLContext]:
    if target.tls == "off":
        return None
    if target.tls == "verify":
        return ssl.create_default_context(cafile=target.ca_file) if target.ca_file else ssl.create_default_context()
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _error(exc: Exception, target: Target) -> DatabaseError:
    args = getattr(exc, "args", ())
    code = args[0] if args and isinstance(args[0], int) else 0
    text = target.redact(" ".join(str(args[1] if len(args) > 1 else exc).split()))[:600] or type(exc).__name__
    low = text.lower()
    if code in (1969, 3024, 1317) or isinstance(exc, TimeoutError) or "timed out" in low:
        return DatabaseError(f"the statement ran longer than {target.timeout}s and was stopped: narrow it "
                             "(a smaller date range, fewer joins) or aggregate less", "timeout")
    if code in (1792, 1290, 1836):
        return DatabaseError(f"the database refused the change: this is a read-only session ({text})", "read_only")
    if code in (1045, 1044, 1698, 1130):
        return DatabaseError(f"the database refused the login of {target.user}: {text}", "auth")
    if code == 2026 or isinstance(exc, ssl.SSLError) or "ssl" in low:
        return DatabaseError(f"TLS problem: {text}. The connection's tls setting is {target.tls!r}.", "tls")
    if code in (2002, 2003, 2005, 2006, 2013):
        return DatabaseError(f"could not reach the database at {target.host}:{target.port}: {text}", "connect")
    return DatabaseError(text, "query")


class MySQLSession(Session):
    def __init__(self, target: Target, read_only: bool):
        self.target, self.read_only = target, read_only
        pymysql = _pymysql()
        self._pymysql = pymysql
        from pymysql.constants import CLIENT, FIELD_TYPE
        from pymysql.cursors import SSCursor
        self._types = {v: n.lower() for n, v in vars(FIELD_TYPE).items() if isinstance(v, int)}
        self._pending: Any = None
        try:
            self.conn = pymysql.connect(
                host=target.host, port=target.port, user=target.user, password=target.password,
                database=target.database or None, connect_timeout=CONNECT_TIMEOUT, read_timeout=target.timeout + 15,
                write_timeout=target.timeout + 15, charset="utf8mb4", autocommit=True, cursorclass=SSCursor,
                local_infile=False, ssl=_context(target), program_name="hermes-sql",
                client_flag=0 if read_only else CLIENT.MULTI_STATEMENTS)
        except (pymysql.Error, OSError) as exc:
            raise _error(exc, target) from None
        try:
            info = str(self.conn.get_server_info() or "")
            self.mariadb = "mariadb" in info.lower()
            self.version = ("MariaDB " + info.split("-MariaDB")[0].split("-")[-1]) if self.mariadb else "MySQL " + info
            if target.tls != "off" and not (self._direct("SHOW SESSION STATUS LIKE 'Ssl_cipher'") or [("", "")])[0][1]:
                raise DatabaseError(f"the connection to {target.host} is not encrypted although tls is "
                                    f"{target.tls!r}", "tls")
            self._direct(f"SET SESSION max_statement_time = {int(target.timeout)}" if self.mariadb
                         else f"SET SESSION max_execution_time = {int(target.timeout) * 1000}")
            if read_only:
                self._direct("SET SESSION TRANSACTION READ ONLY")
                self._direct("START TRANSACTION READ ONLY")
            else:
                self._direct("START TRANSACTION")
        except DatabaseError:
            self.close()
            raise
        except (pymysql.Error, OSError) as exc:
            self.close()
            raise _error(exc, target) from None

    # ------------------------------------------------------------------ internal
    def _direct(self, sql: str, params: Optional[Sequence[Any]] = None) -> List[Sequence[Any]]:
        """One of the plugin's own statements, read to the end."""
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())
        except (self._pymysql.Error, OSError) as exc:
            raise _error(exc, self.target) from None

    # ------------------------------------------------------------------ interface
    def rows(self, sql: str, params: Any = None) -> Tuple[List[Dict[str, str]], Iterator[Sequence[Any]]]:
        pymysql = self._pymysql
        cur = self.conn.cursor()
        try:
            cur.execute(sql, params)
            self._pending = cur
            columns = [{"name": d[0], "type": self._types.get(d[1], str(d[1]))} for d in cur.description or []]
        except (pymysql.Error, OSError) as exc:
            raise _error(exc, self.target) from None

        def more() -> Iterator[Sequence[Any]]:
            while True:
                try:
                    batch = cur.fetchmany(_BATCH)
                except (pymysql.Error, OSError) as exc:
                    raise _error(exc, self.target) from None
                if not batch:
                    self._pending = None
                    return
                yield from batch

        return columns, more()

    def execute(self, sql: str) -> Optional[int]:
        if self.read_only:
            raise DatabaseError("this is a read-only session", "read_only")
        try:
            with self.conn.cursor() as cur:
                cur.execute(sql)
                cur.fetchall()
                count = cur.rowcount
            self.conn.commit()
            return count if isinstance(count, int) and count >= 0 else None
        except (self._pymysql.Error, OSError) as exc:
            raise _error(exc, self.target) from None

    def run(self, sql: str, limit: int) -> Result:
        if self.read_only:
            raise DatabaseError("this is a read-only session", "read_only")
        from pymysql.cursors import Cursor
        columns: List[Dict[str, str]] = []
        rows: List[List[Any]] = []
        truncated = False
        changed: Optional[int] = None
        try:
            with self.conn.cursor(Cursor) as cur:
                cur.execute(sql)
                while True:
                    if cur.description:
                        columns = [{"name": d[0], "type": self._types.get(d[1], str(d[1]))}
                                   for d in cur.description]
                        got = cur.fetchmany(limit + 1)
                        rows, truncated = [list(r) for r in got[:limit]], len(got) > limit
                    elif isinstance(cur.rowcount, int) and cur.rowcount >= 0:
                        changed = (changed or 0) + cur.rowcount
                    if not cur.nextset():
                        break
            self.conn.commit()
        except (self._pymysql.Error, OSError) as exc:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise _error(exc, self.target) from None
        return Result(columns, rows, truncated, changed)

    def tables(self, contains: str = "") -> List[Dict[str, Any]]:
        like = "%" + contains.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        return [{"schema": s, "name": n, "kind": "view" if "VIEW" in str(k).upper() else "table", "rows": r,
                 **({"comment": c} if c else {})} for s, n, k, r, c in self._direct(_TABLES, [contains, like])]

    def columns(self, tables: List[Dict[str, Any]]) -> None:
        if not tables:
            return
        names = [t["name"] for t in tables]
        by_name = {t["name"]: t for t in tables}
        marks = ", ".join(["%s"] * len(names))
        for t in tables:
            t["columns"] = []
        index: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for table, name, ctype, nullable, key, comment in self._direct(_COLUMNS.format(marks=marks), names):
            col: Dict[str, Any] = {"name": name, "type": ctype}
            if str(nullable).upper() == "NO":
                col["not_null"] = True
            if key == "PRI":
                col["primary_key"] = True
            if comment:
                col["comment"] = comment
            by_name[table]["columns"].append(col)
            index[(table, name)] = col
        for table, name, fschema, ftable, fname in self._direct(_FOREIGN_KEYS.format(marks=marks), names):
            col = index.get((table, name))
            if col is not None:
                col["references"] = f"{fschema}.{ftable}.{fname}"

    def close(self) -> None:
        conn = getattr(self, "conn", None)
        if conn is None:
            return
        self.conn = None
        pending, self._pending = self._pending, None
        result = getattr(pending, "_result", None)
        if result is not None:  # rows nobody will read: do not drain them when the cursor is collected
            try:
                result.unbuffered_active = False
            except Exception:
                pass
        try:
            if pending is None and conn.open:
                conn.rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


class MySQLDriver(Driver):
    engine = "mysql"
    package = "PyMySQL"

    def open(self, target: Target, *, read_only: bool = True) -> Session:
        return MySQLSession(target, read_only)


DRIVER = MySQLDriver()
