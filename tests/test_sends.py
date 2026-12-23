import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from bitwarden_mcp.send_client import DEVICE_NAMESPACE, server_config_args
from bitwarden_mcp.tools import sends
from tests.conftest import PASSWORD, send_client

HEADERS = [
    "x-bitwarden-user-client-id",
    "x-bitwarden-user-client-secret",
    "x-bitwarden-master-password",
]


class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn

        return deco


def tool(client_factory):
    mcp = FakeMCP()
    sends.register(mcp, client_factory, HEADERS)
    return mcp.tools["bitwarden_create_text_send"]


def parse(s: str) -> dict:
    return json.loads(s)


def _parse_dt(v: str) -> datetime:
    return datetime.strptime(v, "%Y-%m-%dT%H:%M:%S.000Z").replace(tzinfo=UTC)


async def test_create_text_send_drives_cli_and_returns_link(bw):
    res = parse(
        await tool(send_client)(secret="Welcome#2026", expiration_hours=24, max_access_count=1)
    )
    steps = [c["args"][:2] for c in bw.calls]
    assert steps == [["status"], ["login", "--apikey"], ["unlock", "--passwordenv"],
                     ["send", "create"]]  # fmt: skip
    assert all(c["nointeraction"] for c in bw.calls)
    body = bw.calls_for("send", "create")[0]["body"]
    assert body["type"] == 0 and body["maxAccessCount"] == 1 and body["name"] == "Credentials"
    assert body["text"] == {"text": "Welcome#2026", "hidden": True}
    exp = _parse_dt(body["expirationDate"])
    assert abs((exp - (datetime.now(UTC) + timedelta(hours=24))).total_seconds()) < 60
    assert _parse_dt(body["deletionDate"]) >= exp
    assert res == {
        "send_id": "id-user.abc",
        "access_id": "acc-user.abc",
        "link": "https://send.bitwarden.com/#acc-user.abc/k3y",
        "expiration_date": body["expirationDate"],
        "deletion_date": body["deletionDate"],
        "max_access_count": 1,
        "name": "Credentials",
    }


async def test_credentials_and_secret_never_on_the_command_line(bw):
    await tool(send_client)(secret="S3cr3t-on-stdin")
    for c in bw.calls:
        line = " ".join(c["args"])
        assert "S3cr3t" not in line and "csecret" not in line and PASSWORD not in line
    assert "BW_CLIENTSECRET" in bw.calls_for("login")[0]["env_keys"]
    assert "BW_PASSWORD" in bw.calls_for("unlock")[0]["env_keys"]
    assert "BW_PASSWORD" not in bw.calls_for("send")[0]["env_keys"]
    assert "BW_CLIENTSECRET" not in bw.calls_for("send")[0]["env_keys"]


async def test_each_call_uses_a_fresh_appdata_dir_that_is_removed(bw):
    await tool(send_client)(secret="a")
    await tool(send_client)(secret="b")
    dirs = {c["appdata"] for c in bw.calls}
    assert len(dirs) == 2
    assert not any(os.path.exists(d) for d in dirs)


async def test_device_id_is_stable_per_api_key(bw):
    await tool(send_client)(secret="a")
    await tool(lambda: send_client(client_id="user.other"))(secret="b")
    ids = [c["app_id"] for c in bw.calls_for("login")]
    assert ids == [str(uuid.uuid5(DEVICE_NAMESPACE, "user.abc")),
                   str(uuid.uuid5(DEVICE_NAMESPACE, "user.other"))]  # fmt: skip


@pytest.mark.parametrize(
    "api,identity,expected",
    [
        ("https://api.bitwarden.com", "https://identity.bitwarden.com", None),
        ("https://api.bitwarden.eu", "https://identity.bitwarden.eu",
         ["config", "server", "https://vault.bitwarden.eu"]),
        ("https://vault.example.com/api", "https://vault.example.com/identity",
         ["config", "server", "https://vault.example.com", "--api",
          "https://vault.example.com/api", "--identity", "https://vault.example.com/identity",
          "--web-vault", "https://vault.example.com"]),
    ],
)  # fmt: skip
def test_server_config_per_region(api, identity, expected):
    assert server_config_args(api, identity) == expected


