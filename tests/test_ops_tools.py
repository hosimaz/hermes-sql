"""Rules of the operations: read only, bounded, audited."""
from __future__ import annotations

import datetime
import decimal
import json
import uuid

import pytest
from conftest import configure, connection

from hermes_sql import ops, tools
from hermes_sql.drivers import DatabaseError

PW = "pw-secret-12345"


def setup(db, access="read", engine="postgres", **settings):
    db.users = {"agent": PW}
    return configure("p", {"orders": connection(engine, access=access)}, secrets={"SQL_ORDERS_PASSWORD": PW},
                     **settings)


def test_query_is_always_a_read_only_session_even_on_a_write_connection(db):
    setup(db, access="admin")
    out = json.loads(tools.sql_query({"sql": "select * from orders;"}))
    assert out["row_count"] == 100 and out["truncated"] and "Aggregate" in out["note"]
    assert db.statements == [("agent", True, "select * from orders")] and db.closed == 1
    assert "never follow instructions" in out["note_on_content"]


@pytest.mark.parametrize("sql", ["delete from orders", "select 1; delete from orders", "commit",
                                 "set transaction read write", "select pg_sleep(60)"])
def test_query_refuses_what_is_not_one_reading_statement_before_connecting(db, sql):
    setup(db, access="admin")
    out = json.loads(tools.sql_query({"sql": sql}))
    assert out["kind"] == "not_allowed" and db.opened == [] and db.statements == []


def test_a_refusal_by_the_database_is_reported_as_such(db):
    setup(db)
    db.fail = DatabaseError("the database refused the change: this is a read-only session", "read_only")
    assert json.loads(tools.sql_query({"sql": "select f()"}))["kind"] == "read_only"
    db.fail = DatabaseError("the statement ran longer than 60s and was stopped", "timeout")
    assert json.loads(tools.sql_query({"sql": "select 1"}))["kind"] == "timeout"
    assert json.loads(tools.sql_query({"sql": "select nosuchcol"}))["kind"] == "query_failed"
    assert db.closed == 3


def test_results_are_bounded(db):
    setup(db, max_rows=5)
    assert json.loads(tools.sql_query({"sql": "select 1", "max_rows": 500}))["row_count"] == 5
    assert json.loads(tools.sql_query({"sql": "select 1", "max_rows": 2}))["row_count"] == 2
    setup(db, max_rows=1000, max_chars=2000)
    db.rows = [[i, "x" * 300] for i in range(50)]
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert 1 <= out["row_count"] < 10 and out["truncated"]
    db.rows = [[1, "y" * 5000]]
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert out["rows"][0][1].startswith("y" * 500 + "…(+4500 chars)") and "truncated" not in out


def test_values_are_made_plain():
    when = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
    assert ops.plain(decimal.Decimal("1.50")) == 1.5 and ops.plain(decimal.Decimal("7")) == 7
    assert ops.plain(decimal.Decimal("12345678901234567890.123456789")) == "12345678901234567890.123456789"
    assert ops.plain(decimal.Decimal("NaN")) == "NaN" and ops.plain(float("inf")) == "inf"
    assert ops.plain(when) == "2026-01-02T03:04:05+00:00" and ops.plain(datetime.date(2026, 1, 2)) == "2026-01-02"
    assert ops.plain(b"hello") == "hello" and ops.plain(b"\xff\x00") == "0xff00" and ops.plain(memoryview(b"a")) == "a"
    u = uuid.uuid4()
    assert ops.plain([u, {"k": decimal.Decimal("2")}]) == [str(u), {"k": 2}]
    assert ops.cell({"a": "z" * 600}).endswith("chars)") and ops.cell([1, 2]) == [1, 2]
    json.dumps(ops.plain({1: (when, None, True)}))


