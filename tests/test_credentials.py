"""Credential providers. Passbolt is a stub `hermes` program here: the real one is never called."""
from __future__ import annotations

import json
import stat
import sys

import pytest
from conftest import configure, connection, hermes

from hermes_sql import credentials, tools
from hermes_sql.credentials import CredentialError, Lookup

RECORD = "0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
STUB = """#!{python}
import json, os, sys
log = {log!r}
calls = json.load(open(log)) if os.path.exists(log) else []
calls.append({{"argv": sys.argv[1:], "home": os.environ.get("HERMES_HOME"),
              "leaked": sorted(k for k in os.environ if k.startswith(("SQL_", "PASSBOLT_", "DECOY")))}})
json.dump(calls, open(log, "w"))
answers = json.load(open({answers!r}))
field = sys.argv[sys.argv.index("--field") + 1]
key = sys.argv[4] + "#" + field
if key not in answers:
    sys.stderr.write("no record named like that\\n")
    sys.exit(1)
value = answers[key]
if isinstance(value, list):  # successive answers
    value = value[min(len(calls) - 1, len(value) - 1)]
print(value)
"""


@pytest.fixture
def passbolt(tmp_path, monkeypatch):
    log, answers, stub = tmp_path / "calls.json", tmp_path / "answers.json", tmp_path / "hermes"
    stub.write_text(STUB.format(python=sys.executable, log=str(log), answers=str(answers)))
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HERMES_SQL_HERMES_BIN", str(stub))
    monkeypatch.setenv("DECOY_TOKEN", "must-not-reach-the-child")
    monkeypatch.setenv("SQL_OTHER_PASSWORD", "must-not-reach-the-child")

    class Stub:
        def set(self, **values):
            answers.write_text(json.dumps(values))

        def calls(self):
            return json.loads(log.read_text()) if log.exists() else []

    out = Stub()
    out.set()
    return out


def test_env_provider_reads_only_this_profile_and_only_sql_names():
    ctx = Lookup("p", {"SQL_ORDERS_PASSWORD": "s3cret-value"}.get)
    assert credentials.fetch("env:SQL_ORDERS_PASSWORD", ctx) == "s3cret-value"
    for ref in ("env:SQL_MISSING", "env:ORDERS_PASSWORD", "env:PATH", "env:sql_orders", "env:"):
        with pytest.raises(CredentialError):
            credentials.fetch(ref, ctx)
    with pytest.raises(CredentialError):
        credentials.fetch("vault:x", ctx)
    assert credentials.is_reference("passbolt:x") and not credentials.is_reference("agent_ro")
    assert not credentials.is_reference("file:/etc/x")


def test_passbolt_password_and_username(db, passbolt):
    passbolt.set(**{f"{RECORD}#password": "vault-secret-123", "Orders DB#username": "agent_from_vault"})
    db.users = {"agent_from_vault": "vault-secret-123"}
    home = configure("vesta", {"orders": connection(user="passbolt:Orders DB#username",
                                                    password=f"passbolt:{RECORD}")})
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert out["rows"] and "vault-secret" not in json.dumps(out)
    calls = passbolt.calls()
    assert [c["argv"] for c in calls] == [
        ["passbolt", "get", "--name", "Orders DB", "--field", "username"],
        ["passbolt", "get", "--id", RECORD, "--field", "password"]]
    assert all(c["home"] == str(home) and c["leaked"] == [] for c in calls)
    tools.sql_query({"sql": "select 2"})
    assert len(passbolt.calls()) == 2  # kept in memory for a few minutes
    status = json.loads(tools.sql_status({}))
    assert status["connections"][0]["password"] == f"passbolt:{RECORD}"


def test_each_profile_asks_passbolt_as_itself(db, passbolt):
    passbolt.set(**{"DB#password": "vault-secret-123"})
    db.users = {"agent": "vault-secret-123"}
    homes = [configure(name, {"orders": connection(password="passbolt:DB")}) for name in ("echo", "sweep")]
    for name in ("echo", "sweep"):
        hermes().active = name
        assert json.loads(tools.sql_query({"sql": "select 1"}))["rows"]
    assert [c["home"] for c in passbolt.calls()] == [str(h) for h in homes]  # no sharing between profiles


def test_a_rotated_password_is_fetched_again(db, passbolt):
    passbolt.set(**{"DB#password": ["old-secret-123", "new-secret-456"]})
    db.users = {"agent": "old-secret-123"}
    configure("p", {"orders": connection(password="passbolt:DB")})
    assert json.loads(tools.sql_query({"sql": "select 1"}))["rows"]
    db.users = {"agent": "new-secret-456"}  # rotated in the database and in Passbolt
    assert json.loads(tools.sql_query({"sql": "select 1"}))["rows"]
    assert len(passbolt.calls()) == 2 and [o[3] for o in db.opened] == ["old-secret-123"] * 2 + ["new-secret-456"]
    db.users = {"agent": "something-else-9"}
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert out["kind"] == "auth" and "secret" not in out["error"] and len(passbolt.calls()) == 3


def test_passbolt_failures_are_safe_to_show(db, passbolt, monkeypatch):
    configure("p", {"orders": connection(password="passbolt:Unknown")})
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert out["kind"] == "credential" and "no record named like that" in out["error"] and "'p'" in out["error"]
    configure("p", {"orders": connection(password="passbolt:DB#totp")})
    assert "not supported" in json.loads(tools.sql_query({"sql": "select 1"}))["error"]
    monkeypatch.setenv("HERMES_SQL_HERMES_BIN", "/nonexistent/hermes")
    configure("p", {"orders": connection(password="passbolt:DB")})
    out = json.loads(tools.sql_query({"sql": "select 1"}))
    assert out["kind"] == "credential" and "could not run" in out["error"] and db.opened == []


def test_an_env_password_is_not_retried(db):
    db.users = {"agent": "right-secret-1"}
    configure("p", {"orders": connection()}, secrets={"SQL_ORDERS_PASSWORD": "wrong-secret-1"})
    assert json.loads(tools.sql_query({"sql": "select 1"}))["kind"] == "auth" and len(db.opened) == 1