async def test_eu_account_configures_server_before_login(bw):
    c = lambda: send_client(api_url="https://api.bitwarden.eu",  # noqa: E731
                            identity_url="https://identity.bitwarden.eu")  # fmt: skip
    await tool(c)(secret="s")
    assert bw.calls[0]["args"] == ["config", "server", "https://vault.bitwarden.eu"]


@pytest.mark.parametrize(
    "kwargs,field",
    [
        ({"expiration_hours": 0}, "expiration_hours"),
        ({"expiration_hours": 721}, "expiration_hours"),
        ({"max_access_count": 0}, "max_access_count"),
        ({"max_access_count": 101}, "max_access_count"),
        ({"secret": ""}, "secret"),
        ({"secret": "x" * 1001}, "secret"),
        ({"name": "n" * 101}, "name"),
    ],
)
async def test_out_of_range_arguments_rejected_without_cli(bw, kwargs, field):
    res = parse(await tool(send_client)(**({"secret": "s"} | kwargs)))
    assert res["error"] == "invalid_argument" and res["field"] == field
    assert not bw.calls


@pytest.mark.parametrize(
    "kwargs",
    [
        {"expiration_hours": 1},
        {"expiration_hours": 720},
        {"max_access_count": 1},
        {"max_access_count": 100},
        {"secret": "x" * 1000},
    ],
)
async def test_boundary_values_accepted(bw, kwargs):
    res = parse(await tool(send_client)(**({"secret": "s"} | kwargs)))
    assert "link" in res
    body = bw.calls_for("send", "create")[0]["body"]
    assert _parse_dt(body["deletionDate"]) >= _parse_dt(body["expirationDate"])


async def test_missing_user_headers_returns_missing_credentials(bw):
    res = parse(await tool(lambda: None)(secret="s"))
    assert res == {"error": "missing_credentials", "required_headers": HEADERS}
    assert not bw.calls


async def test_wrong_master_password_returns_unlock_failed_and_creates_nothing(bw):
    res = parse(await tool(lambda: send_client("wrong-pass"))(secret="s"))
    assert res == {
        "error": "unlock_failed",
        "message": "The master password could not unlock the account: Invalid master password.",
    }
    assert not bw.calls_for("send")


async def test_login_failure_reports_cli_message_with_secret_scrubbed(bw):
    bw.set(login_error="Please update your app. (client secret {secret} rejected)")
    res = parse(await tool(send_client)(secret="s"))
    assert res["error"] == "authentication_failed"
    assert "Please update your app" in res["message"]
    assert "csecret" not in res["message"] and "***" in res["message"]
    assert not bw.calls_for("unlock")


async def test_send_create_failure_is_bitwarden_error(bw):
    msg = "Due to an Enterprise Policy, you are only able to delete an existing Send."
    bw.set(send_error=msg)
    res = parse(await tool(send_client)(secret="s"))
    assert res["error"] == "bitwarden_error"
    assert res["message"] == f"Bitwarden may not have created the Send: {msg}"
    # the CLI cannot say whether the server acted: outcome unknown, never retryable
    assert res["retryable"] is False and "may already have been created" in res["outcome"]


async def test_missing_cli_is_reported(monkeypatch):
    monkeypatch.setenv("BW_CLI_PATH", "/nonexistent/bw")
    res = parse(await tool(send_client)(secret="s"))
    assert res["error"] == "bitwarden_error" and "not available" in res["message"]


async def test_secret_and_master_password_never_in_result_errors_or_logs(bw, caplog):
    secret, mp = "S3cr3t-Unique-7781", "MP-Unique-5520"
    caplog.set_level(logging.DEBUG)
    outputs = [parse(await tool(send_client)(secret=secret))]
    outputs.append(parse(await tool(lambda: send_client(mp))(secret=secret)))
    bw.set(send_error="policy")
    outputs.append(parse(await tool(send_client)(secret=secret)))
    bw.set(login_error="client_id or client_secret is incorrect. Try again.")
    outputs.append(parse(await tool(send_client)(secret=secret)))
    blob = json.dumps(outputs) + caplog.text
    assert secret not in blob and mp not in blob and "csecret" not in blob
