"""Stateless Bitwarden Send client (PRD-22483).

Per call: log in with a *user* API key, unlock the account key with the master password
in memory, build the end-to-end encrypted text Send and POST it. Nothing is cached or
logged; error text is built from the HTTP status and Bitwarden's `message` field only.
"""

import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from . import send_crypto as sc
from .api_client import DEFAULT_API_URL, DEFAULT_IDENTITY_URL, client_headers

USER_TOKEN_SCOPE = "api"
DEVICE_TYPE_SDK = "21"
DEVICE_NAMESPACE = uuid.UUID("6f1a6c1e-4d57-4c5c-9f67-2f3a5b3c9d10")
TIMEOUT = httpx.Timeout(30.0)
DELETION_DAYS = 30


class SendError(Exception):
    """Structured, secret-free failure. `payload` is returned to the agent as JSON."""

    def __init__(self, error: str, **fields: Any):
        self.payload = {"error": error, **fields}
        super().__init__(error)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pick(data: dict, *names: str) -> Any:
    for name in names:
        if name in data:
            return data[name]
    return None


def _bitwarden_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        msg = _pick(body, "message", "Message", "error_description")
        if isinstance(msg, str) and msg:
            return msg
    except Exception:
        pass
    return f"HTTP {resp.status_code}"


def _identity_message(resp: httpx.Response) -> str:
    """Login failure text from Bitwarden's own error codes (never echoes credentials).

    Identity answers e.g. {"error": "invalid_client"} for a bad API key, or
    version_header_missing / invalid_client_version when the client version is not accepted,
    so the cause is visible instead of always reading as a rejected key.
    """
    parts: list[str] = []
    try:
        body = resp.json()
        if isinstance(body, dict):
            for key in ("error", "error_description", "ErrorModel", "message", "Message"):
                val = body.get(key)
                if isinstance(val, dict):
                    val = _pick(val, "Message", "message")
                if isinstance(val, str) and val and val not in parts:
                    parts.append(val)
    except Exception:
        pass
    detail = ": " + "; ".join(parts) if parts else ""
    return f"Bitwarden login failed (HTTP {resp.status_code}){detail}"


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def _same(a: Any, b: Any) -> bool:
    return (None if a is None else int(a)) == (None if b is None else int(b))


def _master_password_unlock(token: dict) -> dict | None:
    """`UserDecryptionOptions.MasterPasswordUnlock` from the token response, flattened."""
    options = _pick(token, "UserDecryptionOptions", "userDecryptionOptions")
    if not isinstance(options, dict):
        return None
    mpu = _pick(options, "MasterPasswordUnlock", "masterPasswordUnlock")
    if not isinstance(mpu, dict):
        return None
    kdf = _pick(mpu, "Kdf", "kdf")
    if not isinstance(kdf, dict):
        return None
    return {
        "key": _pick(mpu, "MasterKeyEncryptedUserKey", "masterKeyEncryptedUserKey"),
        "salt": _pick(mpu, "Salt", "salt"),
        "kdf": _pick(kdf, "KdfType", "kdfType"),
        "iterations": _pick(kdf, "Iterations", "iterations"),
        "memory": _pick(kdf, "Memory", "memory"),
        "parallelism": _pick(kdf, "Parallelism", "parallelism"),
    }


def _unlock_message(exc: Exception) -> str:
    reason = getattr(exc, "reason", "")
    if reason in ("mac_mismatch", "bad_padding"):
        return "The master password could not unlock the account key"
    if reason.startswith(("unsupported_key_type", "unsupported_key_length")):
        return "The account key uses a format this connector does not support yet"
    return "The account key could not be unlocked"


@dataclass(frozen=True)
class SendCredentials:
    client_id: str
    client_secret: str
    master_password: str
    api_url: str = DEFAULT_API_URL
    identity_url: str = DEFAULT_IDENTITY_URL


