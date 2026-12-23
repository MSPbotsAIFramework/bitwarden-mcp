"""An empty 200/201/202 answer to a write is 'result unknown'; only a real 204 is success. Offline (httpx.MockTransport)."""
import httpx
import pytest

from bitwarden_mcp import api_client
from bitwarden_mcp.api_client import BitwardenClient, BitwardenError, GeneratedClient, change_error_text


def _client(monkeypatch, status, body=b""):
    real = httpx.AsyncClient

    def handler(req):
        if "identity" in req.url.host or req.url.path.endswith("/connect/token"):
            return httpx.Response(200, json={"access_token": "t"})
        return httpx.Response(status, content=body)

    monkeypatch.setattr(api_client.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    c = BitwardenClient("id", "secret")
    return c, GeneratedClient(c)


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
@pytest.mark.parametrize("status", [200, 201, 202])
async def test_empty_2xx_write_is_unknown(monkeypatch, method, status):
    _, g = _client(monkeypatch, status)
    with pytest.raises(BitwardenError) as ei:
        await g.request(method, "/public/x", json_body={})
    e = ei.value
    assert e.unknown and not e.refused
    text = change_error_text(e)
    assert "Result unknown" in text and "retryable: false" in text


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
async def test_204_write_is_ok(monkeypatch, method):
    _, g = _client(monkeypatch, 204)
    assert await g.request(method, "/public/x", json_body={}) == {"no_content": True}


async def test_empty_read_unchanged(monkeypatch):
    _, g = _client(monkeypatch, 200)
    assert await g.request("GET", "/public/x") is None
