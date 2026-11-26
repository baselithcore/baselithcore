"""A logging filter that masks the URLs HTTP client libraries write.

``httpx`` logs every request at INFO as ``HTTP Request: POST <full url> ...``,
the URL passed as a ``%s`` argument. A secret in that URL - userinfo, a
``?token=`` query, a capability path segment - would land in the log as is.
:class:`UrlMaskingFilter` rewrites the formatted message through
:func:`~baselith.core.observability.url_masking.mask_urls_in_text` before any
handler sees it; :func:`install_url_masking_filter` mounts it on the client
libraries' loggers. It is cheap (the expression runs only when the formatted
message contains ``://``), idempotent, and never raises: a record it cannot
mask is withheld rather than written raw.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Final

from baselith.core.observability.url_masking import mask_urls_in_text

__all__ = ["HTTP_CLIENT_LOGGERS", "UrlMaskingFilter", "install_url_masking_filter"]

#: The loggers whose records carry request URLs. A logger filter applies only
#: to records created on that very logger, so the ``httpcore`` children are
#: named one by one.
HTTP_CLIENT_LOGGERS: Final = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)

_MASKED_FLAG: Final = "_baselith_urls_masked"
_WITHHELD: Final = "[log message withheld: its URLs could not be masked]"


class UrlMaskingFilter(logging.Filter):
    """Mask every URL in a record's formatted message; never drops a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite ``record`` in place when its message holds a URL."""
        if getattr(record, _MASKED_FLAG, False):
            return True
        try:
            message = record.getMessage()
            if "://" in message:
                masked = mask_urls_in_text(message)
                if masked != message:
                    record.msg, record.args = masked, ()
        except Exception:  # silent-ok: fail closed, the record is kept masked
            record.msg, record.args = _WITHHELD, ()
        setattr(record, _MASKED_FLAG, True)
        return True


def install_url_masking_filter(
    names: Iterable[str] = HTTP_CLIENT_LOGGERS,
) -> None:
    """Mount one :class:`UrlMaskingFilter` on each named logger, once.

    Safe to call any number of times: a logger that already carries the
    filter is left alone.

    Args:
        names: Logger names; defaults to :data:`HTTP_CLIENT_LOGGERS`.
    """
    for name in names:
        target = logging.getLogger(name)
        if not any(isinstance(f, UrlMaskingFilter) for f in target.filters):
            target.addFilter(UrlMaskingFilter())
