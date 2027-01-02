"""``/metrics`` of a queue worker, served by the process that stays.

A job runs in a process of its own and its counters end with it. In multiprocess
mode they are in files, and the process an operator started (the worker, or the
supervisor of several) outlives every job: it serves the sum of the files.

* **Off unless** ``TASK_QUEUE_METRICS_PORT`` is set, and it needs
  ``PROMETHEUS_MULTIPROC_DIR``, which ``prometheus_client`` reads when it is first
  imported: it cannot be chosen here.
* **The rule of the API's endpoint**: a credential, unless
  ``METRICS_AUTH_REQUIRED=false``. Only the scrape one is accepted. The admin
  credential is not: the lockout that protects it lives in the API, and without it
  this port would be a place to guess it.
* **No scrape is under way while the worker forks.** A forked process keeps one
  thread, so a lock another thread held at that moment would stay locked in it for
  good. Every fork waits for the scrape in hand, a matter of milliseconds.

The endpoint never stops a worker from working: what it cannot do is logged as an
error, and the target is down in Prometheus.
"""

from __future__ import annotations

import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any

from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = ["serve_worker_metrics"]

_gate = threading.Lock()
_server: _Server | None = None
_guarding_forks = False


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # Two workers on one host must not share the port: each scrape would reach
    # whichever the kernel picked.
    allow_reuse_port = False

    def __init__(self, port: int, directory: Path) -> None:
        self.directory = directory
        # Every interface, like the API: a scraper is another host. Hence the
        # credential, and a port that is closed until somebody asks for it.
        super().__init__(("", port), _Handler)

    def server_bind(self) -> None:
        """Bind without the reverse DNS lookup ``HTTPServer`` adds."""
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]  # type: ignore[assignment]


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = 5  # seconds a client may keep a thread without sending its request
    server_version = "baselith"
    sys_version = ""

    def do_GET(self) -> None:
        """Answer ``/metrics``."""
        if self.path.partition("?")[0] != "/metrics":
            self._answer(404)
            return
        failure = None
        allowed, body, content_type = False, b"", ""
        with _gate:
            try:
                allowed = _is_allowed(self.headers.get("Authorization"))
                if allowed:
                    accept = self.headers.get("Accept", "")
                    body, content_type = _render(self.server.directory, accept)
            except Exception as exc:  # the scrape fails, the worker goes on
                failure = repr(exc)
                logger.warning("worker_metrics_scrape_failed", error=failure)
        # Sent with no lock held: a slow client must not keep the worker from forking.
        if failure is not None:
            self._answer(500)
        elif allowed:
            self._answer(200, body, {"Content-Type": content_type})
        else:
            self._answer(401, headers={"WWW-Authenticate": "Basic"})

    def _answer(
        self, status: int, body: bytes = b"", headers: dict[str, str] | None = None
    ) -> None:
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        """Say nothing: a line per scrape, from a thread that must not log."""


def _is_allowed(authorization: str | None) -> bool:
    from baselith.core.config.security import get_security_config
    from baselith.core.observability._scrape_credential import is_scrape_authorization

    config = get_security_config()
    if not config.metrics_auth_required:
        return True
    return is_scrape_authorization(config, authorization)


def _render(directory: Path, accept: str) -> tuple[bytes, str]:
    from prometheus_client import CollectorRegistry
    from prometheus_client.exposition import choose_encoder
    from prometheus_client.registry import Collector

    from baselith.core.observability._multiproc_compact import read_worker_metrics

    class Files(Collector):
        def collect(self) -> Any:
            return read_worker_metrics(directory)

    registry = CollectorRegistry()
    registry.register(Files())
    encoder, content_type = choose_encoder(accept)  # type: ignore[no-untyped-call]
    return encoder(registry), content_type


def _counts_in_files() -> bool:
    """Whether ``prometheus_client`` was imported in multiprocess mode."""
    from prometheus_client import values

    return bool(getattr(values.ValueClass, "_multiprocess", False))


def serve_worker_metrics() -> int | None:
    """Start serving, from a thread of this process, when it is configured.

    Returns:
        The port, or ``None`` when nothing is served.
    """
    global _server
    from baselith.core.config import get_task_queue_config
    from baselith.core.config.security import get_security_config
    from baselith.core.observability._multiproc import (
        MULTIPROC_ENV,
        clear_stale_multiprocess_files,
        ensure_multiprocess_dir,
    )

    port = get_task_queue_config().metrics_port
    if not port:
        return None
    server = None
    try:
        directory = ensure_multiprocess_dir()
        if directory is None or not _counts_in_files():
            logger.error(
                "worker_metrics_not_served",
                reason=f"{MULTIPROC_ENV} is not in the environment the worker started with",
            )
            return None
        server = _Server(port, directory)
        # Once the port is ours: the files of another worker on this host, which
        # has it already, are not a previous run's.
        clear_stale_multiprocess_files()
        # Once here, so that no thread has to import anything later.
        _is_allowed(None)
        _render(directory, "")
    except Exception as exc:
        logger.error("worker_metrics_not_served", port=port, reason=repr(exc))
        if server is not None:
            server.server_close()
        return None
    security = get_security_config()
    if security.metrics_auth_required and security.metrics_password is None:
        logger.error(
            "worker_metrics_locked",
            reason="METRICS_PASSWORD is not set, so every scrape is refused",
        )
    _server = server
    _guard_forks()
    threading.Thread(
        target=server.serve_forever, name="worker-metrics", daemon=True
    ).start()
    logger.info("worker_metrics_served", port=server.server_port)
    return server.server_port


def _guard_forks() -> None:
    global _guarding_forks
    if _guarding_forks or not hasattr(os, "register_at_fork"):
        return
    _guarding_forks = True
    os.register_at_fork(
        before=_gate.acquire,
        after_in_parent=_gate.release,
        after_in_child=_after_fork_in_child,
    )


def _after_fork_in_child() -> None:
    """Leave the port to the parent: a job that outlived it would hold it."""
    global _server
    _gate.release()
    server, _server = _server, None
    if server is not None:
        server.socket.close()