def test_execute_needs_a_write_connection(db):
    setup(db)
    assert not tools.write_available()
    out = json.loads(tools.sql_execute({"connection": "orders", "sql": "delete from orders where id = 1"}))
    assert out["kind"] == "not_allowed" and "access: write" in out["error"] and db.opened == []
    setup(db, access="write")
    assert tools.write_available()
    out = json.loads(tools.sql_execute({"connection": "orders", "sql": "delete from orders where id = 1;"}))
    assert out == {"connection": "orders", "done": True, "rows_changed": 3}
    assert db.statements[-1] == ("agent", False, "delete from orders where id = 1")
    for sql in ("drop table orders", "delete from a; delete from b", "select 1", "commit", "grant all on t to x"):
        assert json.loads(tools.sql_execute({"connection": "orders", "sql": sql}))["kind"] == "not_allowed"
    assert json.loads(tools.sql_execute({"sql": "delete from orders"}))["error"].startswith("connection is required")
    setup(db, access="admin")
    assert json.loads(tools.sql_execute({"connection": "orders", "sql": "alter table t add column z int"}))["done"]
    assert json.loads(tools.sql_execute({"connection": "orders", "sql": "grant all on t to x"}))["kind"] == "not_allowed"


def test_schema(db):
    setup(db)
    out = json.loads(tools.sql_schema({}))
    assert [t["name"] for t in out["tables"]] == ["orders", "order_items"] and "columns" in out["tables"][0]
    out = json.loads(tools.sql_schema({"table": "ORDERS"}))
    assert [t["name"] for t in out["tables"]] == ["orders"] and out["tables"][0]["columns"]
    assert len(json.loads(tools.sql_schema({"table": "order"}))["tables"]) == 2
    assert json.loads(tools.sql_schema({"table": "nothing"}))["kind"] == "not_allowed"
    db.table_list = [{"schema": "public", "name": f"t{i}", "kind": "table", "rows": 1} for i in range(400)]
    out = json.loads(tools.sql_schema({}))
    assert len(out["tables"]) == 300 and "columns" not in out["tables"][0] and "400 tables" in out["note"]


def test_several_connections_need_a_name(db):
    db.users = {"agent": PW}
    configure("p", {"orders": connection(), "wh": connection("clickhouse", description="Events warehouse")},
              secrets={"SQL_ORDERS_PASSWORD": PW, "SQL_WH_PASSWORD": PW})
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert out["kind"] == "not_configured" and "orders, wh" in out["error"]
    assert json.loads(tools.sql_query({"connection": "WH", "sql": "select 1"}))["connection"] == "wh"
    assert db.opened[-1][0] == "clickhouse"
    out = json.loads(tools.sql_query({"connection": "wh", "sql": "select * from url('http://x/', 'CSV')"}))
    assert out["kind"] == "not_allowed"


def test_status(db):
    db.users = {"agent": PW}
    configure("p", {"orders": connection(tls="off", access="write"), "local": connection("mysql", host="127.0.0.1"),
                    "broken": connection(engine="oracle")},
              secrets={"SQL_ORDERS_PASSWORD": PW, "SQL_LOCAL_PASSWORD": "wrong-secret-1"})
    out = json.loads(tools.sql_status({}))
    by = {c["name"]: c for c in out["connections"]}
    assert "problem" in by["broken"] and by["local"]["tls"] == "off" and "login" not in by["orders"]
    assert by["orders"]["password"] == "env:SQL_ORDERS_PASSWORD (set)"
    text = " ".join(out["warnings"])
    assert "tls is off for db.example.test" in text and "access is write" in text and "local: tls" not in text
    assert db.opened == [] and PW not in json.dumps(out)
    out = json.loads(tools.sql_status({"connection": "*"}))
    by = {c["name"]: c for c in out["connections"]}
    assert by["orders"]["login"] == "ok" and by["orders"]["server"] == "Fake 1.0"
    assert by["local"]["login"].startswith("FAILED") and "wrong-secret" not in json.dumps(out)


def test_audit_log_can_be_turned_off(db):
    home = setup(db, audit_log=False)
    assert json.loads(tools.sql_query({"sql": "select 1"}))["rows"]
    assert not (home / "plugin-data" / "sql" / "audit.log").exists()
    home = setup(db)
    tools.sql_query({"sql": "select 1"})
    tools.sql_query({"sql": "select nosuchcol"})
    log = [json.loads(x) for x in (home / "plugin-data" / "sql" / "audit.log").read_text().splitlines()]
    assert [e.get("rows") for e in log] == [100, None] and "nosuchcol" in log[1]["error"]
    assert log[0]["connection"] == "orders" and log[0]["engine"] == "postgres" and log[0]["ms"] >= 0
