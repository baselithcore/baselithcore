"""Gateway process sizing, log buffering and the optional TLS template.

``nginx -t`` needs the binary or a Docker daemon, so what can be checked from
the file alone is pinned here; run ``nginx -t`` against the config before a
deploy that changes it.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
NGINX_CONF = REPO_ROOT / "deploy" / "nginx" / "nginx.conf"
COMPOSE_PROD = REPO_ROOT / "compose.prod.yaml"


def _directives() -> str:
    """The file with ``#`` comments removed: only what nginx would read."""
    return "\n".join(
        line.split("#", 1)[0] if "#" in line else line
        for line in NGINX_CONF.read_text(encoding="utf-8").splitlines()
    )


def test_braces_balance_outside_comments() -> None:
    code = _directives()

    assert code.count("{") == code.count("}")


def test_worker_processes_is_pinned_not_auto() -> None:
    match = re.search(r"^worker_processes\s+(\S+);", _directives(), flags=re.M)

    assert match is not None
    assert match.group(1).isdigit(), "`auto` counts the host's CPUs, not the quota"
    assert int(match.group(1)) <= 4


def test_the_access_log_is_buffered() -> None:
    match = re.search(
        r"^\s*access_log\s+/var/log/nginx/access\.log\s+(.+);",
        _directives(),
        flags=re.M,
    )

    assert match is not None
    assert "buffer=" in match.group(1)
    assert "flush=" in match.group(1), "a buffer without a flush delays lines forever"


def test_the_tls_template_is_inert() -> None:
    """Nothing about TLS is active: the default stays plain HTTP."""
    code = _directives()

    for directive in ("ssl_certificate", "listen 443", "http2 on", "ssl_protocols"):
        assert directive not in code, f"{directive!r} is active in the default config"


def test_the_tls_template_is_documented_in_the_file() -> None:
    text = NGINX_CONF.read_text(encoding="utf-8")

    assert "OPTIONAL: terminate TLS" in text
    assert "http2 on;" in text
