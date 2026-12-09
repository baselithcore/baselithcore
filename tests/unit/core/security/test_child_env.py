"""The environment a child process is started with: an allowlist, never a copy.

The parent's environment carries every ``.env`` secret (the signing key, the
database password, LLM provider keys). A child that runs third-party code, a
stdio MCP server, a skill script, a cloned plugin's build backend, is handed
only the names listed here.
"""

from __future__ import annotations

import pytest

from baselith.core.security.child_env import (
    PACKAGE_INSTALL_ENV,
    PYTHON_IO_ENV,
    scrubbed_env,
)

PARENT = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/home/u",
    "LANG": "en_US.UTF-8",
    "LC_ALL": "C",
    "TMPDIR": "/tmp",
    "SECRET_KEY": "sk-top-secret",
    "DB_PASSWORD": "hunter2",
    "OPENAI_API_KEY": "sk-openai",
    "ANTHROPIC_API_KEY": "sk-ant",
    "AWS_SECRET_ACCESS_KEY": "aws",
    "PLUGIN_UPDATE_GITHUB_TOKEN": "ghp_x",
    "HTTPS_PROXY": "http://proxy:3128",
    "https_proxy": "http://proxy:3128",
    "SSL_CERT_FILE": "/etc/ssl/ca.pem",
    "REQUESTS_CA_BUNDLE": "/etc/ssl/ca.pem",
    "PIP_INDEX_URL": "https://pypi.internal/simple",
    "PYTHONUTF8": "1",
    "LD_PRELOAD": "/evil.so",
}


def test_default_profile_is_the_minimal_allowlist() -> None:
    env = scrubbed_env(source=PARENT)
    assert env == {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/u",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "C",
        "TMPDIR": "/tmp",
    }


def test_no_secret_crosses_by_default() -> None:
    env = scrubbed_env(source=PARENT)
    for name in (
        "SECRET_KEY",
        "DB_PASSWORD",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "PLUGIN_UPDATE_GITHUB_TOKEN",
        "LD_PRELOAD",
    ):
        assert name not in env


def test_allow_accepts_exact_names_and_trailing_star_patterns() -> None:
    env = scrubbed_env(["pythonutf8", "PIP_*"], source=PARENT)
    assert env["PYTHONUTF8"] == "1"
    assert env["PIP_INDEX_URL"] == "https://pypi.internal/simple"
    assert "SECRET_KEY" not in env


def test_install_profile_keeps_what_pip_and_git_need_and_nothing_else() -> None:
    env = scrubbed_env([*PACKAGE_INSTALL_ENV, *PYTHON_IO_ENV], source=PARENT)
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["HOME"] == "/home/u"
    assert env["HTTPS_PROXY"] == "http://proxy:3128"
    assert env["https_proxy"] == "http://proxy:3128"  # the key's own case is kept
    assert env["SSL_CERT_FILE"] == "/etc/ssl/ca.pem"
    assert env["REQUESTS_CA_BUNDLE"] == "/etc/ssl/ca.pem"
    assert env["PIP_INDEX_URL"] == "https://pypi.internal/simple"
    for name in ("SECRET_KEY", "DB_PASSWORD", "OPENAI_API_KEY", "LD_PRELOAD"):
        assert name not in env


def test_source_defaults_to_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SECRET_KEY", "sk-process")
    monkeypatch.setenv("LANG", "C.UTF-8")
    env = scrubbed_env()
    assert "SECRET_KEY" not in env
    assert env.get("LANG") == "C.UTF-8"


def test_result_is_a_copy() -> None:
    env = scrubbed_env(source=PARENT)
    env["PATH"] = "changed"
    assert PARENT["PATH"] == "/usr/bin:/bin"


def test_install_profile_keeps_the_git_credential_helper_settings() -> None:
    parent = {
        **PARENT,
        "GIT_ASKPASS": "/usr/bin/askpass",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "store",
    }

    env = scrubbed_env([*PACKAGE_INSTALL_ENV, *PYTHON_IO_ENV], source=parent)

    for name in (
        "GIT_ASKPASS",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
    ):
        assert env[name] == parent[name]
    assert "SECRET_KEY" not in env
