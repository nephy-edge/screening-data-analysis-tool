"""SNOWFLAKE_PROXY_URL routes the Snowflake session, and only it, via the egress proxy.

On ECS Express, Snowflake's network policy admits only the proxy's static IP,
so a session that ignores the variable cannot reach the warehouse at all.
"""

import pytest
import requests
import warehouse

PROXY = "http://snowflake-egress:secret@203.0.113.10:3128"


class _Captured(Exception):
    pass


def _session_used(monkeypatch):
    """Run _exec_once up to its first POST and return the session it used."""
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "acct")
    monkeypatch.setenv("SNOWFLAKE_PAT", "pat")
    seen = {}

    def fake_post(self, *args, **kwargs):
        seen["session"] = self
        raise _Captured

    monkeypatch.setattr(requests.Session, "post", fake_post)
    with pytest.raises(_Captured):
        warehouse._exec_once("SELECT 1")
    return seen["session"]


def test_proxy_applied_when_set(monkeypatch):
    monkeypatch.setenv("SNOWFLAKE_PROXY_URL", PROXY)
    # An unrelated HTTPS_PROXY must not win over the Snowflake proxy.
    monkeypatch.setenv("HTTPS_PROXY", "http://corp-proxy:8080")
    session = _session_used(monkeypatch)
    assert session.proxies == {"https": PROXY}
    assert session.trust_env is False
    resolved = session.merge_environment_settings(
        "https://acct.snowflakecomputing.com/api/v2/statements", {}, None, None, None
    )
    assert resolved["proxies"]["https"] == PROXY


def test_direct_when_unset(monkeypatch):
    monkeypatch.delenv("SNOWFLAKE_PROXY_URL", raising=False)
    session = _session_used(monkeypatch)
    assert session.proxies == {}
    assert session.trust_env is True
