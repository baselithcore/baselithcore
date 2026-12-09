"""Prometheus metrics for the privacy subsystem.

Kept in a module of their own, like the security middleware's, so the service
and the scheduler share one ``Counter`` (a collector registers once per
process) without importing each other.
"""

from __future__ import annotations

from prometheus_client import Counter

#: Retention sweeps by outcome. ``ok``: every retention provider answered.
#: ``failed``: at least one provider raised, so expired data may remain stored.
#: ``error``: the sweep itself raised before it could report. Alert on anything
#: but ``ok``: a sweep that does nothing silently is the failure this exists for.
PRIVACY_RETENTION_SWEEPS_TOTAL = Counter(
    "mas_privacy_retention_sweeps_total",
    "Retention sweeps by outcome (ok | failed | error).",
    ["outcome"],
)

__all__ = ["PRIVACY_RETENTION_SWEEPS_TOTAL"]