class BitwardenSendClient:
    def __init__(self, creds: SendCredentials):
        self._c = creds
        self._api = creds.api_url.rstrip("/")
        self._identity = creds.identity_url.rstrip("/")

    async def create_text_send(
        self,
        secret: str,
        name: str,
        expiration_hours: int,
        max_access_count: int,
        hide_text: bool,
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, headers=client_headers()) as http:
                token = await self._login(http)
                user_key = await self._unlock(http, token)
                body, seed = self._build_send(
                    user_key, secret, name, expiration_hours, max_access_count, hide_text
                )
                resp = await http.post(
                    f"{self._api}/sends",
                    json=body,
                    headers={"Authorization": f"Bearer {token['access_token']}"},
                )
        except httpx.TimeoutException:
            raise SendError("bitwarden_error", status=None, message="timeout") from None
        except httpx.HTTPError:
            raise SendError("bitwarden_error", status=None, message="network error") from None
        if resp.status_code >= 400:
            raise SendError(
                "bitwarden_error", status=resp.status_code, message=_bitwarden_message(resp)
            )
        sent = resp.json()
        access_id = _pick(sent, "accessId", "AccessId")
        return {
            "send_id": _pick(sent, "id", "Id"),
            "access_id": access_id,
            "link": sc.send_link(self._c.api_url, access_id, seed),
            "expiration_date": body["expirationDate"],
            "deletion_date": body["deletionDate"],
            "max_access_count": max_access_count,
            "name": name,
        }

    async def _login(self, http: httpx.AsyncClient) -> dict:
        device_id = uuid.uuid5(DEVICE_NAMESPACE, self._c.client_id)
        resp = await http.post(
            f"{self._identity}/connect/token",
            data={
                "grant_type": "client_credentials",
                "scope": USER_TOKEN_SCOPE,
                "client_id": self._c.client_id,
                "client_secret": self._c.client_secret,
                "deviceType": DEVICE_TYPE_SDK,
                "deviceIdentifier": str(device_id),
                "deviceName": "mspbots-bitwarden-mcp",
            },
        )
        if resp.status_code >= 400:
            raise SendError(
                "authentication_failed",
                status=resp.status_code,
                message=_identity_message(resp),
            )
        return resp.json()

    async def _unlock(self, http: httpx.AsyncClient, token: dict) -> bytes:
        """Derive the master key and decrypt the user key.

        Prefers `UserDecryptionOptions.MasterPasswordUnlock` (KDF, salt and wrapped user key, what
        current Bitwarden clients read) and falls back to the deprecated top-level `Key` / `Kdf*`
        fields with the profile email as salt. On failure the error carries secret-free
        diagnostics (which step failed, the KDF parameters used, whether the sources agree).
        """
        top = {
            "key": _pick(token, "Key", "key"),
            "kdf": _pick(token, "Kdf", "kdf"),
            "iterations": _pick(token, "KdfIterations", "kdfIterations"),
            "memory": _pick(token, "KdfMemory", "kdfMemory"),
            "parallelism": _pick(token, "KdfParallelism", "kdfParallelism"),
        }
        mpu = _master_password_unlock(token)
        src = mpu or top
        if not src["key"]:
            raise SendError(
                "unsupported_account",
                message="Account has no master password (SSO / Key Connector)",
            )
        if src["kdf"] is None or not src["iterations"]:
            raise SendError("unsupported_account", message="Account KDF settings were not returned")
        email = await self._email(http, token["access_token"])
        salt = (mpu or {}).get("salt") or email
        kdf_used = {k: src[k] for k in ("kdf", "iterations", "memory", "parallelism")}
        try:
            master_key = sc.derive_master_key(
                self._c.master_password,
                salt,
                int(src["kdf"]),
                int(src["iterations"]),
                src["memory"],
                src["parallelism"],
            )
            return sc.unlock_user_key(src["key"], master_key)
        except (sc.UnlockError, ValueError) as exc:
            raise SendError(
                "unlock_failed",
                message=_unlock_message(exc),
                reason=getattr(exc, "reason", "invalid_kdf_parameters"),
                key_type=sc.enc_string_type(src["key"]),
                kdf=kdf_used,
                kdf_source="master_password_unlock" if mpu else "token",
                salt_matches_profile_email=(
                    None if not mpu else _norm(mpu.get("salt")) == _norm(email)
                ),
                kdf_matches_top_level=(
                    None if not mpu else all(_same(kdf_used[k], top[k]) for k in kdf_used)
                ),
                key_matches_top_level=None if not mpu else mpu["key"] == top["key"],
            ) from None

    async def _email(self, http: httpx.AsyncClient, access_token: str) -> str:
        resp = await http.get(
            f"{self._api}/accounts/profile",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code >= 400:
            raise SendError(
                "bitwarden_error", status=resp.status_code, message=_bitwarden_message(resp)
            )
        email = _pick(resp.json(), "email", "Email")
        if not email:
            raise SendError("bitwarden_error", status=None, message="profile has no email")
        return email

    @staticmethod
    def _build_send(
        user_key: bytes,
        secret: str,
        name: str,
        expiration_hours: int,
        max_access_count: int,
        hide_text: bool,
    ) -> tuple[dict, bytes]:
        seed = os.urandom(sc.SEED_LENGTH)
        send_key = sc.make_send_key(seed)
        now = datetime.now(UTC)
        expires = now + timedelta(hours=expiration_hours)
        deletion = max(now + timedelta(days=DELETION_DAYS), expires + timedelta(hours=1))
        body = {
            "type": 0,
            "key": sc.encrypt_enc_string(seed, user_key),
            "name": sc.encrypt_enc_string(name.encode(), send_key),
            "notes": None,
            "text": {
                "text": sc.encrypt_enc_string(secret.encode(), send_key),
                "hidden": hide_text,
            },
            "maxAccessCount": max_access_count,
            "expirationDate": _iso(expires),
            "deletionDate": _iso(deletion),
            "password": None,
            "disabled": False,
            "hideEmail": False,
        }
        return body, seed
