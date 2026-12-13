"""PostgreSQL, through psycopg 3.

Checked on PostgreSQL 16 with psycopg 3.3:

* **One statement.** Every statement of the agent goes over the extended query
  protocol (a prepared statement), which the server refuses for more than one
  command. psycopg's plain ``execute`` without parameters uses the simple
  protocol, where ``SET TRANSACTION READ WRITE; DELETE …`` would run, so it is
  never used for the agent's SQL.
* **Read only.** A reading session runs inside ``BEGIN TRANSACTION READ ONLY``,
  which is rolled back afterwards; the server refuses every change in it.
* **Bounded.** A query runs as a server-side cursor (``DECLARE … CURSOR FOR``)
  and is fetched in batches, so a huge result is never held in memory. A cursor
  also only accepts a query, never a statement that writes. ``SHOW`` and
  ``EXPLAIN`` cannot be cursors and are small; they run directly.
* **Timeout.** ``statement_timeout`` on the session; the server cancels.
* **Free sessions** (``run``) send the SQL as it is over the simple protocol,
  inside one transaction that is committed at the end, so several statements
  take effect together or not at all. A statement that cannot run in a
  transaction (``VACUUM``, ``CREATE INDEX CONCURRENTLY``) is run again on its
  own.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from .base import CONNECT_TIMEOUT, DatabaseError, Driver, Result, Session, Target, missing

_BATCH = 1000
_CURSOR = "hermes_sql_cursor"
_DIRECT_RE = re.compile(r"^\s*(show|explain)\b", re.IGNORECASE)
_SSLMODE = {"off": "disable", "on": "require", "verify": "verify-full"}

_TABLES = """
select n.nspname, c.relname,
       case c.relkind when 'v' then 'view' when 'm' then 'materialized view' when 'f' then 'foreign table'
            else 'table' end,
       case when c.reltuples < 0 then null else c.reltuples::bigint end,
       obj_description(c.oid, 'pg_class')
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where c.relkind in ('r', 'p', 'v', 'm', 'f')
  and n.nspname not in ('pg_catalog', 'information_schema') and n.nspname not like 'pg\\_%%'
  and has_schema_privilege(n.oid, 'USAGE') and has_table_privilege(c.oid, 'SELECT')
  and (%s = '' or c.relname ilike %s or (n.nspname || '.' || c.relname) ilike %s)
order by 1, 2
"""
_COLUMNS = """
select n.nspname, c.relname, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
       exists(select 1 from pg_index i where i.indrelid = c.oid and i.indisprimary and a.attnum = any(i.indkey)),
       col_description(c.oid, a.attnum)
