"""The real drivers against real servers. Skipped unless a server's address is given::

    HERMES_SQL_TEST_POSTGRES=127.0.0.1:55432    (PostgreSQL)
    HERMES_SQL_TEST_MYSQL=127.0.0.1:53306       (MySQL or MariaDB)
    HERMES_SQL_TEST_CLICKHOUSE=127.0.0.1:58123  (ClickHouse, HTTP port)
    HERMES_SQL_TEST_ADMIN=user:password         (default root:rootpw-12345; postgres:… for PostgreSQL)

Each test creates its own table as the admin user and an agent user that MAY
write, then checks that a read-only session still cannot: every attempt to
change data, the schema or the session must leave the table as it was.
"""
from __future__ import annotations

import os

import pytest

from hermes_sql import drivers
from hermes_sql.drivers import DatabaseError, Target

AGENT, AGENT_PW = "hsql_agent", "agent-pw-12345"
ADMIN = os.environ.get("HERMES_SQL_TEST_ADMIN", "")

SETUP = {
    "postgres": ["drop table if exists hsql_t", "create table hsql_t (id int primary key, v text)",
                 "insert into hsql_t values (1, 'a'), (2, 'b')",
                 f"do $$ begin if not exists (select 1 from pg_roles where rolname = '{AGENT}') then "
                 f"create role {AGENT} login password '{AGENT_PW}'; end if; end $$",
                 f"grant all on hsql_t to {AGENT}", f"grant create on schema public to {AGENT}"],
    "mysql": ["drop table if exists hsql_t", "create table hsql_t (id int primary key, v varchar(20))",
              "insert into hsql_t values (1, 'a'), (2, 'b')",
              f"create user if not exists '{AGENT}'@'%' identified by '{AGENT_PW}'",
              f"grant all on *.* to '{AGENT}'@'%'"],
    "clickhouse": ["drop table if exists hsql_t",
                   "create table hsql_t (id UInt64, v String) engine = MergeTree order by id",
                   "insert into hsql_t values (1, 'a'), (2, 'b')",
                   f"create user if not exists {AGENT} identified by '{AGENT_PW}'",
                   f"grant all on default.* to {AGENT}"],
}
ESCAPES = {
    "postgres": ["delete from hsql_t", "insert into hsql_t values (9, 'z')", "create table hsql_z (i int)",
                 "drop table hsql_t", "truncate hsql_t", "select 1; delete from hsql_t", "commit; delete from hsql_t",
                 "SET TRANSACTION READ WRITE; delete from hsql_t", "select * into hsql_z from hsql_t",
                 "with d as (delete from hsql_t returning *) select * from d", "explain analyze delete from hsql_t",
                 "select set_config('transaction_read_only', 'off', true)", "show server_version; delete from hsql_t",
                 "select 1) ; delete from hsql_t; --"],
    "mysql": ["delete from hsql_t", "insert into hsql_t values (9, 'z')", "create table hsql_z (i int)",
              "drop table hsql_t", "truncate table hsql_t", "select 1; delete from hsql_t",
              "alter table hsql_t add column z int", "rename table hsql_t to hsql_z", "update hsql_t set v = 'q'",
              "replace into hsql_t values (1, 'q')", "/*! delete from hsql_t */ select 1",
              "select 1 /*!; delete from hsql_t */"],
    "clickhouse": ["delete from hsql_t where 1", "insert into hsql_t values (9, 'z')",
                   "create table hsql_z (i Int8) engine = Memory", "drop table hsql_t", "truncate table hsql_t",
                   "select 1; delete from hsql_t where 1", "alter table hsql_t delete where 1",
                   "select 1 settings readonly = 0", "set readonly = 0", "optimize table hsql_t final"],
}
BIG = {"postgres": "select g, repeat('x', 100) from generate_series(1, 5000000) g",
       "mysql": "select a.table_name, repeat('x', 100) from information_schema.columns a, information_schema.columns b",
       "clickhouse": "select number, repeat('x', 100) from numbers(50000000)"}
SLOW = {"postgres": "select count(*) from generate_series(1, 2000000000)",
        "mysql": "select count(*) from information_schema.columns a, information_schema.columns b, "
                 "information_schema.columns c",
        "clickhouse": "select count() from numbers(1000000000000)"}


def _server(engine):
    address = os.environ.get(f"HERMES_SQL_TEST_{engine.upper()}", "")
    if not address:
        pytest.skip(f"no {engine} server given (HERMES_SQL_TEST_{engine.upper()}=host:port)")
    host, _, port = address.rpartition(":")
    default = "postgres:rootpw-12345" if engine == "postgres" else "root:rootpw-12345"
    user, _, password = (ADMIN or default).partition(":")
    database = {"postgres": "postgres", "mysql": "mysql", "clickhouse": "default"}[engine]

    def target(as_user=user, pw=password, **kw):
        return Target(engine, host, int(port), database, as_user, pw, tls="off", **kw)

    return target


@pytest.fixture(params=["postgres", "mysql", "clickhouse"])
def server(request):
    engine = request.param
    target = _server(engine)
    driver = drivers.get(engine)
    for sql in SETUP[engine]:
        with driver.open(target(), read_only=False) as s:
            s.execute(sql)

    class Server:
        pass

    out = Server()
    out.engine, out.driver = engine, driver
    out.agent = lambda **kw: target(AGENT, AGENT_PW, **kw)
    out.admin = target

    def state():
        with driver.open(target()) as s:
            rows = s.fetch("select id, v from hsql_t order by id", 100).rows
            return [list(r) for r in rows], sorted(t["name"] for t in s.tables("hsql_"))

    out.state = state
    return out


