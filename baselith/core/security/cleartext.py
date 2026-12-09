"""Where a credential may travel in the clear.

One rule, shared by every outbound client that attaches a credential to a
request: a bearer token, an API key or a session cookie is sent over ``https``,
or over plain ``http`` only to a host that cannot be on the public internet.
The rule used to live in the inference client alone; the MCP client transport,
the connector HTTP path and the webhook dispatcher now call the same code.

What counts as "cannot be on the public internet" is deliberately narrow:

* loopback (``localhost``, ``127.0.0.0/8``, ``::1``);
* a single-label name, i.e. a compose service or a same-namespace Kubernetes
  Service (``http://tei-embed:8080``). A label that parses as a number
  (``134744072``, ``0x08080808``) is an IPv4 address in disguise, not a name;
* a cluster-local DNS name (``<svc>.<ns>.svc``, ``...svc.cluster.local``);
* a name that by definition points at the local machine: the container-host
  aliases ``host.docker.internal`` and ``host.containers.internal``, and any
  name under ``.localhost`` (RFC 6761: always loopback). Other ``.internal`` or
  ``.local`` names are corporate DNS and may resolve anywhere, so they are not
  vouched for;
* when the caller's egress policy already allows internal targets
  (``internal_allowed``), a private address literal such as ``10.0.0.5``. Any
  other dotted DNS name is never vouched for: it may resolve anywhere.

A URL that carries ``user:password@`` is itself a credential: ``httpx`` turns it
into an ``Authorization: Basic`` header at send time, after any header check.

Failures are :class:`InsecureCredentialTransportError`. Its message names the
header *names* and the host, never a header value, a URL's userinfo or its
query string.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from baselith.core.security.ssrf import ip_is_internal

_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain"})
#: DNS suffixes that only resolve inside a Kubernetes cluster.
_CLUSTER_SUFFIXES = (".svc", ".svc.cluster.local", ".cluster.local")
#: Names that point at the machine the client runs on: the container runtimes'
#: host aliases, and ``.localhost`` (RFC 6761 reserves it for loopback).
_LOCAL_HOST_NAMES = frozenset({"host.docker.internal", "host.containers.internal"})
_LOCAL_SUFFIXES = (".localhost",)
#: A single label that is really a number: decimal (``134744072``) or hex
#: (``0x08080808``). The resolver turns either into an IPv4 address.
_NUMERIC_LABEL = re.compile(r"^(?:[0-9]+|0x[0-9a-f]*)$")

#: Substrings that make a header name a credential on top of the log-redaction
#: vocabulary (``baselith.core.observability.redaction``): that list does not
#: know ``Ocp-Apim-Subscription-Key``-style names, and a header that merely
#: contains ``auth`` or ``key`` is, for a transport rule, one to hold back.
_EXTRA_MARKERS = ("key", "auth", "cookie")
#: Names that hold ``key`` but identify a request, not a caller.
_NOT_CREDENTIALS = frozenset({"idempotency-key", "x-idempotency-key"})


class InsecureCredentialTransportError(ValueError):
    """A credential would have travelled over plain http to a public host.

    Attributes:
        code: Stable machine-readable reason, safe to store and to return.
    """

    code = "insecure_credential_transport"


def url_may_carry_credential(url: str, *, internal_allowed: bool = False) -> bool:
    """Whether a bearer token may travel to ``url`` over the wire it names.

    ``https`` always. Plain ``http`` only to a host that cannot be on the
    public internet (see the module docstring). Anything else, a dotted name or
    a public address, is refused.

    Args:
        url: The target URL.
        internal_allowed: The caller's egress policy already permits internal
            targets, so a private address literal is a LAN hop.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() == "https":
        return True
    if parts.scheme.lower() != "http":
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if host in _LOOPBACK_NAMES:
        return True
    if "." not in host:
        return _NUMERIC_LABEL.match(host) is None
    if host in _LOCAL_HOST_NAMES or host.endswith(_CLUSTER_SUFFIXES + _LOCAL_SUFFIXES):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    return internal_allowed and ip_is_internal(host)


def url_has_userinfo(url: str) -> bool:
    """Whether ``url`` embeds ``user[:password]@`` (a malformed URL counts)."""
    try:
        parts = urlsplit(url)
        return bool(parts.username or parts.password)
    except ValueError:
        return True


def is_credential_header(name: str) -> bool:
    """Whether a header named ``name`` carries a credential.

    The log-redaction vocabulary (``Authorization``, ``Proxy-Authorization``,
    ``X-Api-Key``, ``X-Auth-Token``, ``Cookie``, anything holding ``token``,
    ``secret``, ``password``, ``session`` ...) plus any name holding ``key``,
    ``auth`` or ``cookie``.
    """
    # Imported on first use: the redaction module reads the application config,
    # which this low-level package must not pull in at import time.
    from baselith.core.observability.redaction import _key_is_sensitive

    lowered = name.strip().lower()
    if lowered in _NOT_CREDENTIALS:
        return False
    return _key_is_sensitive(lowered) or any(m in lowered for m in _EXTRA_MARKERS)


def credential_header_names(headers: Mapping[str, Any] | None) -> list[str]:
    """The names, in order, of the entries of ``headers`` that are credentials."""
    if not headers:
        return []
    return [str(name) for name in headers if is_credential_header(str(name))]


def assert_credentials_may_travel(
    url: str,
    headers: Mapping[str, Any] | None = None,
    *,
    carries_credentials: bool = False,
    internal_allowed: bool = False,
) -> None:
    """Fail closed when a credential would cross plain http to a public host.

    Args:
        url: The request target.
        headers: The headers about to be sent; any credential header among
            them makes the request credentialed.
        carries_credentials: The request carries a credential by another route
            (a caller-supplied auth provider, an ``httpx`` ``auth``).
        internal_allowed: See :func:`url_may_carry_credential`.

    Raises:
        InsecureCredentialTransportError: The request is credentialed and the
            URL may not carry a credential.
    """
    names = credential_header_names(headers)
    userinfo = url_has_userinfo(url)
    if not names and not carries_credentials and not userinfo:
        return
    host = "<no host>"
    try:
        if url_may_carry_credential(url, internal_allowed=internal_allowed):
            return
        host = urlsplit(url).hostname or host
    except ValueError:  # a malformed URL (bad IPv6 literal...) is never safe
        pass
    what = ", ".join(names)
    if not what:
        what = (
            "credentials embedded in the URL"
            if userinfo
            else ("caller-supplied authentication")
        )
    raise InsecureCredentialTransportError(
        f"refusing to send {what} to {host} over plain http: use https, a "
        "cluster-internal name or a loopback address"
    )


__all__ = [
    "InsecureCredentialTransportError",
    "assert_credentials_may_travel",
    "credential_header_names",
    "is_credential_header",
    "url_has_userinfo",
    "url_may_carry_credential",
]
