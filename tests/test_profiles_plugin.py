"""Profiles, registration, the manifest and `hermes sql`."""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path

import conftest
import pytest
import yaml
from conftest import configure, connection, use

import hermes_sql
from hermes_sql import account, cli, env_scrub, tools

ROOT = Path(__file__).resolve().parent.parent


def test_each_profile_uses_its_own_connections_and_password(db, monkeypatch):
    db.users = {"alpha_ro": "alpha-secret-1", "beta_ro": "beta-secret-2"}
    monkeypatch.setenv("SQL_ORDERS_PASSWORD", "boss-secret-0")  # never read by the plugin
    configure("alpha", {"orders": connection(user="alpha_ro")}, secrets={"SQL_ORDERS_PASSWORD": "alpha-secret-1"})
    configure("beta", {"orders": connection("mysql", user="beta_ro", host="other.example.test")},
              secrets={"SQL_ORDERS_PASSWORD": "beta-secret-2"})
    for name, user, password, engine in (("alpha", "alpha_ro", "alpha-secret-1", "postgres"),
                                         ("beta", "beta_ro", "beta-secret-2", "mysql")):
        use(name)
        db.opened.clear()
        out = json.loads(tools.sql_query({"sql": "select 1"}))
        assert out["rows"] and out["connection"] == "orders"
        assert [(o[0], o[2], o[3], o[4]) for o in db.opened] == [(engine, user, password, True)]
        assert password not in json.dumps(out)
    use("gamma")
    db.opened.clear()
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert out["kind"] == "not_configured" and "'gamma'" in out["error"] and db.opened == []
    assert not tools.read_available()


def test_a_connection_without_its_secret(db):
    configure("half", {"orders": connection()})
    assert tools.read_available()
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert out["kind"] == "credential" and "SQL_ORDERS_PASSWORD" in out["error"] and db.opened == []
    status = json.loads(tools.sql_status({}))
    assert "MISSING" in status["connections"][0]["password"] and status["warnings"]


def test_a_password_in_the_settings_is_refused(db):
    configure("bad", {"orders": connection(password="hunter2-hunter2")})
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert out["kind"] == "not_configured" and "reference" in out["error"] and "hunter2" not in out["error"]
    assert db.opened == []


@pytest.mark.parametrize("spec, problem", [
    ({"engine": "oracle"}, "engine"), ({"host": "db/evil"}, "host"), ({"host": ""}, "host"),
    ({"user": ""}, "user"), ({"access": "root"}, "access"), ({"tls": "maybe"}, "tls"),
    ({"port": 70000}, "port"), ({"database": ""}, "database"), ({"ca_file": "relative.pem"}, "ca_file"),
    ({"password": "env:ORDERS_PASSWORD"}, None),
])
def test_invalid_connections(db, spec, problem):
    configure("p", {"orders": connection(**spec)}, secrets={"SQL_ORDERS_PASSWORD": "x-secret-1", "ORDERS_PASSWORD": "y"})
    out = json.loads(tools.sql_query({"connection": "orders", "sql": "select 1"}))
    assert "error" in out and db.opened == []
    if problem:
        assert problem in out["error"]
    else:  # a secret outside the SQL_ prefix cannot be kept out of the shell, so it is not read
        assert out["kind"] == "credential" and "SQL_" in out["error"]


def test_connections_as_the_list_the_plugin_writes(db):
    db.users = {"agent": "pw-secret-12345"}
    configure("p", [{"name": "orders", **connection()}, {"name": "wh", **connection("clickhouse")}, "junk",
                    {"engine": "postgres"}, {"name": "orders", **connection("mysql")}],
              secrets={"SQL_ORDERS_PASSWORD": "pw-secret-12345"})
    status = json.loads(tools.sql_status({}))
    assert [(c["name"], c["engine"]) for c in status["connections"]] == [("orders", "mysql"), ("wh", "clickhouse")]
    assert json.loads(tools.sql_query({"connection": "orders", "sql": "select 1"}))["rows"]
    configure("q", [])
    assert not tools.read_available()


