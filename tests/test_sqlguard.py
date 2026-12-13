"""The statement check: what it lets through and what it refuses."""
from __future__ import annotations

import pytest

from hermes_sql import sqlguard
from hermes_sql.sqlguard import UnsafeSQL, check_read, check_write

READS = [
    "select 1",
    "SELECT * FROM orders WHERE note = 'delete; drop table x'",
    "with t as (select 1 as a) select * from t;",
    "select \"comment\", `start` from t",
    "select case when a > 1 then 'x' else 'y' end from t",
    "select replace(name, 'a', 'b') from t",
    "select * from system.tables",
    "show tables",
    "show create table orders",
    "SHOW TRANSACTION ISOLATION LEVEL",
    "describe orders",
    "explain select * from orders",
    "(select 1) union (select 2)",
    "select 1 -- a note; drop table x\n",
    "select /* ; delete from t */ 1",
    "values (1), (2)",
]
NOT_READS = [
    "", "   ", "delete from t", "update t set a = 1", "insert into t values (1)", "drop table t",
    "select 1; delete from t", "select 1; select 2", "set transaction read write", "commit", "begin",
    "select * into zz from t", "select * from t into outfile '/tmp/x'", "with d as (delete from t returning *) select * from d",
    "/*! delete from t */ select 1", "select 1 /*!; delete from t */", "select /*+ hint */ 1; drop table t",
    "select set_config('transaction_read_only', 'off', true)", "select pg_sleep(100)", "select sleep(100)",
    "select * from dblink('host=x', 'delete from t')", "select load_file('/etc/passwd')",
    "select 'a\\' ; delete from t --'", "select 'abc", "select 1 /* open", "create table zz (i int)",
    "truncate t", "call cleanup()", "explain analyze delete from t", "copy t to stdout", "lock tables t write",
    "select 1 --x\n; delete from t", "select $$ ; $$; delete from t", "x" * (sqlguard.MAX_SQL + 1), "select 1\x00",
    "start transaction", "use other", "grant all on t to x", "optimize table t",
    "show tables; create table zz (i int)", "show create table t into outfile '/tmp/x'",
]


@pytest.mark.parametrize("sql", READS)
def test_reading_statements_pass(sql):
    assert check_read(sql)


@pytest.mark.parametrize("sql", NOT_READS)
def test_everything_else_is_refused(sql):
    with pytest.raises(UnsafeSQL):
        check_read(sql)


def test_the_trailing_semicolon_is_removed():
    assert check_read("select 1 ;; ") == "select 1"


def test_a_keyword_used_as_a_name_says_how_to_quote_it():
    with pytest.raises(UnsafeSQL) as info:
        check_read("select comment from tickets")
    assert "COMMENT" in str(info.value) and "quote it" in str(info.value)


@pytest.mark.parametrize("sql", [
    "select * from url('http://169.254.169.254/latest', 'CSV', 'a String')",
    "select * from file('/etc/passwd', 'CSV', 'a String')",
    "select * from remote('other:9000', db.t)", "select * from s3('https://bucket/x.csv')",
    "select * from mysql('h:3306', 'db', 't', 'u', 'p')", "select 1 format TSV", "select 1 settings readonly = 0",
    "select * from t into outfile 'x'", "select sleepEachRow(3) from numbers(10)",
])
def test_clickhouse_table_functions_and_clauses(sql):
    with pytest.raises(UnsafeSQL):
        check_read(sql, "clickhouse")


def test_clickhouse_show_statements():
    assert check_read("show create table events", "clickhouse") and check_read("show settings like 'max%'", "clickhouse")
    with pytest.raises(UnsafeSQL):
        check_read("show tables format TSV", "clickhouse")


def test_clickhouse_only_words_do_not_restrict_other_engines():
    assert check_read("select url(link), format('%s', a) from t", "postgres")
    assert check_read("select toStartOfMonth(ts), uniqExact(user_id) from events group by 1", "clickhouse")


@pytest.mark.parametrize("sql", [
    "insert into t (a) values (1)", "update t set a = 1 where id = 2", "delete from t where id = 2",
    "with x as (select 1) insert into t select * from x", "replace into t (id) values (1)",
])
def test_changing_statements(sql):
    assert check_write(sql)


@pytest.mark.parametrize("sql", [
    "select 1", "show tables", "delete from t; delete from u", "begin", "commit", "set search_path = x",
    "update t set a = 1; commit", "lock table t", "insert into t select pg_sleep(10)", "grant all on t to x",
    "call p()", "start transaction",
])
def test_changing_statements_refused(sql):
    with pytest.raises(UnsafeSQL):
        check_write(sql, ddl=True)


@pytest.mark.parametrize("sql", ["create table zz (i int)", "alter table t add column z int", "drop table t",
                                 "truncate table t", "create index i on t (a)"])
def test_schema_changes_need_full_access(sql):
    with pytest.raises(UnsafeSQL) as info:
        check_write(sql)
    assert "access: full" in str(info.value) or "starts with" in str(info.value)
    assert check_write(sql, ddl=True)
