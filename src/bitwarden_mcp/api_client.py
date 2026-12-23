import os
from typing import Any

import httpx

DEFAULT_API_URL = "https://api.bitwarden.com"
DEFAULT_IDENTITY_URL = "https://identity.bitwarden.com"

# OAuth2 client_credentials scope for organization management via the Public API.
# https://bitwarden.com/help/public-api/
TOKEN_SCOPE = "api.organization"

# Bitwarden's servers reject identity requests that carry no `Bitwarden-Client-Version`
# header (400 version_header_missing) or one below their minimum supported client version
# (400 invalid_client_version). The minimum moves up over time, so the value is
# overridable via BITWARDEN_CLIENT_VERSION without a code change.
CLIENT_VERSION_HEADER = "Bitwarden-Client-Version"
DEFAULT_CLIENT_VERSION = "2026.12.0"


def client_headers() -> dict[str, str]:
    """Headers every request to Bitwarden (identity and API) must carry."""
    version = os.environ.get("BITWARDEN_CLIENT_VERSION", "").strip() or DEFAULT_CLIENT_VERSION
    return {CLIENT_VERSION_HEADER: version}


UNKNOWN_OUTCOME = (
    "Result unknown: the change may already have been carried out. "
    "Check in Bitwarden first; do not run it again before that."
)
NOT_CARRIED_OUT = (
    "Not carried out: Bitwarden is rate limiting (HTTP 429). Nothing was changed. "
    "Wait a moment, then it can be sent again."
)


class BitwardenError(Exception):
    """`unknown` marks a change whose outcome is not known; `not_sent` one that never left (token step)."""

    def __init__(self, status_code: int, message: str, *, unknown: bool = False, not_sent: bool = False):
        self.status_code = status_code
        self.unknown = unknown
        self.not_sent = not_sent
        # the generated tools read this: a refusal is worded with the vendor's reason, anything else as unknown
        self.refused = not unknown and (not_sent or 400 <= status_code < 500)
        super().__init__(f"Bitwarden API error {status_code}: {message}")


def require_id(result: Any) -> None:
    """A create answers with the new record; an answer without its id says nothing about the outcome."""
    if not (isinstance(result, dict) and result.get("id")):
        raise BitwardenError(200, "The answer did not carry the id of the record.", unknown=True)


def change_error_text(e: "BitwardenError") -> str:
    """Error text for a hand-written change tool: says whether the change may have happened."""
    if e.status_code == 429:
        return f"Error: {NOT_CARRIED_OUT} (retryable: true)"
    if e.not_sent or (e.refused and not e.unknown):
        return f"Error: {e}"
    return f"Error: {UNKNOWN_OUTCOME} (retryable: false) [{e}]"


class BitwardenClient:
    """Async httpx client wrapping the Bitwarden Public API.

    Per request, exchanges client_id/client_secret for a short-lived OAuth2
    access_token (~1h TTL) and uses it immediately — the token is never cached
    or reused across requests, in line with the "no persisted credentials"
    requirement. This adds one extra Identity round trip per call, which is
    acceptable given member/group management is not a high-frequency operation.

    Every request is sent once; redirects are not followed. A change whose answer
    is a network failure, a 3xx, a 5xx or a body that is not JSON is reported as
    outcome unknown (BitwardenError.unknown).
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        api_url: str = DEFAULT_API_URL,
        identity_url: str = DEFAULT_IDENTITY_URL,
    ):
        self._client_id = client_id
        self._client_secret = client_secret
        self._api_url = api_url.rstrip("/")
        self._identity_url = identity_url.rstrip("/")

    async def _fetch_access_token(self) -> str:
        try:
            async with httpx.AsyncClient(headers=client_headers()) as client:
                resp = await client.post(
                    f"{self._identity_url}/connect/token",
                    data={
                        "grant_type": "client_credentials",
                        "scope": TOKEN_SCOPE,
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
        except httpx.HTTPError:
            raise BitwardenError(0, "Could not reach the Bitwarden identity service. Nothing was sent.", not_sent=True) from None
        if resp.status_code >= 400:
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            raise BitwardenError(resp.status_code, f"Token exchange failed: {detail}", not_sent=True)
        try:
            return resp.json()["access_token"]
        except Exception:
            raise BitwardenError(resp.status_code, "Token exchange returned no access token. Nothing was sent.", not_sent=True) from None

    async def _headers(self) -> dict[str, str]:
        token = await self._fetch_access_token()
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    def _clean_params(self, params: dict | None) -> dict:
        if not params:
            return {}
        return {k: v for k, v in params.items() if v is not None}

    async def _request(self, method: str, path: str, *, body: Any = None, params: dict | None = None,
                       content_type: str | None = None) -> Any:
        change = method != "GET"
        headers = await self._headers()
        if content_type:
            headers["Content-Type"] = content_type
        kwargs: dict[str, Any] = {"params": self._clean_params(params)}
        if body is not None or method in ("POST", "PUT"):
            kwargs["json"] = body
        try:
            async with httpx.AsyncClient(headers=client_headers(), follow_redirects=False) as client:
                resp = await client.request(method, f"{self._api_url}{path}", headers=headers, **kwargs)
        except httpx.HTTPError:
            raise BitwardenError(
                0, "Network error calling the Bitwarden API.", unknown=change
            ) from None
        if resp.status_code >= 400:
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            raise BitwardenError(resp.status_code, str(detail), unknown=change and (resp.status_code >= 500 or resp.status_code == 408))
        if resp.status_code >= 300:
            raise BitwardenError(resp.status_code, "Unexpected redirect; it was not followed.", unknown=change)
        if change:
            if resp.status_code == 204:
                return {"no_content": True}  # a real 204: the change was carried out
            if not resp.content:
                # 200/201/202 without a body confirms nothing: the outcome is unknown
                raise BitwardenError(resp.status_code, "The answer had no body.", unknown=True)
        elif resp.status_code == 204 or not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            raise BitwardenError(resp.status_code, "The answer was not JSON.", unknown=change) from None

    async def get(self, path: str, params: dict | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def post(self, path: str, body: Any = None, params: dict | None = None, content_type: str | None = None) -> Any:
        return await self._request("POST", path, body=body, params=params, content_type=content_type)

    async def put(self, path: str, body: Any = None, params: dict | None = None, content_type: str | None = None) -> Any:
        return await self._request("PUT", path, body=body, params=params, content_type=content_type)

    async def delete(self, path: str, params: dict | None = None) -> Any:
        return await self._request("DELETE", path, params=params)


class GeneratedClient:
    """Adapter for spec-generated tools (tools/generated.py): one generic request.

    Reuses BitwardenClient (per-request token exchange, Bitwarden-Client-Version header,
    BitwardenError on HTTP >= 400). No retries are added: every method is sent exactly once,
    so a write can never run twice.
    """

    def __init__(self, client: "BitwardenClient") -> None:
        self._client = client

    async def request(self, method: str, path: str, *, params=None, json_body=None, headers=None, **_unused: Any) -> Any:
        if not path.startswith("/"):
            raise BitwardenError(400, "Invalid path")
        method = method.upper()
        ctype = None  # bodies are always plain JSON; the spec's json-patch media type is not what the API expects
        if method == "GET":
            return await self._client.get(path, params)
        if method == "POST":
            return await self._client.post(path, json_body, params, ctype)
        if method == "PUT":
            return await self._client.put(path, json_body, params, ctype)
        if method == "DELETE":
            return await self._client.delete(path, params)
        raise BitwardenError(405, f"Unsupported method {method}")
