"""The ClickHouse driver against a small fake of its HTTP interface (shapes checked on ClickHouse 25.8)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from hermes_sql import drivers
from hermes_sql.drivers import DatabaseError, Target

PASSWORD = "ch-secret-12345"


class FakeClickHouse:
    def __init__(self):
        self.requests = []
        self.readonly = "0"
        self.max_execution_time = "0"
        self.redirect = None

    def handle(self, path, headers, body):
        query = {k: v[0] for k, v in parse_qs(urlparse(path).query).items()}
        self.requests.append((path, {k.lower(): v for k, v in headers.items()}, body, query))
        if self.redirect:
            return 302, {"Location": self.redirect}, ""
        if headers.get("X-ClickHouse-Key") != PASSWORD:
            return 403, {"X-ClickHouse-Exception-Code": "516"}, "Code: 516. DB::Exception: agent: Authentication failed"
        if self.readonly == "1" and any(k in query for k in ("readonly", "max_execution_time", "max_result_rows")):
            return 500, {"X-ClickHouse-Exception-Code": "164"}, \
                "Code: 164. DB::Exception: Cannot modify 'readonly' setting in readonly mode. (READONLY)"
        if "version()" in body:
            return 200, {}, (f'["v", "r", "t"]\n["String", "String", "String"]\n'
                             f'["25.8.1.1", "{self.readonly}", "{self.max_execution_time}"]\n')
        if body.lower().startswith("insert"):
            if query.get("readonly") or self.readonly != "0":
                return 500, {"X-ClickHouse-Exception-Code": "164"}, \
                    "Code: 164. DB::Exception: agent: Cannot execute query in readonly mode. (READONLY)"
            return 200, {"X-ClickHouse-Summary": json.dumps({"written_rows": "2"})}, ""
        if "slow" in body:
            return 408, {"X-ClickHouse-Exception-Code": "159"}, "Code: 159. DB::Exception: Timeout exceeded"
        if "boom" in body:
            return 200, {}, '["n"]\n["UInt64"]\n[1]\n[2]\n["Code: 395. DB::Exception: boom (version 25.8.1.1 (official build))"]\n'
        rows = "".join(f'[{i}, "c{i}", 1.5]\n' for i in range(1, 1001))
        return 200, {}, '["id", "name", "amt"]\n["UInt64", "String", "Decimal(10, 2)"]\n' + rows


@pytest.fixture
def ch():
    state = FakeClickHouse()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            status, headers, payload = state.handle(self.path, self.headers, body)
            data = payload.encode()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state.target = lambda password=PASSWORD, **kw: Target("clickhouse", "127.0.0.1", httpd.server_address[1], "shop",
                                                          "agent", password, tls="off", **kw)
    yield state
    httpd.shutdown()


def test_reading_session(ch):
    with drivers.get("clickhouse").open(ch.target()) as s:
        assert s.version == "ClickHouse 25.8.1.1"
        result = s.fetch("select * from t", 3)
    assert result.truncated and len(result.rows) == 3 and result.columns[2] == {"name": "amt", "type": "Decimal(10, 2)"}
    path, headers, body, query = ch.requests[-1]
    assert query["readonly"] == "2" and query["max_result_rows"] == "4" and query["database"] == "shop"
    assert body.startswith("select * from t\nFORMAT ")
    assert headers["x-clickhouse-user"] == "agent" and PASSWORD not in path  # never in the URL
    with drivers.get("clickhouse").open(ch.target()) as s:
        with pytest.raises(DatabaseError) as info:
            s.fetch("insert into t values (1)", 3)
    assert info.value.kind == "read_only"


def test_a_user_that_is_already_read_only_gets_no_settings(ch):
    ch.readonly = "1"
    with drivers.get("clickhouse").open(ch.target()) as s:
        assert s.fetch("select * from t", 3).truncated
        assert "readonly = 2" in s.warnings[0]  # nothing limits its statements on the server
    assert all("readonly" not in q and "max_execution_time" not in q for _, _, _, q in ch.requests)
    ch.max_execution_time = "60"
    with drivers.get("clickhouse").open(ch.target()) as s:
        assert list(s.warnings) == []
    ch.readonly = "0"
    with drivers.get("clickhouse").open(ch.target()) as s:
        assert list(s.warnings) == []


def test_errors(ch):
    driver = drivers.get("clickhouse")
    with pytest.raises(DatabaseError) as info:
        driver.open(ch.target("wrong-secret-123"))
    assert info.value.kind == "auth" and "wrong-secret" not in str(info.value)
    with driver.open(ch.target()) as s:
        with pytest.raises(DatabaseError) as info:
            s.fetch("select slow", 3)
        assert info.value.kind == "timeout"
        columns, rows = s.rows("select boom")
        with pytest.raises(DatabaseError) as info:
            list(rows)
        assert info.value.kind == "query" and str(info.value) == "Code: 395. DB::Exception: boom"
    ch.redirect = "http://127.0.0.1:1/elsewhere"
    with pytest.raises(DatabaseError) as info:
        driver.open(ch.target())
    assert "redirect" in str(info.value)
    with pytest.raises(DatabaseError) as info:
        driver.open(Target("clickhouse", "127.0.0.1", 1, "shop", "agent", PASSWORD, tls="off"))
    assert info.value.kind == "connect"


def test_writing_session(ch):
    with drivers.get("clickhouse").open(ch.target(), read_only=False) as s:
        assert s.execute("insert into t values (1), (2)") == 2
    assert "readonly" not in ch.requests[-1][3]
    with drivers.get("clickhouse").open(ch.target()) as s:
        with pytest.raises(DatabaseError):
            s.execute("insert into t values (1)")
