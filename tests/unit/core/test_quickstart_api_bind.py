"""The quickstart stacks run with ``AUTH_REQUIRED=false``: the API port stays on loopback.

Docker publishes a bare ``8000:8000`` on every interface and bypasses the host
firewall, so ``baselith up`` on a cloud VM would hand the internet an
unauthenticated agent API (with LLM keys and browser/coding agents behind it).
The operator opts in to exposure with ``BASELITH_BIND_ADDRESS=0.0.0.0``.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from baselith.core.cli.templates.docker_runtime import DOCKER_RUNTIME_FILES

ROOT = Path(__file__).resolve().parents[3]


def _api_ports(compose_text: str) -> list[str]:
    document = yaml.safe_load(compose_text)
    return [str(port) for port in document["services"]["api"]["ports"]]


def _assert_loopback_by_default(ports: list[str]) -> None:
    assert ports, "the api service publishes no port"
    for port in ports:
        assert port.startswith("${BASELITH_BIND_ADDRESS:-127.0.0.1}:"), port


def test_the_core_compose_file_publishes_the_api_on_loopback_by_default():
    text = (ROOT / "docker-compose.core.yml").read_text(encoding="utf-8")

    _assert_loopback_by_default(_api_ports(text))


def test_the_dev_compose_file_publishes_the_api_on_loopback_by_default():
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")

    _assert_loopback_by_default(_api_ports(text))


def test_the_project_template_published_by_the_cli_does_the_same():
    template = DOCKER_RUNTIME_FILES["docker-compose.core.yml"]

    _assert_loopback_by_default(
        _api_ports(template.replace("{framework_version}", "0"))
    )


def test_the_env_example_documents_the_override():
    text = (ROOT / "configs" / ".env.docker.core.example").read_text(encoding="utf-8")

    assert "BASELITH_BIND_ADDRESS=127.0.0.1" in text
