"""The plugin reads a profile's OWN secrets, never the process environment."""
from __future__ import annotations

import sys
import types
from pathlib import Path

from hermes_sql import account

ENV = "SQL_ORDERS_PASSWORD"
DECOY = "decoy-value-of-another-account"


def _real(monkeypatch, scope, built, multiplex=False, override=None):
    """The real ``account.get_secret`` (the autouse fixture replaces it) against a stand-in Hermes,
    with another account's value sitting in the process environment."""
    monkeypatch.undo()  # also restores the real account.profile_home
    account._OWN_SCOPES.clear()
    monkeypatch.setenv(ENV, DECOY)
    agent = types.ModuleType("agent")
    ss = types.ModuleType("agent.secret_scope")
    ss.current_secret_scope = lambda: scope
    ss.is_multiplex_active = lambda: multiplex
    ss.build_profile_secret_scope = lambda home: built.setdefault(str(home), {ENV: f"built-{home}"})
    agent.secret_scope = ss
    hc = types.ModuleType("hermes_constants")
    hc.get_hermes_home = lambda: Path("/profiles/echo")
    hc.get_hermes_home_override = lambda: override
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", ss)
    monkeypatch.setitem(sys.modules, "hermes_constants", hc)
    return account.get_secret


def test_secret_comes_from_the_installed_scope_never_the_environment(monkeypatch):
    get = _real(monkeypatch, {"OTHER": "x"}, {})
    assert get(ENV) is None  # in os.environ (the decoy), not in the scope
    get = _real(monkeypatch, {ENV: "scoped"}, {})
    assert get(ENV) == "scoped"


def test_without_a_scope_the_profile_own_secrets_are_built(monkeypatch):
    built = {}
    get = _real(monkeypatch, None, built)
    assert get(ENV) == "built-/profiles/echo" and list(built) == ["/profiles/echo"]
    assert get("SOMETHING_ELSE") is None


def test_unscoped_call_on_a_multiplexed_gateway_gets_nothing(monkeypatch):
    """With several profiles in one process, an unscoped call must not get the default profile's secret."""
    built = {}
    get = _real(monkeypatch, None, built, multiplex=True)
    assert get(ENV) is None and built == {}
    get = _real(monkeypatch, None, built, multiplex=True, override="/profiles/beta")
    assert get(ENV) == "built-/profiles/beta"


def test_a_failing_hermes_gives_no_secret(monkeypatch):
    get = _real(monkeypatch, None, {})
    sys.modules["agent.secret_scope"].build_profile_secret_scope = lambda home: 1 / 0
    assert get(ENV) is None


def _launch(monkeypatch, scope, built, stamped, process_home="/profiles/echo", override=None):
    get = _real(monkeypatch, scope, built, multiplex=True, override=override)
    sys.modules["agent.secret_scope"].current_secret_scope_home = lambda: stamped
    sys.modules["hermes_constants"].get_process_hermes_home = lambda: Path(process_home)
    return get


def test_launch_profile_scope_is_not_trusted_for_secrets(monkeypatch):
    """On a gateway serving several profiles Hermes binds the launch profile a scope that also holds the
    launch environment. The profile's own files are read instead, so the environment is never used."""
    built = {}
    get = _launch(monkeypatch, {ENV: DECOY}, built, stamped=None, override="/profiles/echo")
    assert get(ENV) == "built-/profiles/echo"
    built = {"/profiles/echo": {}}
    get = _launch(monkeypatch, {ENV: DECOY}, built, stamped="/profiles/echo", override="/profiles/echo")
    assert get(ENV) is None


def test_a_routed_profile_scope_is_the_answer(monkeypatch):
    built = {}
    get = _launch(monkeypatch, {ENV: "routed"}, built, stamped="/profiles/beta", override="/profiles/beta")
    assert get(ENV) == "routed" and built == {}


def test_own_scope_is_built_once_per_profile(monkeypatch):
    calls = []
    get = _real(monkeypatch, None, {})
    sys.modules["agent.secret_scope"].build_profile_secret_scope = lambda home: calls.append(home) or {ENV: "own"}
    assert get(ENV) == "own" and get(ENV) == "own" and len(calls) == 1