def test_defaults_per_engine():
    c = account.Connection("wh", {"engine": "ClickHouse", "host": "ch.example.test", "user": "u"})
    assert (c.engine, c.tls, c.port, c.access, c.password_ref) == ("clickhouse", "on", 8443, "full",
                                                                 "env:SQL_WH_PASSWORD")
    assert account.Connection("wh", {"engine": "clickhouse", "host": "localhost"}).port == 8123
    assert account.Connection("x", {"engine": "mariadb", "host": "127.0.0.1"}).engine == "mysql"
    assert account.Connection("x", {"engine": "postgresql", "host": "h", "tls": False}).tls == "off"
    assert account.Connection("x", {"engine": "postgres", "host": "h", "tls": True}).port == 5432
    assert account.default_env("orders-replica") == "SQL_ORDERS_REPLICA_PASSWORD"
    assert [account.Connection("x", {"access": a}).access for a in ("", "admin", "Read-Only", "write", "READ")] \
        == ["full", "full", "read", "write", "read"]


def test_secret_names_are_kept_out_of_the_shell(db):
    configure("p", {"orders": connection(), "wh": connection("clickhouse", password="env:SQL_WAREHOUSE_KEY"),
                    "vault": connection(password="passbolt:Orders DB")}, secrets={})
    account.resolve()
    assert {"SQL_ORDERS_PASSWORD", "SQL_WAREHOUSE_KEY"} <= env_scrub.names()


def run_cli(capsys, *args):
    rc = cli.run(list(args))
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_cli(db, tmp_path, capsys, monkeypatch):
    db.users = {"agent": "pw-secret-12345"}
    home = configure("alpha", {"orders": connection(), "ro": connection(access="read")},
                     secrets={"SQL_ORDERS_PASSWORD": "pw-secret-12345", "SQL_RO_PASSWORD": "pw-secret-12345"})
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "slack")
    rc, out, err = run_cli(capsys, "query", "orders", "--query", "select 1")
    assert rc == 0 and len(json.loads(out)["rows"]) == 100 and "pw-secret" not in out + err
    assert run_cli(capsys, "query", "--query", "select 1")[0] == 5  # two connections: say which
    assert run_cli(capsys, "query", "ro", "--query", "delete from t")[0] == 4
    rc, out, _ = run_cli(capsys, "query", "orders", "--query", "delete from t")
    assert rc == 0 and json.loads(out)["rows_changed"] == 3
    assert run_cli(capsys, "query", "orders", "--query", "select nosuchcol")[0] == 6
    assert run_cli(capsys, "query", "nope", "--query", "select 1")[0] == 5
    rc, out, _ = run_cli(capsys, "schema", "orders", "--table", "order_items")
    assert rc == 0 and json.loads(out)["tables"][0]["columns"]
    dest = tmp_path / "all.csv"
    rc, out, _ = run_cli(capsys, "query", "orders", "--query", "select * from orders", "--out", str(dest))
    assert rc == 0 and json.loads(out)["rows"] == 2000 and len(dest.read_text().splitlines()) == 2001
    conftest.hermes().settings["alpha"]["export_rows"] = 10
    rc, out, _ = run_cli(capsys, "query", "orders", "--query", "select * from orders", "--out", str(dest),
                         "--format", "json")
    assert json.loads(out)["truncated"] and len(json.loads(dest.read_text())) == 10
    log = [json.loads(x) for x in (home / "plugin-data" / "sql" / "audit.log").read_text().splitlines()]
    assert log[-1]["action"] == "export" and log[-1]["by"] == {"profile": "alpha", "platform": "slack"}
    assert "pw-secret" not in json.dumps(log)
    rc, out, _ = run_cli(capsys, "status")
    assert rc == 0 and "login:" in out and "ok" in out and "pw-secret" not in out
    db.users = {}
    assert run_cli(capsys, "status")[0] == 1 and run_cli(capsys, "status", "--offline")[0] == 0
    use("nobody")
    with pytest.raises(SystemExit) as info:
        cli.handle(cli.build_parser().parse_args(["schema"]))
    assert info.value.code == 5


