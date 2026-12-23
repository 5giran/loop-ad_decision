"""How the HTTP server itself is started."""
from __future__ import annotations

from typing import Any

import pytest

import app.server as server
from app.config import HTTP_KEEP_ALIVE_SECONDS, SettingsError, load_settings
from tests.config_env import required_env_values


def _env(**overrides: str) -> dict[str, str]:
    values = required_env_values()
    values.update(LOOPAD_ENV="test", LOOPAD_SERVICE_ID="decision-api", PORT="8080", LOOPAD_AURORA_PORT="15432")
    values.update(overrides)
    return values


def test_idle_http_connections_are_kept_longer_than_the_load_balancer_keeps_them():
    # The load balancer in front of this service closes a connection after 60
    # idle seconds (the Application Load Balancer default). The server must not
    # be the first to close, or a request can arrive on a connection that is
    # already going away.
    assert load_settings(_env()).http_keep_alive_seconds == HTTP_KEEP_ALIVE_SECONDS
    assert HTTP_KEEP_ALIVE_SECONDS > 60


def test_the_http_keep_alive_can_be_set_from_the_environment():
    assert load_settings(_env(LOOPAD_HTTP_KEEP_ALIVE_SECONDS="130")).http_keep_alive_seconds == 130


@pytest.mark.parametrize("value", ["0", "-5", "soon"])
def test_an_invalid_http_keep_alive_is_rejected(value: str):
    with pytest.raises(SettingsError, match="LOOPAD_HTTP_KEEP_ALIVE_SECONDS"):
        load_settings(_env(LOOPAD_HTTP_KEEP_ALIVE_SECONDS=value))


def test_the_server_starts_with_the_configured_keep_alive(monkeypatch: Any):
    started: dict[str, object] = {}
    monkeypatch.setattr(server, "load_settings", lambda: load_settings(_env(LOOPAD_HTTP_KEEP_ALIVE_SECONDS="130")))
    monkeypatch.setattr(server.uvicorn, "run", lambda app, **options: started.update(app=app, **options))

    server.main()

    assert started == {"app": "app.main:app", "host": "0.0.0.0", "port": 8080, "timeout_keep_alive": 130}
