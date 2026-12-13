"""Checks on the SQL an agent sends: one statement, and what kind.

These checks are the optional guardrails. A connection with ``access: full``
(the default) uses ``check_read`` only to recognise a plain reading statement,
which then runs in a read-only session with streamed rows; anything else is sent
as it is. ``access: read`` refuses what ``check_read`` refuses, and
``access: write`` what ``check_write`` refuses.

The database enforces read-only itself (see ``drivers``): a reading session runs
in a read-only transaction (PostgreSQL,
MySQL, MariaDB) or with ``readonly`` set (ClickHouse). That only holds while the
statement cannot end the transaction, change the session or bring a second
statement along, so before the plugin sends SQL it checks that it is ONE reading
statement. The two layers cover each other: this check cannot see what a function
or a view does, and the database cannot stop a statement that first leaves the
read-only transaction.

The check is deliberately conservative: when a construct means different things
in different databases, it takes the reading that hides less text, so it may
refuse an unusual but harmless query; it never lets through text it could not
see.

* Only ``'…'`` strings, ``"…"`` and backquoted identifiers, ``--`` comments
  followed by a space (ended by a line feed or a carriage return) and ``/* … */``
  comments are skipped; not MySQL's and MariaDB's executable ``/*! … */``,
  ``/*M! … */`` or hints ``/*+ … */``. A backslash right before a quote inside a
  string is refused (``E'\''`` and MySQL close the string elsewhere than standard
  SQL does), and dollar quotes are not skipped.
* One statement (a trailing ``;`` is fine).
* A reading statement starts with SELECT, WITH, VALUES, TABLE, SHOW, DESCRIBE or
  EXPLAIN and contains no keyword that writes, changes the session or a
  transaction, or locks (outside strings and quoted identifiers), and no function
  that changes server state, reads files, reaches other servers or runs SQL given
  as text.
* A writing statement (``access: write``) is one statement that does not touch
  transactions, the session or privileges (GRANT, REVOKE), and no schema
  change.

The check keeps a well-meaning agent from changing data by accident; it is not a
sandbox. Give the agent a database user that may do only what it should.
"""
from __future__ import annotations

import re
from typing import List

MAX_SQL = 100_000

_START = {"select", "with", "values", "table", "show", "describe", "desc", "explain"}
_SESSION_WORDS = {
    # session, transaction, locks and privileges: never, on any connection (they would outlive or
    # escape the statement, or widen what the agent's database user may do)
    "set", "reset", "discard", "begin", "commit", "rollback", "savepoint", "release", "start", "abort",
    "transaction", "lock", "unlock", "listen", "notify", "unlisten", "prepare", "deallocate", "kill",
    "shutdown", "handler", "attach", "detach", "pragma", "load", "unload", "import", "waitfor", "outfile",
    "dumpfile", "copy", "grant", "revoke",
}
_DDL_WORDS = {"create", "alter", "drop", "truncate", "rename", "comment", "reindex", "cluster",
              "vacuum", "analyze", "refresh", "checkpoint", "optimize", "exchange"}
_WRITE_WORDS = {"insert", "update", "delete", "merge", "upsert", "into", "call", "exec", "execute", "do"}
_READ_REFUSED = _SESSION_WORDS | _DDL_WORDS | _WRITE_WORDS
_SHOW_WORDS = {"create", "settings", "transaction", "cluster", "grant"}
_WRITE_START = {"insert", "update", "delete", "merge", "replace", "with"} | _DDL_WORDS

_FUNCTIONS = (
    "set_config", "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_terminate_backend", "pg_cancel_backend",
    "pg_reload_conf", "pg_rotate_logfile", "pg_promote", "pg_switch_wal", "pg_create_restore_point",
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file", "pg_notify", "pg_advisory_lock",
    "pg_advisory_xact_lock", "pg_try_advisory_lock", "lo_import", "lo_export", "lo_unlink", "lo_create",
    "lo_put", "lo_from_bytea", "dblink", "dblink_exec", "dblink_connect", "dblink_send_query", "query_to_xml",
    "query_to_xmlschema", "query_to_xml_and_xmlschema", "nextval", "setval", "sleep", "benchmark", "load_file",
    "get_lock", "release_lock", "sys_exec", "sys_eval", "xp_cmdshell", "sp_executesql", "openrowset",
    "opendatasource", "openquery",
)
# ClickHouse table functions that read files or reach other servers with the server's own network access.
_CLICKHOUSE_FUNCTIONS = (
    "url", "file", "s3", "s3cluster", "gcs", "hdfs", "hdfscluster", "azureblobstorage", "remote", "remotesecure",
    "cluster", "clusterallreplicas", "mysql", "postgresql", "mongodb", "redis", "sqlite", "jdbc", "odbc",
    "executable", "input", "deltalake", "iceberg", "hudi", "urlcluster", "filecluster", "sleepeachrow",
)
_FUNC_RE = re.compile(r"\b(" + "|".join(_FUNCTIONS) + r")\s*\(", re.IGNORECASE)
_CH_FUNC_RE = re.compile(r"\b(" + "|".join(_CLICKHOUSE_FUNCTIONS) + r")\s*\(", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z_][a-z0-9_$]*", re.IGNORECASE)


