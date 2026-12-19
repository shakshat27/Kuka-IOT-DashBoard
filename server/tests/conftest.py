import asyncio
import socket
import time

import pytest

from krc_twin.config import load_settings
from krc_twin.fakekrc import FakeKrc

USER, PASSWORD = "OpcUaOperator", "test-password"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def creds(monkeypatch):
    monkeypatch.setenv("KRC_OPCUA_USER", USER)
    monkeypatch.setenv("KRC_OPCUA_PASSWORD", PASSWORD)


@pytest.fixture
def settings(tmp_path, creds):
    s = load_settings()
    c = s.controller
    c.connect_timeout_s = 2.0
    c.heartbeat_interval_s = 0.25
    c.stale_after_s = 1.0
    c.reconnect_min_s = 0.2
    c.reconnect_max_s = 1.0
    c.publishing_interval_ms = 50
    s.recordings_dir = tmp_path / "recordings"
    s.health.db = tmp_path / "condition.sqlite"
    s.health.trend_bucket_s = 1
    s.stream.rate_hz = 20
    return s


@pytest.fixture
async def sim():
    k = FakeKrc(port=free_port(), username=USER, password=PASSWORD)
    await k.start()
    yield k
    await k.stop()


async def wait_for(pred, timeout: float = 10.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")
