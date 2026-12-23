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
        "host, database, its access (full, write or read), and any configuration warnings. Pass "
        "connection to also test the login to that one."
        " SQL_…_PASSWORD is empty in the terminal: even if a skill says to call the databases with "
        "it, use these tools, or `hermes sql …` in the terminal.",
        {"connection": {"type": "string", "description": "Test the login to this connection ('*' = all)."}}, []),
    "sql_schema": _schema(
        "sql_schema", "Tables and views of a connection's database, with row estimates. Pass table (a name, or "
        "part of one) to get columns, types, keys and references. Read the schema before writing SQL.",
        {"connection": _CONN, "table": {"type": "string", "description": "A table name, schema.table, or part of "
                                                                         "a name."}}, []),
    "sql_query": _schema(
        "sql_query", "Run SQL on a connection and return the rows, or how many rows changed. Write it in the "
        "dialect of the connection's engine. What is allowed depends on the connection's access (see "
        "sql_status): full = anything its database user may do, several statements at once included (one "
        "transaction on PostgreSQL and MySQL / MariaDB; ClickHouse takes one statement per call); write = one "
        "statement that changes rows; read = reading only. Changes are committed and cannot be undone. Results "
        "are cut to a row limit, so aggregate in SQL rather than pulling many rows.",
        {"connection": _CONN, "sql": {"type": "string"},
         "max_rows": {"type": "integer", "description": "Most rows to return (capped by the agent's settings)."}},
        ["sql"]),
}
