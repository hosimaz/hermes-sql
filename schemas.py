"""Tool schemas: what the model reads to decide when and how to call each tool."""
from __future__ import annotations

from typing import Any, Dict, List


def _schema(name: str, description: str, properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required}}


_CONN = {"type": "string", "description": "Connection name (see sql_status). May be omitted when the agent has "
                                          "only one connection."}

SCHEMAS = {
    "sql_status": _schema(
        "sql_status", "The database connections this agent has: name, engine (postgres, mysql or clickhouse), "
        "host, database, whether it may only read or also change data, and any configuration warnings. Pass "
        "connection to also test the login to that one.",
        {"connection": {"type": "string", "description": "Test the login to this connection ('*' = all)."}}, []),
    "sql_schema": _schema(
        "sql_schema", "Tables and views of a connection's database, with row estimates. Pass table (a name, or "
        "part of one) to get columns, types, keys and references. Read the schema before writing SQL.",
        {"connection": _CONN, "table": {"type": "string", "description": "A table name, schema.table, or part of "
                                                                         "a name."}}, []),
    "sql_query": _schema(
        "sql_query", "Run ONE read-only SQL statement (SELECT, WITH, SHOW, DESCRIBE, EXPLAIN) on a connection and "
        "return the rows. Write the SQL in the dialect of the connection's engine. It runs in the database's own "
        "read-only mode; writes, several statements and session changes are refused. Results are cut to a row "
        "limit, so aggregate in SQL rather than pulling many rows.",
        {"connection": _CONN, "sql": {"type": "string"},
         "max_rows": {"type": "integer", "description": "Most rows to return (capped by the agent's settings)."}},
        ["sql"]),
    "sql_execute": _schema(
        "sql_execute", "Run ONE statement that changes data (INSERT, UPDATE, DELETE; schema changes only where "
        "the connection allows them) and commit it. Only on connections whose access is write or admin. It "
        "cannot be undone: check with a SELECT what it will touch first, and do it only when a person asked for "
        "this change.",
        {"connection": _CONN, "sql": {"type": "string"}}, ["connection", "sql"]),
}
