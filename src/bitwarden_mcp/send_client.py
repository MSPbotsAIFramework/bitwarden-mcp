"""Bitwarden Send client (PRD-22483), backed by the official Bitwarden CLI (`bw`).

A Send is end-to-end encrypted with the sending user's vault key, and Bitwarden keeps changing
how that key is stored (legacy AES-CBC-HMAC user keys, then COSE "v2" user keys) and which
client versions it accepts. Re-implementing that crypto in Python broke on real accounts, so the
connector drives the official CLI instead and lets Bitwarden's own code do the encryption.

Stateless per call: a fresh temporary CLI data directory is created, the CLI logs in with the
user API key, unlocks with the master password, creates the Send, and the directory is deleted.
Credentials and the secret reach the CLI only through environment variables and stdin, never
command-line arguments (visible in the process list) or log lines. Error text is the CLI's own
message with any credential value scrubbed out.
"""

import asyncio
import base64
import json
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from .api_client import DEFAULT_API_URL, DEFAULT_IDENTITY_URL

DEVICE_NAMESPACE = uuid.UUID("6f1a6c1e-4d57-4c5c-9f67-2f3a5b3c9d10")
DELETION_DAYS = 30
STEP_TIMEOUT = 60.0
MAX_MESSAGE = 300


UNKNOWN_FIELDS = {
    "retryable": False,
    "outcome": "Result unknown: the Send may already have been created. Check the Send list in Bitwarden first; do not run it again before that.",
}


class SendError(Exception):
    """Structured, secret-free failure. `payload` is returned to the agent as JSON."""

    def __init__(self, error: str, **fields: Any):
        self.payload = {"error": error, **fields}
        super().__init__(error)


@dataclass(frozen=True)
class SendCredentials:
    client_id: str
    client_secret: str
    master_password: str
    api_url: str = DEFAULT_API_URL
    identity_url: str = DEFAULT_IDENTITY_URL


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def bw_path() -> str:
    return os.environ.get("BW_CLI_PATH", "").strip() or "bw"


def server_config_args(api_url: str, identity_url: str) -> list[str] | None:
    """`bw config server ...` arguments for the account's region, or None for US cloud."""
    api = (api_url or DEFAULT_API_URL).rstrip("/")
    identity = (identity_url or DEFAULT_IDENTITY_URL).rstrip("/")
    parsed = urlparse(api)
    host = parsed.hostname or ""
    if host == "api.bitwarden.com" and identity == DEFAULT_IDENTITY_URL:
        return None
    if host == "api.bitwarden.eu":
        return ["config", "server", "https://vault.bitwarden.eu"]
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path.removesuffix('/api')}"
    return ["config", "server", base, "--api", api, "--identity", identity, "--web-vault", base]


class BitwardenSendClient:
    def __init__(self, creds: SendCredentials):
        self._c = creds

    async def create_text_send(
        self,
        secret: str,
        name: str,
        expiration_hours: int,
        max_access_count: int,
        hide_text: bool,
    ) -> dict[str, Any]:
        body = self._send_body(secret, name, expiration_hours, max_access_count, hide_text)
        workdir = tempfile.mkdtemp(prefix="bw-send-")
        try:
            os.chmod(workdir, 0o700)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": workdir,
                "BITWARDENCLI_APPDATA_DIR": workdir,
                "BW_NOINTERACTION": "true",
            }
            await self._prepare(env, workdir)
            await self._run(
                ["login", "--apikey"],
                env | {"BW_CLIENTID": self._c.client_id, "BW_CLIENTSECRET": self._c.client_secret},
                error="authentication_failed",
                what="Bitwarden login failed",
            )
            session = await self._run(
                ["unlock", "--passwordenv", "BW_PASSWORD", "--raw"],
                env | {"BW_PASSWORD": self._c.master_password},
                error="unlock_failed",
                what="The master password could not unlock the account",
            )
            encoded = base64.b64encode(json.dumps(body).encode()).decode()
            out = await self._run(
                ["send", "create"],
                env | {"BW_SESSION": session.strip()},
                error="bitwarden_error",
                what="Bitwarden may not have created the Send",
                stdin=encoded,
                unknown=True,
            )
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
        try:
            sent = json.loads(out)
        except ValueError:
            raise SendError(
                "bitwarden_error", message="Unexpected output from the Bitwarden CLI", **UNKNOWN_FIELDS
            ) from None
        link = sent.get("accessUrl") if isinstance(sent, dict) else None
        if not link:
            raise SendError("bitwarden_error", message="Bitwarden returned no Send link", **UNKNOWN_FIELDS)
        return {
            "send_id": sent.get("id"),
            "access_id": sent.get("accessId"),
            "link": link,
            "expiration_date": sent.get("expirationDate") or body["expirationDate"],
            "deletion_date": sent.get("deletionDate") or body["deletionDate"],
            "max_access_count": sent.get("maxAccessCount", max_access_count),
            "name": name,
        }

    async def _prepare(self, env: dict[str, str], workdir: str) -> None:
        """Point the CLI at the account's region and pin a stable device id per API key, so
        Bitwarden sees one known device instead of a new one on every call."""
        server = server_config_args(self._c.api_url, self._c.identity_url)
        await self._run(
            server or ["status"],
            env,
            error="bitwarden_error",
            what="Bitwarden CLI could not start",
        )
        data_file = os.path.join(workdir, "data.json")
        try:
            with open(data_file) as f:
                data = json.load(f)
            data["global_applicationId_appId"] = str(
                uuid.uuid5(DEVICE_NAMESPACE, self._c.client_id)
            )
            with open(data_file, "w") as f:
                json.dump(data, f)
        except (OSError, ValueError):
            pass  # a random device id still works; only the "new device" signal differs

    @staticmethod
    def _send_body(
        secret: str, name: str, expiration_hours: int, max_access_count: int, hide_text: bool
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        expires = now + timedelta(hours=expiration_hours)
        deletion = max(now + timedelta(days=DELETION_DAYS), expires + timedelta(hours=1))
        return {
            "object": "send",
            "name": name,
            "notes": None,
            "type": 0,
            "text": {"text": secret, "hidden": hide_text},
            "file": None,
            "maxAccessCount": max_access_count,
            "deletionDate": _iso(deletion),
            "expirationDate": _iso(expires),
            "password": None,
            "emails": None,
            "disabled": False,
            "hideEmail": False,
        }

    async def _run(
        self,
        args: list[str],
        env: dict[str, str],
        *,
        error: str,
        what: str,
        stdin: str | None = None,
        unknown: bool = False,
    ) -> str:
        try:
            proc = await asyncio.create_subprocess_exec(
                bw_path(),
                *args,
                "--nointeraction",
                env=env,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            raise SendError(
                "bitwarden_error", message="Bitwarden CLI is not available in this connector"
            ) from None
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(stdin.encode() if stdin is not None else None), STEP_TIMEOUT
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise SendError(error, message=f"{what}: timeout", **(UNKNOWN_FIELDS if unknown else {})) from None
        if proc.returncode != 0:
            detail = self._scrub((err.strip() or out).decode(errors="replace"))
            raise SendError(error, message=f"{what}: {detail}" if detail else what, **(UNKNOWN_FIELDS if unknown else {}))
        return out.decode(errors="replace")

    def _scrub(self, text: str) -> str:
        for value in (self._c.client_secret, self._c.master_password, self._c.client_id):
            if value:
                text = text.replace(value, "***")
        return " ".join(text.split())[:MAX_MESSAGE]