class UnsafeSQL(Exception):
    """The SQL is not a single statement of the allowed kind. Safe to show."""


def _visible(sql: str) -> str:
    """The text a database would read as code: strings, quoted identifiers and plain comments blanked."""
    out: List[str] = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        two = sql[i:i + 2]
        if c in ("'", '"', "`"):
            j = i + 1
            while j < n:
                if sql[j] == "\\" and j + 1 < n and sql[j + 1] == c:
                    raise UnsafeSQL("a backslash right before a quote inside a string or name is read differently by "
                                    "different databases; write a quote inside a string as two quotes ('')")
                if sql[j] == c:
                    if j + 1 < n and sql[j + 1] == c:  # doubled quote inside
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                raise UnsafeSQL("a quote is not closed")
            out.append(" " if c == "'" else " q ")
            i = j + 1
        elif two == "--" and (i + 2 >= n or sql[i + 2] in " \t\r\n"):
            ends = [k for k in (sql.find("\n", i), sql.find("\r", i)) if k >= 0]
            i = min(ends) if ends else n
            out.append(" ")
        elif two == "/*" and sql[i + 2:i + 3] not in ("!", "+") and sql[i + 2:i + 4].upper() != "M!":
            j = sql.find("*/", i + 2)
            if j < 0:
                raise UnsafeSQL("a /* comment is not closed")
            out.append(" ")
            i = j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _one_statement(sql: str) -> tuple:
    """``(text to send, code, words)`` of a single statement, or UnsafeSQL."""
    if not isinstance(sql, str) or not sql.strip():
        raise UnsafeSQL("the SQL is empty")
    if len(sql) > MAX_SQL:
        raise UnsafeSQL(f"the SQL is longer than {MAX_SQL} characters")
    if "\x00" in sql:
        raise UnsafeSQL("the SQL contains a NUL character")
    text = sql.strip()
    while text.endswith(";"):
        text = text[:-1].rstrip()
    code = _visible(text)
    if ";" in code:
        raise UnsafeSQL("only one statement may be run at a time (found a ';' between statements)")
    words = [w.lower() for w in _WORD_RE.findall(code)]
    if not words:
        raise UnsafeSQL("the SQL is empty")
    return text, code, words


def _refuse(words: List[str], refused: set, what: str) -> None:
    bad = sorted({w for w in words if w in refused})
    if bad:
        raise UnsafeSQL(f"{what}, and this one contains {', '.join(w.upper() for w in bad)}. If that is a column "
                        "or table name, quote it (\"name\", or `name` on MySQL and ClickHouse).")


def _functions(code: str, engine: str) -> None:
    match = _FUNC_RE.search(code) or (_CH_FUNC_RE.search(code) if engine == "clickhouse" else None)
    if match:
        raise UnsafeSQL(f"the function {match.group(1)}() changes server state, reads files, reaches another "
                        "server or runs other SQL, so it may not be used")


def check_read(sql: str, engine: str = "") -> str:
    """The SQL to send (trailing semicolons removed) when it is one reading statement, else UnsafeSQL."""
    text, code, words = _one_statement(sql)
    if words[0] not in _START:
        raise UnsafeSQL("only reading queries may be run here: start with SELECT, WITH, VALUES, TABLE, SHOW, "
                        f"DESCRIBE or EXPLAIN (got {words[0].upper()})")
    refused = _READ_REFUSED | ({"format", "settings"} if engine == "clickhouse" else set())
    if words[0] == "show":  # SHOW CREATE TABLE, SHOW SETTINGS, SHOW TRANSACTION ISOLATION LEVEL only read
        refused = refused - _SHOW_WORDS
    _refuse(words, refused, "only reading queries may be run here")
    _functions(code, engine)
    return text


def check_write(sql: str, engine: str = "", ddl: bool = False) -> str:
    """The SQL to send when it is one data-changing statement (or, with ``ddl``, a schema change)."""
    text, code, words = _one_statement(sql)
    if words[0] in _START - {"with"}:
        raise UnsafeSQL(f"{words[0].upper()} reads; run it as a query instead")
    if words[0] not in _WRITE_START:
        raise UnsafeSQL("a changing statement starts with INSERT, UPDATE, DELETE, MERGE or REPLACE"
                        + (", or a schema change such as CREATE, ALTER or DROP" if ddl else "")
                        + f" (got {words[0].upper()})")
    _refuse(words, _SESSION_WORDS - {"set"}, "a statement may not touch transactions, locks, privileges or the session")
    if not ddl:
        _refuse(words, _DDL_WORDS - {"comment"},
                "this connection may change rows but not the schema (that needs access: full)")
    _functions(code, engine)
    return text


__all__ = ["check_read", "check_write", "UnsafeSQL", "MAX_SQL"]
