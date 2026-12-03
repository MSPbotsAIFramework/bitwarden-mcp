"""Shared helpers: a fake Bitwarden CLI (tests/fake_bw.py) wired in via BW_CLI_PATH."""

import json
import shutil
import sys
from pathlib import Path

import pytest

from bitwarden_mcp.config import Settings
from bitwarden_mcp.send_client import BitwardenSendClient, SendCredentials

API = "https://api.bitwarden.com"
IDENTITY = "https://identity.bitwarden.com"
PASSWORD = "right-pass"


class FakeBw:
    def __init__(self, root: Path):
        self.root = root

    def set(self, **scenario):
        (self.root / "scenario.json").write_text(json.dumps(scenario))

    @property
    def calls(self) -> list[dict]:
        f = self.root / "calls.jsonl"
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []

    def calls_for(self, *prefix: str) -> list[dict]:
        return [c for c in self.calls if c["args"][: len(prefix)] == list(prefix)]


@pytest.fixture
def bw(tmp_path, monkeypatch):
    root = tmp_path / "bw"
    root.mkdir()
    shutil.copy(Path(__file__).with_name("fake_bw.py"), root / "fake_bw.py")
    exe = root / "bw"
    exe.write_text(f'#!/bin/sh\nexec {sys.executable} {root / "fake_bw.py"} "$@"\n')
    exe.chmod(0o755)
    monkeypatch.setenv("BW_CLI_PATH", str(exe))
    fake = FakeBw(root)
    fake.set()
    return fake


def send_client(password=PASSWORD, client_id="user.abc", api_url=API, identity_url=IDENTITY):
    return BitwardenSendClient(
        SendCredentials(client_id, "csecret", password, api_url, identity_url)
    )


def gateway_settings() -> Settings:
    return Settings(auth_mode="gateway", mcp_transport="http")
