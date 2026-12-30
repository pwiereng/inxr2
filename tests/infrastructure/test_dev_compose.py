"""Checks on docker-compose.dev.yml.

The dev servers have no authentication, so every published port must bind to
localhost unless the developer opts out with DEV_BIND_ADDR (issue #648).
"""

from pathlib import Path

import yaml

COMPOSE_FILE = Path(__file__).resolve().parents[2] / "docker-compose.dev.yml"
LOCALHOST_PREFIX = "${DEV_BIND_ADDR:-127.0.0.1}:"


def _published_ports() -> dict[str, list[str]]:
    compose = yaml.safe_load(COMPOSE_FILE.read_text())
    return {
        name: [str(port) for port in service.get("ports", [])]
        for name, service in compose["services"].items()
    }


def test_every_published_port_binds_to_localhost_by_default() -> None:
    exposed = [
        f"{service}: {port}"
        for service, ports in _published_ports().items()
        for port in ports
        if not port.startswith(LOCALHOST_PREFIX)
    ]

    assert exposed == []


def test_expected_container_ports_are_published() -> None:
    container_ports = {
        service: [port.rsplit(":", 1)[-1] for port in ports]
        for service, ports in _published_ports().items()
    }

    assert container_ports == {
        "dev": ["8000", "5173", "3000"],
        "playwright": ["9222"],
    }
