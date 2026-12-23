# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""Generated tools ship switched off: listed and run only for requests that carry the explicit header.

Everything is offline: httpx.AsyncClient.send is replaced, nothing reaches the vendor.
"""
import asyncio

import httpx
import pytest
from starlette.testclient import TestClient

from bitwarden_mcp import __main__ as entry
from bitwarden_mcp.__main__ import _build_http_app
from bitwarden_mcp.server import create_mcp_server
from bitwarden_mcp.tools import explicit
from bitwarden_mcp.tools.generated_ops import OPS
from tests.conftest import gateway_settings
from tests.test_middleware import ORG, _data, _rpc, _session

OPEN = {explicit.HEADER: "1"}


def _served(cls):
    return [op["name"] for op in OPS if op["cls"] == cls]


@pytest.fixture
def rpc(monkeypatch):
    sent = []

    async def send(client, request, **kw):
        if request.url.path == "/connect/token":
            return httpx.Response(200, json={"access_token": "T", "expires_in": 3600}, request=request)
        sent.append(request)
        return httpx.Response(200, json={"data": []}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    settings = gateway_settings()
    with TestClient(_build_http_app(create_mcp_server(settings, check_grant=explicit.opened), settings)) as client:
        sid = _session(client, ORG)

        def call(method, params=None, headers=None):
            r = _rpc(client, ORG | (headers or {}), method, params, session=sid, id_=2)
            assert r.status_code == 200, r.text
            return _data(r)["result"]

        call.sent = sent
        yield call


def tools(result):
    return {t["name"]: t for t in result["tools"]}


def test_listed_only_with_the_header(rpc):
    plain = tools(rpc("tools/list"))
    opened = tools(rpc("tools/list", headers=OPEN))
    original = {t.name for t in asyncio.run(create_mcp_server(gateway_settings()).list_tools())}
    assert set(plain) == original  # without the header: exactly the tools there were before
    new = set(opened) - set(plain)
    assert new == {op["name"] for op in OPS} and new
    assert all(opened[n]["_meta"][explicit.MARK] is True for n in new)
    assert {n: opened[n] for n in plain} == plain
    assert set(tools(rpc("tools/list"))) == set(plain)


def test_a_new_tool_is_refused_without_the_header(rpc):
    op = next(o for o in OPS if o["cls"] == "read" and not any(p["req"] for p in o["params"]))
    refused = rpc("tools/call", {"name": op["name"], "arguments": {}})
    assert refused["isError"] and "Unknown tool" in refused["content"][0]["text"]
    assert not rpc.sent  # nothing went to the vendor


def test_a_new_tool_runs_with_the_header(rpc):
    op = next(o for o in OPS if o["cls"] == "read" and not any(p["req"] for p in o["params"]))
    result = rpc("tools/call", {"name": op["name"], "arguments": {}}, OPEN)
    assert not result.get("isError"), result
    assert len(rpc.sent) == 1


@pytest.mark.parametrize("cls", ["write", "high_risk", "restricted_read"])
def test_the_header_opens_every_class_and_nothing_else_is_needed(rpc, cls):
    names = _served(cls)
    assert names
    plain = tools(rpc("tools/list"))
    opened = tools(rpc("tools/list", headers=OPEN))
    assert set(names) <= set(opened) and not set(names) & set(plain)
    for name in names:
        assert "confirm" not in opened[name]["inputSchema"]["properties"]
        assert opened[name]["_meta"][explicit.MARK] is True
        assert rpc("tools/call", {"name": name, "arguments": {}}, {})["isError"]  # without the header: unknown tool
    assert not rpc.sent


def test_a_change_tool_runs_with_the_header_and_only_the_header(rpc):
    result = rpc("tools/call", {"name": "bitwarden_delete_public_groups_id", "arguments": {"id": "g1"}}, OPEN)
    assert not result.get("isError"), result
    assert [(r.method, r.url.path) for r in rpc.sent] == [("DELETE", "/public/groups/g1")]


def test_production_entry_passes_the_gate(monkeypatch):
    seen = {}

    def fake(settings, **k):
        seen.update(k)
        raise SystemExit

    monkeypatch.setattr(entry, "create_mcp_server", fake)
    with pytest.raises(SystemExit):
        entry.main()
    assert seen["check_grant"] is explicit.opened
