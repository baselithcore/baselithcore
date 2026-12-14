"""
Domain types for the webhook subsystem.

An *endpoint* is a subscription (a URL + secret + the event types it wants). An
*event* is something that happened in the framework. A *delivery* is one attempt
(and its outcome) to POST an event to an endpoint.
"""

from __future__ import annotations

import re
import time
import uuid
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr

# Wildcard event subscription — an endpoint with this in its event_types
# receives every event.
WILDCARD_EVENT = "*"

#: What an API view shows in place of a header value: the names tell the
#: operator what is configured, the values may be the receiver's bearer token.
MASKED_HEADER_VALUE = "***"

#: Fixed codes a delivery record's ``last_error`` may carry. The guard's own
#: wording ("resolves to a blocked address (10.0.0.5)") is an internal-network
#: oracle for whoever can read the record; it goes to the operator log only.
#: A transport failure is recorded as its class name (``ConnectError``), never
#: its message, for the same reason.
ERROR_SSRF_BLOCKED = "ssrf_blocked"
ERROR_INSECURE_CREDENTIAL = "insecure_credential_transport"
#: One attempt ran past its deadline (``WEBHOOK_TIMEOUT_SECONDS``, all phases).
ERROR_TIMEOUT = "timeout"
_FIXED_ERROR_CODES = (ERROR_SSRF_BLOCKED, ERROR_INSECURE_CREDENTIAL, ERROR_TIMEOUT)
_HTTP_STATUS_ERROR = re.compile(r"^http_\d{3}$")
#: A transport error's text is cut to this many characters in a view.
_MAX_ERROR_CHARS = 200


def public_delivery_error(stored: str | None) -> str | None:
    """The form of a delivery's ``last_error`` an API response may show.

    A fixed code (or an ``http_<status>``) is returned as is; a record written
    by an older build that kept the SSRF guard's full sentence after the
    ``ssrf_blocked:`` code is cut back to the code; any other text, an HTTP
    client error such as ``ReadTimeout``, is bounded.
    """
    if stored is None:
        return None
    text = stored.strip()
    for code in _FIXED_ERROR_CODES:
        if text == code or text.startswith(code + ":"):
            return code
    if _HTTP_STATUS_ERROR.match(text):
        return text
    return text[:_MAX_ERROR_CHARS].rstrip(":").strip()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class WebhookEndpoint(BaseModel):
    """A registered webhook subscription."""

    id: str = Field(default_factory=lambda: _new_id("whe"))
    tenant_id: str = "default"
    url: str
    # HMAC signing secret. Wrapped so it never leaks via repr/logs/Sentry.
    secret: SecretStr
    # Event types this endpoint subscribes to; ``{"*"}`` means all.
    event_types: set[str] = Field(default_factory=lambda: {WILDCARD_EVENT})
    enabled: bool = True
    description: str | None = None
    # Extra static headers sent with every delivery (e.g. a routing token).
    headers: dict[str, str] = Field(default_factory=dict)
    created_at: float = Field(default_factory=time.time)

    model_config = ConfigDict(extra="forbid")

    def subscribes_to(self, event_type: str) -> bool:
        """Whether this endpoint should receive ``event_type``."""
        return WILDCARD_EVENT in self.event_types or event_type in self.event_types

    def redacted(self) -> dict[str, Any]:
        """Serializable view safe for API responses.

        The signing secret is removed, and so is every header *value* (the
        names stay, with :data:`MASKED_HEADER_VALUE`): a static header is how an
        endpoint carries the receiver's own bearer token, and a
        ``webhooks:read`` holder is not that receiver.
        """
        data = self.model_dump(exclude={"secret"})
        data["headers"] = dict.fromkeys(self.headers, MASKED_HEADER_VALUE)
        data["has_secret"] = True
        return data


class WebhookEvent(BaseModel):
    """An event emitted by the framework, delivered to subscribers."""

    id: str = Field(default_factory=lambda: _new_id("evt"))
    type: str
    tenant_id: str = "default"
    created_at: float = Field(default_factory=time.time)
    data: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(extra="forbid")

    def envelope(self) -> dict[str, Any]:
        """The JSON body delivered to subscribers."""
        return {
            "id": self.id,
            "type": self.type,
            "created_at": self.created_at,
            "tenant_id": self.tenant_id,
            "data": self.data,
        }


class DeliveryStatus(str, Enum):
    """Lifecycle state of a webhook delivery."""

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"


class WebhookDelivery(BaseModel):
    """The record of attempting to deliver an event to an endpoint."""

    id: str = Field(default_factory=lambda: _new_id("whd"))
    endpoint_id: str
    event_id: str
    event_type: str
    tenant_id: str = "default"
    url: str
    status: DeliveryStatus = DeliveryStatus.PENDING
    attempts: int = 0
    last_status_code: int | None = None
    last_error: str | None = None
    created_at: float = Field(default_factory=time.time)
    completed_at: float | None = None
    # The serialized event envelope, retained so a failed delivery can be replayed.
    payload: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(extra="forbid")

    def public_view(self) -> dict[str, Any]:
        """Serializable view safe for API responses.

        ``last_error`` is reduced to what :func:`public_delivery_error` allows,
        so a record stored before the guard's wording moved to the operator log
        does not hand it out when listed or replayed. The stored record itself
        is not changed.
        """
        data = self.model_dump()
        data["last_error"] = public_delivery_error(self.last_error)
        return data
