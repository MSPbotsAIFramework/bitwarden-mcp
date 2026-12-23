"""Changes are sent once and their outcome is reported as it is known (new generated tools and the hand-written ones)."""
import asyncio
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from bitwarden_mcp import send_client
from bitwarden_mcp.api_client import BitwardenClient, GeneratedClient
from bitwarden_mcp.tools import generated, groups, members

SECRET = "sekret-client-secret"


@pytest.fixture
def net(monkeypatch):
    state = {"sent": [], "answer": lambda r: httpx.Response(200, json={"id": "x"}, request=r)}

    async def send(client, request, **kw):
        if request.url.path == "/connect/token":
            return httpx.Response(200, json={"access_token": "T"}, request=request)
        state["sent"].append(request)
        ans = state["answer"]
        if isinstance(ans, Exception):
            raise ans
        return ans(request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return state


def _client():
    return BitwardenClient("cid", SECRET)


def _app():
    app = FastMCP("t")
    generated.register(app, lambda: GeneratedClient(_client()), check_grant=lambda n: True, shape=generated._hook("shape"))
    members.register(app, _client)
    groups.register(app, _client)
    return app


async def call(name, args):
    res = await _app().call_tool(name, args)
    content = res[0] if isinstance(res, tuple) else res
    return "\n".join(c.text for c in content)


NEW = ("bitwarden_delete_public_groups_id", {"id": "g1"})
OLD = ("bitwarden_remove_member", {"member_id": "m1"})
PUT = ("bitwarden_put_public_groups_id", {"id": "g1", "body": {"name": "n", "accessAll": False}})
CREATE = ("bitwarden_post_public_groups", {"body": {"name": "n", "accessAll": False}})


def unknown_cases():
    return [
        ("500", lambda r: httpx.Response(500, json={"m": "x"}, request=r)),
        ("502 html", lambda r: httpx.Response(502, text="<html>", request=r)),
        ("redirect", lambda r: httpx.Response(302, headers={"location": "http://evil/"}, request=r)),
        ("not json", lambda r: httpx.Response(200, text="<html>ok</html>", request=r)),
        ("timeout", httpx.ReadTimeout("t")),
        ("disconnect", httpx.RemoteProtocolError("closed")),
    ]


@pytest.mark.parametrize("label,answer", unknown_cases(), ids=[c[0] for c in unknown_cases()])
@pytest.mark.parametrize("name,args", [NEW, PUT, CREATE])
def test_generated_unknown(net, label, answer, name, args):
    net["answer"] = answer
    out = json.loads(asyncio.run(call(name, args)))
    assert out["error"]["retryable"] is False
    assert "may already have been carried out" in out["error"]["message"]
    assert len(net["sent"]) == 1  # sent once, redirect not followed


@pytest.mark.parametrize("label,answer", unknown_cases(), ids=[c[0] for c in unknown_cases()])
def test_hand_written_unknown(net, label, answer):
    net["answer"] = answer
    out = asyncio.run(call(*OLD))
    assert "may already have been carried out" in out and "retryable: false" in out
    assert len(net["sent"]) == 1


def test_empty_answer_without_id_is_unknown_for_create(net):
    net["answer"] = lambda r: httpx.Response(200, content=b"", request=r)
    out = json.loads(asyncio.run(call(*CREATE)))
    assert out["error"]["retryable"] is False and "may already" in out["error"]["message"]


def test_empty_200_is_unknown_for_delete(net):
    net["answer"] = lambda r: httpx.Response(200, content=b"", request=r)
    out = json.loads(asyncio.run(call(*NEW)))
    assert out["error"]["retryable"] is False and "Result unknown" in out["error"]["message"]
    old = asyncio.run(call(*OLD))
    assert "Result unknown" in old and "retryable: false" in old


def test_204_is_success_for_delete(net):
    net["answer"] = lambda r: httpx.Response(204, request=r)
    assert json.loads(asyncio.run(call(*NEW))) == {"ok": True}
    assert "removed" in asyncio.run(call(*OLD))


def test_429_not_carried_out_and_retryable(net):
    net["answer"] = lambda r: httpx.Response(429, json={"m": "slow"}, request=r)
    out = json.loads(asyncio.run(call(*NEW)))
    assert out["error"]["retryable"] is True and "Not carried out" in out["error"]["message"]
    old = asyncio.run(call(*OLD))
    assert "Not carried out" in old and "retryable: true" in old
    assert len(net["sent"]) == 2


def test_4xx_gives_vendor_reason(net):
    net["answer"] = lambda r: httpx.Response(400, json={"message": "Name is required"}, request=r)
    out = json.loads(asyncio.run(call(*PUT)))
    assert "Name is required" in out["error"]["message"] and out["error"]["retryable"] is False
    assert "may already" not in out["error"]["message"]
    assert "Name is required" in asyncio.run(call(*OLD))


def test_body_is_plain_json(net):
    asyncio.run(call(*PUT))
    r = net["sent"][0]
    assert r.headers["content-type"] == "application/json" and json.loads(r.content) == PUT[1]["body"]


def test_identity_failure_means_nothing_sent(monkeypatch):
    async def send(client, request, **kw):
        raise httpx.ConnectError("down", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    out = json.loads(asyncio.run(call(*NEW)))
    assert "Nothing was sent" in out["error"]["message"] and out["error"]["retryable"] is False
    assert "Nothing was sent" in asyncio.run(call(*OLD))


def test_client_secret_not_in_errors(net):
    net["answer"] = lambda r: httpx.Response(500, text="boom", request=r)
    assert SECRET not in asyncio.run(call(*NEW)) + asyncio.run(call(*OLD))


def test_events_keep_their_continuation_token(net):
    net["answer"] = lambda r: httpx.Response(200, json={"data": [{"type": 1000, "itemId": "i"}], "continuationToken": "tok123"}, request=r)
    out = json.loads(asyncio.run(call("bitwarden_get_public_events", {})))
    assert out["next_page"]["continuation_token"] == "tok123"
    net["answer"] = lambda r: httpx.Response(200, json={"data": [{"type": 1000}] * 60, "continuationToken": "tok123"}, request=r)
    out = json.loads(asyncio.run(call("bitwarden_get_public_events", {})))
    assert "tok123" not in json.dumps(out) and "narrow" in json.dumps(out)


def test_no_tool_returns_plaintext_secrets():
    assert not generated.SECRET_TOOLS and not generated.NEVER_SERVED


def test_send_unknown_after_create_step():
    err = send_client.SendError("bitwarden_error", message="x", **send_client.UNKNOWN_FIELDS)
    assert err.payload["retryable"] is False and "may already have been created" in err.payload["outcome"]


@pytest.mark.parametrize("answer", [b"", b"{}", b'{"name":"x"}'])
@pytest.mark.parametrize("name,args", [("bitwarden_invite_member", {"email": "a@b.co", "type": 2}),
                                       ("bitwarden_create_group", {"name": "g"})])
def test_old_create_tools_need_an_id(net, answer, name, args):
    net["answer"] = lambda r: httpx.Response(200, content=answer, request=r)
    out = asyncio.run(call(name, args))
    assert "may already have been carried out" in out and "retryable: false" in out


HAND_WRITTEN_ACK = [
    (("bitwarden_remove_member", {"member_id": "m1"}), "Member m1 removed from the organization."),
    (("bitwarden_reinvite_member", {"member_id": "m1"}), "Reinvite sent to member m1."),
    (("bitwarden_update_member_groups", {"member_id": "m1", "group_ids": ["g1"]}), "Member m1 is now in groups: ['g1']"),
]


@pytest.mark.parametrize("req,text", HAND_WRITTEN_ACK)
def test_hand_written_204_keeps_old_text_without_leaking_no_content(net, req, text):
    net["answer"] = lambda r: httpx.Response(204, request=r)
    out = asyncio.run(call(*req))
    assert out == text and "no_content" not in out


@pytest.mark.parametrize("req,text", HAND_WRITTEN_ACK)
def test_hand_written_empty_200_is_unknown(net, req, text):
    net["answer"] = lambda r: httpx.Response(200, content=b"", request=r)
    out = asyncio.run(call(*req))
    assert "Result unknown" in out and "retryable: false" in out


@pytest.mark.parametrize("req", [
    ("bitwarden_invite_member", {"email": "a@b.c"}),
    ("bitwarden_create_group", {"name": "n"}),
])
def test_hand_written_create_on_204_is_unknown_not_leaked(net, req):
    net["answer"] = lambda r: httpx.Response(204, request=r)
    out = asyncio.run(call(*req))
    assert "Result unknown" in out and "no_content" not in out