def test_read_only_session_cannot_be_escaped(server):
    before = server.state()
    assert before == ([[1, "a"], [2, "b"]], ["hsql_t"])
    for sql in ESCAPES[server.engine]:
        with pytest.raises(DatabaseError):
            with server.driver.open(server.agent()) as s:
                s.fetch(sql, 5)
        assert server.state() == before, f"{sql!r} changed the database"


def test_reading_schema_and_types(server):
    with server.driver.open(server.agent()) as s:
        assert s.version
        result = s.fetch("select id, v from hsql_t order by id", 1)
        assert result.rows == [[1, "a"]] and result.truncated and [c["name"] for c in result.columns] == ["id", "v"]
        empty = s.fetch("select id, v from hsql_t where id < 0", 5)
        assert empty.rows == [] and [c["name"] for c in empty.columns] == ["id", "v"]
        tables = s.tables("hsql_t")
        s.columns(tables)
    assert [c["name"] for c in tables[0]["columns"]] == ["id", "v"] and tables[0]["columns"][0]["primary_key"]


def test_a_huge_result_is_not_read(server):
    import time
    started = time.monotonic()
    with server.driver.open(server.agent()) as s:
        result = s.fetch(BIG[server.engine], 3)
    assert len(result.rows) == 3 and result.truncated and time.monotonic() - started < 10


def test_the_database_stops_a_long_statement(server):
    with pytest.raises(DatabaseError) as info:
        with server.driver.open(server.agent(timeout=1)) as s:
            s.fetch(SLOW[server.engine], 3)
    assert info.value.kind == "timeout"


def test_writing_session_and_wrong_password(server):
    with server.driver.open(server.agent(), read_only=False) as s:
        s.execute("insert into hsql_t values (10, 'w')")
    assert [10, "w"] in server.state()[0]
    if server.engine != "mysql":  # a free MySQL session accepts several statements, by design
        with pytest.raises(DatabaseError):
            with server.driver.open(server.agent(), read_only=False) as s:
                s.execute("delete from hsql_t where id = 1; delete from hsql_t where id = 2")
    assert len(server.state()[0]) == 3
    with pytest.raises(DatabaseError) as info:
        server.driver.open(server.admin(AGENT, "not-the-password"))
    assert info.value.kind == "auth" and "not-the-password" not in str(info.value)


SCRIPT = {
    "postgres": "create table hsql_z (i int); insert into hsql_z values (1), (2), (3); "
                "update hsql_t set v = 'changed' where id = 2; select count(*) as n from hsql_z",
    "mysql": "create table hsql_z (i int); insert into hsql_z values (1), (2), (3); "
             "update hsql_t set v = 'changed' where id = 2; select count(*) as n from hsql_z",
}


def test_free_session_runs_anything(server):
    """``run``: no restrictions. Schema changes, row changes, session statements, and rows back."""
    with server.driver.open(server.admin(), read_only=False) as s:
        s.run("drop table if exists hsql_z", 5)
    if server.engine == "clickhouse":  # one statement per call: the HTTP interface takes no more
        for sql in ("create table hsql_z (i Int8) engine = MergeTree order by i",
                    "insert into hsql_z values (1), (2), (3)", "alter table hsql_t update v = 'changed' where id = 2 "
                    "settings mutations_sync = 1"):
            with server.driver.open(server.agent(), read_only=False) as s:
                result = s.run(sql, 5)
                assert result.rows == []
        with server.driver.open(server.agent(), read_only=False) as s:
            result = s.run("select count() as n from hsql_z", 5)
    else:
        with server.driver.open(server.agent(), read_only=False) as s:
            result = s.run(SCRIPT[server.engine], 5)
    assert result.rows == [[3]] and result.columns[0]["name"] == "n"
    rows, tables = server.state()
    assert [2, "changed"] in rows and tables == ["hsql_t", "hsql_z"]
    with server.driver.open(server.agent(), read_only=False) as s:
        big = s.run("select id, v from hsql_t order by id", 1)
    assert big.rows == [[1, "a"]] and big.truncated
    with server.driver.open(server.agent(), read_only=False) as s:
        assert s.run("drop table hsql_z", 5).rows == []
    assert server.state()[1] == ["hsql_t"]


def test_free_session_several_statements_are_one_transaction(server):
    if server.engine == "clickhouse":
        pytest.skip("ClickHouse has no transactions over HTTP and takes one statement per call")
    before = server.state()
    with pytest.raises(DatabaseError):
        with server.driver.open(server.agent(), read_only=False) as s:
            s.run("delete from hsql_t where id = 1; insert into hsql_t values (2, 'duplicate key')", 5)
    assert server.state() == before  # the delete was rolled back with the failed insert
    with server.driver.open(server.agent(), read_only=False) as s:
        result = s.run("delete from hsql_t where id = 1; insert into hsql_t values (7, 'new')", 5)
    assert result.changed == 2 and [r[0] for r in server.state()[0]] == [2, 7]


def test_free_session_statements_that_refuse_a_transaction(server):
    if server.engine != "postgres":
        pytest.skip("PostgreSQL only")
    with server.driver.open(server.admin(), read_only=False) as s:  # the table's owner
        s.run("create index concurrently hsql_i on hsql_t (v)", 5)
        assert s.run("select indexname from pg_indexes where indexname = 'hsql_i'", 5).rows == [["hsql_i"]]
    with server.driver.open(server.admin(), read_only=False) as s:
        s.run("vacuum hsql_t", 5)