class Ctx(conftest.FakeHermes):
    def __init__(self, root):
        super().__init__(root)
        self.tools, self.skills, self.cli = {}, {}, {}

    def register_tool(self, **kw):
        self.tools[kw["name"]] = kw

    def register_skill(self, name, path, description=""):
        self.skills[name] = Path(path)

    def register_cli_command(self, **kw):
        self.cli[kw["name"]] = kw


def test_register_and_manifest(tmp_path):
    ctx = Ctx(tmp_path)
    hermes_sql.register(ctx)
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    assert manifest["name"] == "sql" and manifest["kind"] == "standalone"
    assert manifest["manifest_version"] == 2 and manifest["requires_hermes"].startswith(">=")
    assert sorted(manifest["provides_tools"]) == sorted(ctx.tools)
    assert manifest["config_schema"] == account.SETTINGS
    assert not any(spec["type"] == "secret" for spec in account.SETTINGS.values())  # passwords are references
    assert all(kw["toolset"] == "sql" and kw["schema"]["name"] == n for n, kw in ctx.tools.items())
    assert ctx.skills["sql"].is_file() and "sql" in ctx.cli
    assert (ROOT / "subagent-skills" / "sql" / "SKILL.md").read_text().startswith("---\nname: sql-data\n")
    from hermes_sql import ops
    project = (ROOT / "pyproject.toml").read_text()
    assert f'version = "{manifest["version"]}"' in project and ops.VERSION == manifest["version"]
    parser = argparse.ArgumentParser()
    ctx.cli["sql"]["setup_fn"](parser)
    assert parser.parse_args(["query", "orders", "--query", "select 1"]).sql_command == "query"


def test_handlers_record_the_session(db, clean_env):
    fake_hermes = conftest.hermes()
    ctx = Ctx(clean_env)
    hermes_sql.register(ctx)
    account.bind(fake_hermes)
    db.users = {"agent": "pw-secret-12345"}
    home = configure("ops", {"orders": connection()}, secrets={"SQL_ORDERS_PASSWORD": "pw-secret-12345"})
    out = json.loads(ctx.tools["sql_query"]["handler"]({"sql": "select 1"}, task_id="t", session_id="sess-42"))
    assert out["rows"]
    entry = json.loads((home / "plugin-data" / "sql" / "audit.log").read_text().splitlines()[-1])
    assert entry["by"] == {"profile": "ops", "session": "sess-42"} and entry["via"] == "tool"


def test_add_with_the_password_on_stdin(db, capsys, monkeypatch):
    db.users = {"agent_ro": "typed-secret-123"}
    use("new")
    saved = {}

    def save(name, value):
        saved[name] = value
        conftest.hermes().secrets.setdefault("new", {})[name] = value
        return True

    monkeypatch.setattr(cli, "_save_secret", save)
    monkeypatch.setattr("sys.stdin", io.StringIO("typed-secret-123\n"))
    rc = cli.run(["add", "Orders", "--engine", "postgres", "--host", "db.example.test", "--database", "shop",
                  "--user", "agent_ro", "--password-stdin", "--description", "Orders replica"])
    out = capsys.readouterr()
    assert rc == 0 and "typed-secret" not in out.out + out.err
    spec, = conftest.hermes().settings["new"]["connections"]
    assert spec == {"name": "orders", "engine": "postgres", "host": "db.example.test", "tls": "on", "port": 5432, "database": "shop",
                    "user": "agent_ro", "access": "full", "description": "Orders replica",
                    "password": "env:SQL_ORDERS_PASSWORD"}
    assert saved == {"SQL_ORDERS_PASSWORD": "typed-secret-123"}
    assert db.opened[-1][2:4] == ("agent_ro", "typed-secret-123")