from pg_attribute a join pg_class c on c.oid = a.attrelid join pg_namespace n on n.oid = c.relnamespace
where a.attnum > 0 and not a.attisdropped and (n.nspname || '.' || c.relname) = any(%s)
order by n.nspname, c.relname, a.attnum
"""
_FOREIGN_KEYS = """
select n.nspname, c.relname, a.attname, fn.nspname, fc.relname, fa.attname
from pg_constraint k
join pg_class c on c.oid = k.conrelid join pg_namespace n on n.oid = c.relnamespace
join pg_class fc on fc.oid = k.confrelid join pg_namespace fn on fn.oid = fc.relnamespace
join lateral unnest(k.conkey, k.confkey) as u(col, fcol) on true
join pg_attribute a on a.attrelid = k.conrelid and a.attnum = u.col
join pg_attribute fa on fa.attrelid = k.confrelid and fa.attnum = u.fcol
where k.contype = 'f' and (n.nspname || '.' || c.relname) = any(%s)
"""


def _psycopg():
    try:
        import psycopg
        return psycopg
    except Exception as exc:  # ImportError, or a broken binary wheel
        raise missing("psycopg[binary]", "PostgreSQL", exc) from None


def _error(exc: Exception, target: Target) -> DatabaseError:
    text = target.redact(" ".join(str(exc).split()))[:600] or type(exc).__name__
    state = getattr(exc, "sqlstate", None) or ""
    low = text.lower()
    if state == "57014" or "statement timeout" in low:
        return DatabaseError(f"the statement ran longer than {target.timeout}s and was stopped: narrow it "
                             "(a smaller date range, fewer joins) or aggregate less", "timeout")
    if state == "25006" or "read-only transaction" in low:
        return DatabaseError(f"the database refused the change: this is a read-only session ({text})", "read_only")
    if state.startswith("28") or "password authentication failed" in low or "no pg_hba.conf entry" in low:
        return DatabaseError(f"PostgreSQL refused the login of {target.user}: {text}", "auth")
    if "certificate" in low or "ssl" in low and ("required" in low or "support" in low):
        return DatabaseError(f"TLS problem: {text}. The connection's tls setting is {target.tls!r}.", "tls")
    if state.startswith("08") or "connection" in low and not state:
        return DatabaseError(f"could not reach PostgreSQL at {target.host}:{target.port}: {text}", "connect")
    return DatabaseError(text, "query")


class PostgresSession(Session):
    def __init__(self, target: Target, read_only: bool):
        self.target, self.read_only = target, read_only
        self._cursors = 0
        psycopg = _psycopg()
        self._psycopg = psycopg
        kwargs: Dict[str, Any] = dict(host=target.host, port=target.port, dbname=target.database, user=target.user,
                                      password=target.password, connect_timeout=CONNECT_TIMEOUT,
                                      sslmode=_SSLMODE[target.tls], application_name="hermes-sql", autocommit=True)
        if target.tls == "verify":
            kwargs["sslrootcert"] = target.ca_file or "system"
        try:
            self.conn = psycopg.connect(**kwargs)
        except psycopg.Error as exc:
            raise _error(exc, target) from None
        try:
            self.version = "PostgreSQL " + str(self.conn.info.parameter_status("server_version") or "")
            self.conn.execute("select set_config('statement_timeout', %s, false)", [str(target.timeout * 1000)])
            self.conn.execute("BEGIN TRANSACTION READ ONLY" if read_only else "BEGIN")
        except psycopg.Error as exc:
            self.close()
            raise _error(exc, target) from None

    # ------------------------------------------------------------------ internal
    def _direct(self, sql: str, params: Sequence[Any]) -> List[Sequence[Any]]:
        """One of the plugin's own catalogue queries."""
        try:
            return self.conn.execute(sql, params).fetchall()
        except self._psycopg.Error as exc:
            raise _error(exc, self.target) from None

    @staticmethod
    def _describe(cur: Any) -> List[Dict[str, str]]:
        from psycopg.postgres import types
        out = []
        for col in cur.description or []:
            info = types.get(col.type_code)
            out.append({"name": col.name, "type": info.name if info is not None else str(col.type_code)})
        return out

    # ------------------------------------------------------------------ interface
    def rows(self, sql: str, params: Any = None) -> Tuple[List[Dict[str, str]], Iterator[Sequence[Any]]]:
        psycopg = self._psycopg
        cur = self.conn.cursor()
        try:
            if _DIRECT_RE.match(sql):
                cur.execute(sql, params, prepare=True)
                return self._describe(cur), iter(cur.fetchall())
            self._cursors += 1
            name = f"{_CURSOR}_{self._cursors}"
            cur.execute(f"DECLARE {name} NO SCROLL CURSOR FOR {sql}", params, prepare=True)
            cur.execute(f"FETCH FORWARD {_BATCH} FROM {name}")
            columns = self._describe(cur)
            first = cur.fetchall()
        except psycopg.Error as exc:
            raise _error(exc, self.target) from None

        def more() -> Iterator[Sequence[Any]]:
            batch = first
            while batch:
                yield from batch
                if len(batch) < _BATCH:
                    return
                try:
                    cur.execute(f"FETCH FORWARD {_BATCH} FROM {name}")
                    batch = cur.fetchall()
                except psycopg.Error as exc:
                    raise _error(exc, self.target) from None

        return columns, more()

    def execute(self, sql: str) -> Optional[int]:
        if self.read_only:
            raise DatabaseError("this is a read-only session", "read_only")
        try:
            cur = self.conn.cursor()
            cur.execute(sql, prepare=True)
            self.conn.execute("COMMIT")
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else None
        except self._psycopg.Error as exc:
            raise _error(exc, self.target) from None

    def run(self, sql: str, limit: int) -> Result:
        if self.read_only:
            raise DatabaseError("this is a read-only session", "read_only")
        psycopg = self._psycopg
        try:
            return self._run(sql, limit)
        except psycopg.Error as exc:
            if getattr(exc, "sqlstate", None) != "25001":
                raise _error(exc, self.target) from None
        # VACUUM, CREATE DATABASE, CREATE INDEX CONCURRENTLY … cannot run inside a transaction: run it
        # on its own, outside one.
        try:
            self.conn.execute("ROLLBACK")
            return self._run(sql, limit, transaction=False)
        except psycopg.Error as exc:
            raise _error(exc, self.target) from None

    def _run(self, sql: str, limit: int, transaction: bool = True) -> Result:
        """The SQL as it is, over the simple protocol, which accepts several statements."""
        cur = self.conn.cursor()
        cur.execute(sql)
        columns: List[Dict[str, str]] = []
        rows: List[List[Any]] = []
        truncated = False
        changed: Optional[int] = None
        while True:
            if cur.description:
                columns = self._describe(cur)
                got = cur.fetchmany(limit + 1)
                rows, truncated = [list(r) for r in got[:limit]], len(got) > limit
            elif cur.rowcount is not None and cur.rowcount >= 0:
                changed = (changed or 0) + cur.rowcount
            if not cur.nextset():
                break
        if transaction and self.conn.info.transaction_status != 0:
            self.conn.execute("COMMIT")
        return Result(columns, rows, truncated, changed)

    def tables(self, contains: str = "") -> List[Dict[str, Any]]:
        like = "%" + contains.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        return [{"schema": s, "name": n, "kind": k, "rows": r, **({"comment": c} if c else {})}
                for s, n, k, r, c in self._direct(_TABLES, [contains, like, like])]

    def columns(self, tables: List[Dict[str, Any]]) -> None:
        keys = [f"{t['schema']}.{t['name']}" for t in tables]
        by_key = {key: t for key, t in zip(keys, tables)}
        for t in tables:
            t["columns"] = []
        index: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for schema, table, name, ctype, notnull, pk, comment in self._direct(_COLUMNS, [keys]):
            col: Dict[str, Any] = {"name": name, "type": ctype}
            if notnull:
                col["not_null"] = True
            if pk:
                col["primary_key"] = True
            if comment:
                col["comment"] = comment
            by_key[f"{schema}.{table}"]["columns"].append(col)
            index[(f"{schema}.{table}", name)] = col
        for schema, table, name, fschema, ftable, fname in self._direct(_FOREIGN_KEYS, [keys]):
            col = index.get((f"{schema}.{table}", name))
            if col is not None:
                col["references"] = f"{fschema}.{ftable}.{fname}"

    def close(self) -> None:
        conn = getattr(self, "conn", None)
        if conn is None or conn.closed:
            return
        try:
            if conn.info.transaction_status != 0:
                conn.execute("ROLLBACK")
        except Exception:
            pass
        conn.close()


class PostgresDriver(Driver):
    engine = "postgres"
    package = "psycopg[binary]"

    def open(self, target: Target, *, read_only: bool = True) -> Session:
        return PostgresSession(target, read_only)


DRIVER = PostgresDriver()
