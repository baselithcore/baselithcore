"""
Data-subject service — orchestrates export, erasure, and retention.

Aggregates every registered :class:`~baselith.core.privacy.provider.DataProvider`. Each
operation emits an audit log line (``AUDIT | PRIVACY | …``) so data-subject
requests are traceable for compliance. Providers are isolated: one failing
provider is recorded and does not abort the others.
"""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping
from typing import Any

from baselith.core.observability.audit import AuditEventType, get_audit_logger
from baselith.core.observability.logging import get_logger
from baselith.core.privacy._metrics import PRIVACY_RETENTION_SWEEPS_TOTAL
from baselith.core.privacy.holds import active_holds
from baselith.core.privacy.provider import (
    DataProviderRegistry,
    RectificationProvider,
    RestrictionProvider,
    RetentionProvider,
    ScopedExportProvider,
    ScopedRectificationProvider,
)
from baselith.core.privacy.types import (
    ErasureReport,
    ObjectionOutcome,
    ObjectionRecord,
    RectificationReport,
    RestrictionReport,
    RetentionReport,
    SubjectExport,
)

logger = get_logger(__name__)


class DataSubjectService:
    """Export, erase, and apply retention across all data providers."""

    def __init__(self, registry: DataProviderRegistry | None = None) -> None:
        self._registry = registry or DataProviderRegistry()

    @property
    def registry(self) -> DataProviderRegistry:
        return self._registry

    async def export_subject(self, subject_id: str) -> SubjectExport:
        """Aggregate every provider's data for ``subject_id`` (right to access)."""
        bundle = SubjectExport(subject_id=subject_id)
        for provider in self._registry.all():
            try:
                bundle.data[provider.name] = await provider.export(subject_id)
            except Exception as exc:
                logger.error(
                    "privacy_export_provider_failed",
                    extra={"provider": provider.name, "error": str(exc)},
                )
                bundle.data[provider.name] = {"error": "export_failed"}
        logger.info(
            "AUDIT | PRIVACY | subject export | subject=%s providers=%d",
            subject_id,
            len(bundle.data),
        )
        await get_audit_logger().log(
            AuditEventType.PRIVACY_EXPORT,
            resource=subject_id,
            action="export",
            details={"providers": sorted(bundle.data)},
        )
        return bundle

    async def export_subject_scoped(
        self,
        subject_id: str,
        *,
        tenant_id: str,
        categories: Collection[str] | None = None,
    ) -> SubjectExport:
        """Aggregate what each provider holds for ``subject_id`` in ``tenant_id`` only.

        For an institution answering a request about its own records: a provider
        that cannot limit its export to one tenant is not asked (it would hand
        over the other institutions' records too) and is listed in
        :attr:`SubjectExport.skipped`, so the gap is visible instead of reading
        as "nothing held".
        """
        bundle = SubjectExport(subject_id=subject_id)
        for provider in self._registry.all():
            if not isinstance(provider, ScopedExportProvider):
                bundle.skipped.append(provider.name)
                continue
            try:
                bundle.data[provider.name] = await provider.export_scoped(
                    subject_id, tenant_id=tenant_id, categories=categories
                )
            except Exception as exc:
                logger.error(
                    "privacy_export_provider_failed",
                    extra={"provider": provider.name, "error": type(exc).__name__},
                )
                bundle.data[provider.name] = {"error": "export_failed"}
        await get_audit_logger().log(
            AuditEventType.PRIVACY_EXPORT,
            tenant_id=tenant_id,
            resource=subject_id,
            action="export_scoped",
            details={
                "providers": sorted(bundle.data),
                "skipped": sorted(bundle.skipped),
                "categories": sorted(categories) if categories is not None else None,
            },
        )
        return bundle

    async def erase_subject(self, subject_id: str) -> ErasureReport:
        """Erase ``subject_id`` from every provider (right to erasure).

        A destruction hold on the subject stops the erasure before any provider
        is reached: the report names the holds and the request stays open until
        they are released. When the holds cannot be read the erasure stops the
        same way -- not knowing whether a request is open is not a reason to
        destroy what it is about.
        """
        report = ErasureReport(subject_id=subject_id)
        holds = await active_holds(subject_id=subject_id)
        if holds.unavailable or holds.holds:
            report.held = list(holds.hold_ids)
            report.hold_check_failed = holds.unavailable
            logger.warning(
                "AUDIT | PRIVACY | subject erasure DEFERRED | subject=%s holds=%d "
                "hold_check_failed=%s",
                subject_id,
                len(report.held),
                holds.unavailable,
            )
            await get_audit_logger().log(
                AuditEventType.PRIVACY_ERASE,
                resource=subject_id,
                action="erase_deferred",
                success=False,
                details={
                    "held": list(report.held),
                    "hold_check_failed": report.hold_check_failed,
                },
            )
            return report
        for provider in self._registry.all():
            try:
                report.erased[provider.name] = await provider.erase(subject_id)
            except Exception as exc:
                logger.error(
                    "privacy_erase_provider_failed",
                    extra={"provider": provider.name, "error": str(exc)},
                )
                report.failed.append(provider.name)
        logger.info(
            "AUDIT | PRIVACY | subject erasure | subject=%s removed=%d failed=%s",
            subject_id,
            report.total,
            ",".join(report.failed) or "-",
        )
        await get_audit_logger().log(
            AuditEventType.PRIVACY_ERASE,
            resource=subject_id,
            action="erase",
            details={
                "erased": dict(report.erased),
                "total": report.total,
                "failed": list(report.failed),
            },
        )
        return report

    async def rectify_subject(
        self, subject_id: str, corrections: dict[str, Any]
    ) -> RectificationReport:
        """Correct inaccurate personal data across providers (Art. 16).

        Providers that hold data but cannot rectify it are reported in
        ``unsupported`` rather than skipped silently: Art. 19 obliges the
        controller to communicate a rectification to each recipient, which it
        cannot do for a store it does not know failed.
        """
        report = RectificationReport(subject_id=subject_id, corrections=corrections)
        for provider in self._registry.all():
            if not isinstance(provider, RectificationProvider):
                report.unsupported.append(provider.name)
                continue
            try:
                report.rectified[provider.name] = await provider.rectify(
                    subject_id, corrections
                )
            except Exception as exc:
                logger.error(
                    "privacy_rectify_provider_failed",
                    extra={"provider": provider.name, "error": str(exc)},
                )
                report.rectified[provider.name] = 0
                report.failed.append(provider.name)
        logger.info(
            "AUDIT | PRIVACY | subject rectification | subject=%s changed=%d "
            "unsupported=%d failed=%d",
            subject_id,
            report.total,
            len(report.unsupported),
            len(report.failed),
        )
        await get_audit_logger().log(
            AuditEventType.PRIVACY_RECTIFY,
            resource=subject_id,
            action="rectify",
            details={
                "fields": sorted(corrections),
                "rectified": dict(report.rectified),
                "unsupported": report.unsupported,
                "failed": report.failed,
            },
        )
        return report

    async def rectify_subject_scoped(
        self,
        subject_id: str,
        corrections: Mapping[str, dict[str, Any]],
        *,
        tenant_id: str,
    ) -> RectificationReport:
        """Apply corrections an institution decided for its own records.

        ``corrections`` maps a provider name to the change that provider
        understands (a record and what is wrong with it), so a decision about one
        record in one plugin reaches that plugin and nothing else. Only the
        providers named are addressed; the others are not "unsupported", they are
        simply not part of the decision.

        A named provider that is not registered, or that cannot limit itself to
        a tenant, is listed in ``unsupported`` (the change was *not* made); one
        that raised is listed in ``failed``. Neither is reported as a count of
        zero, because "nothing needed changing" and "could not change it" are
        different answers to the person who asked.
        """
        report = RectificationReport(
            subject_id=subject_id,
            corrections={name: dict(change) for name, change in corrections.items()},
        )
        for name, change in corrections.items():
            provider = self._registry.get(name)
            if not isinstance(provider, ScopedRectificationProvider):
                report.unsupported.append(name)
                continue
            try:
                report.rectified[name] = await provider.rectify_scoped(
                    subject_id, dict(change), tenant_id=tenant_id
                )
            except Exception as exc:
                logger.error(
                    "privacy_rectify_provider_failed",
                    extra={"provider": name, "error": type(exc).__name__},
                )
                report.failed.append(name)
        logger.info(
            "AUDIT | PRIVACY | subject rectification (scoped) | subject=%s tenant=%s "
            "changed=%d unsupported=%d failed=%d",
            subject_id,
            tenant_id,
            report.total,
            len(report.unsupported),
            len(report.failed),
        )
        await get_audit_logger().log(
            AuditEventType.PRIVACY_RECTIFY,
            tenant_id=tenant_id,
            resource=subject_id,
            action="rectify_scoped",
            # Field names only: a corrected value is the personal data itself.
            details={
                "providers": {n: sorted(c) for n, c in corrections.items()},
                "rectified": dict(report.rectified),
                "unsupported": report.unsupported,
                "failed": report.failed,
            },
        )
        return report

    async def restrict_subject(
        self, subject_id: str, *, restricted: bool = True
    ) -> RestrictionReport:
        """Restrict (or release) processing for a subject (Art. 18).

        Restriction is not erasure — the data stays, but providers that honour
        the flag must stop processing beyond storage.
        """
        report = RestrictionReport(subject_id=subject_id, restricted=restricted)
        for provider in self._registry.all():
            if not isinstance(provider, RestrictionProvider):
                report.unsupported.append(provider.name)
                continue
            try:
                report.affected[provider.name] = await provider.restrict(
                    subject_id, restricted
                )
            except Exception as exc:
                logger.error(
                    "privacy_restrict_provider_failed",
                    extra={"provider": provider.name, "error": str(exc)},
                )
                report.affected[provider.name] = 0
        logger.info(
            "AUDIT | PRIVACY | subject restriction | subject=%s restricted=%s affected=%d",
            subject_id,
            restricted,
            report.total,
        )
        await get_audit_logger().log(
            AuditEventType.PRIVACY_RESTRICT,
            resource=subject_id,
            action="restrict" if restricted else "release",
            details={
                "restricted": restricted,
                "affected": dict(report.affected),
                "unsupported": report.unsupported,
            },
        )
        return report

    async def record_objection(
        self,
        subject_id: str,
        *,
        processing: str = "",
        direct_marketing: bool = False,
        override_grounds: str | None = None,
    ) -> ObjectionRecord:
        """Record an Art. 21 objection and apply its outcome.

        An objection to **direct marketing** (Art. 21(2)/(3)) is absolute: it is
        always upheld and processing is restricted, whatever grounds are passed.
        For other processing, ``override_grounds`` may be supplied to record the
        compelling legitimate grounds of Art. 21(1); without them the objection
        is upheld and processing restricted.
        """
        absolute = direct_marketing
        upheld = absolute or not override_grounds
        record = ObjectionRecord(
            subject_id=subject_id,
            processing=processing,
            direct_marketing=direct_marketing,
            outcome=(
                ObjectionOutcome.UPHELD if upheld else ObjectionOutcome.OVERRIDDEN
            ),
            override_grounds=None if absolute else override_grounds,
        )
        if absolute and override_grounds:
            logger.warning(
                "AUDIT | PRIVACY | objection override ignored | subject=%s "
                "(Art. 21(2)/(3): a direct-marketing objection admits no override)",
                subject_id,
            )
        if upheld:
            record.restriction = await self.restrict_subject(subject_id)
        record.resolved_at = time.time()
        logger.info(
            "AUDIT | PRIVACY | subject objection | subject=%s outcome=%s marketing=%s",
            subject_id,
            record.outcome.value,
            direct_marketing,
        )
        await get_audit_logger().log(
            AuditEventType.PRIVACY_OBJECT,
            resource=subject_id,
            action="object",
            success=upheld,
            details={
                "processing": processing,
                "direct_marketing": direct_marketing,
                "outcome": record.outcome.value,
                "override_grounds": record.override_grounds,
            },
        )
        return record

    async def purge_expired(self, older_than_seconds: int) -> RetentionReport:
        """Run a retention sweep across providers that support purging.

        Deployment-wide by nature: it deletes expired rows of every tenant, so
        the caller must already be entitled to that and, under row-level
        security, run it inside ``system_tenant_scope`` (the scheduler and the
        platform-gated route do).

        A provider that raises does not stop the others, but it is never
        reported as having purged nothing: it lands in
        :attr:`RetentionReport.failed`, the sweep is logged at error level,
        audited as unsuccessful and counted as ``failed``.
        """
        report = RetentionReport(older_than_seconds=older_than_seconds)
        for provider in self._registry.all():
            if not isinstance(provider, RetentionProvider):
                continue
            try:
                report.purged[provider.name] = await provider.purge_expired(
                    older_than_seconds
                )
            except Exception as exc:
                report.failed[provider.name] = type(exc).__name__
                logger.error(
                    "privacy_purge_provider_failed",
                    extra={"provider": provider.name, "error": str(exc)},
                )
        PRIVACY_RETENTION_SWEEPS_TOTAL.labels(
            outcome="ok" if report.complete else "failed"
        ).inc()
        if report.complete:
            logger.info(
                "AUDIT | PRIVACY | retention sweep | older_than=%ds purged=%d",
                older_than_seconds,
                report.total,
            )
        else:
            logger.error(
                "AUDIT | PRIVACY | retention sweep FAILED | older_than=%ds "
                "purged=%d failed=%s (expired data may remain stored)",
                older_than_seconds,
                report.total,
                ",".join(sorted(report.failed)),
            )
        await get_audit_logger().log(
            AuditEventType.PRIVACY_RETENTION,
            action="retention_sweep",
            success=report.complete,
            details={
                "older_than_seconds": older_than_seconds,
                "purged": dict(report.purged),
                "total": report.total,
                "failed": dict(report.failed),
            },
        )
        return report


_registry = DataProviderRegistry()
_service: DataSubjectService | None = None


def register_data_provider(provider) -> None:  # type: ignore[no-untyped-def]
    """Register a global data provider (subsystems call this at startup)."""
    _registry.register(provider)


def get_data_subject_service() -> DataSubjectService:
    """Get or create the global data-subject service over the shared registry."""
    global _service
    if _service is None:
        _service = DataSubjectService(_registry)
    return _service