@pytest.mark.parametrize("how", ["type", "passbolt"])
def test_add_by_answering_questions(db, capsys, monkeypatch, how):
    db.users = {"agent_ro": "typed-secret-123"}
    use("new")
    saved = {}

    def save(name, value):
        saved[name] = value
        conftest.hermes().secrets.setdefault("new", {})[name] = value
        return True

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(cli, "_save_secret", save)
    monkeypatch.setattr("sys.stdin", Terminal(""))
    # name, engine, host, tls (default), port (default), database, user, access (default), description, password
    answers = iter(["warehouse", "mariadb", "db.example.test", "", "", "shop", "agent_ro", "", "Sales copy", how]
                   + (["Warehouse (agent)"] if how == "passbolt" else []))
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "typed-secret-123")
    rc = cli.run(["add"] + (["--no-test"] if how == "passbolt" else []))
    out = capsys.readouterr()
    assert rc == 0 and "typed-secret" not in out.out + out.err
    spec, = conftest.hermes().settings["new"]["connections"]
    assert spec["name"] == "warehouse"
    assert (spec["engine"], spec["tls"], spec["port"], spec["access"]) == ("mariadb", "on", 3306, "full")
    if how == "type":
        assert spec["password"] == "env:SQL_WAREHOUSE_PASSWORD" and saved == {"SQL_WAREHOUSE_PASSWORD": "typed-secret-123"}
        assert db.opened[-1][:4] == ("mysql", "db.example.test", "agent_ro", "typed-secret-123")
    else:
        assert spec["password"] == "passbolt:Warehouse (agent)" and saved == {} and db.opened == []


def test_add_with_a_reference_then_remove(db, capsys, monkeypatch):
    use("new")
    monkeypatch.setattr(cli, "_save_secret", lambda name, value: pytest.fail("nothing to save"))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    rc = cli.run(["add", "wh", "--engine", "clickhouse", "--host", "ch.example.test", "--user", "agent",
                  "--password-from", "passbolt:Warehouse (agent)", "--access", "write", "--description", "Events",
                  "--no-test"])
    assert rc == 0
    spec, = conftest.hermes().settings["new"]["connections"]
    assert spec["name"] == "wh" and spec["description"] == "Events"
    assert spec["password"] == "passbolt:Warehouse (agent)" and spec["port"] == 8443 and spec["access"] == "write"
    # changing one: the others stay, and a key that is no longer wanted does not come back
    assert cli.run(["add", "orders", "--engine", "postgres", "--host", "h", "--database", "d", "--user", "u",
                    "--password-from", "env:SQL_ORDERS_PASSWORD", "--no-test"]) == 0
    assert cli.run(["add", "wh", "--password-from", "env:SQL_WH_PASSWORD", "--access", "read", "--no-test"]) == 0
    by = account.named(conftest.hermes().settings["new"]["connections"])
    assert sorted(by) == ["orders", "wh"] and by["wh"]["password"] == "env:SQL_WH_PASSWORD"
    assert by["wh"]["host"] == "ch.example.test" and by["wh"]["access"] == "read"
    assert cli.run(["remove", "orders"]) == 0
    assert cli.run(["add", "bad name", "--engine", "postgres", "--host", "h", "--database", "d", "--user", "u",
                    "--password-from", "env:SQL_X", "--no-test"]) == 2
    assert cli.run(["add", "lit", "--engine", "postgres", "--host", "h", "--database", "d", "--user", "u",
                    "--password-from", "hunter2", "--no-test"]) == 2
    assert cli.run(["remove", "WH"]) == 0 and conftest.hermes().settings["new"]["connections"] == []
    assert not tools.read_available()
    assert cli.run(["remove", "wh"]) == 2
    capsys.readouterr()


def test_install_subagent_skill(tmp_path):
    assert cli.cmd_install_subagent_skill([tmp_path / "skills"]) == 0
    assert (tmp_path / "skills" / "sql-data" / "SKILL.md").is_file()
    assert cli.cmd_install_subagent_skill([tmp_path / "skills"]) == 0
    other = tmp_path / "other" / "sql-data"
    other.mkdir(parents=True)
    (other / "SKILL.md").write_text("---\nname: sql-data\n---\nsomeone else's\n")
    assert cli.cmd_install_subagent_skill([tmp_path / "other"]) == 1
