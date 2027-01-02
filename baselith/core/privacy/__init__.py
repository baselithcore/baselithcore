"""
Privacy / data-subject-request (DSR) framework.

Aggregates personal data across registered providers to satisfy the GDPR
Chapter III rights — access and portability (Art. 15/20), rectification
(Art. 16), erasure (Art. 17), restriction (Art. 18) and objection (Art. 21) —
plus storage limitation (Art. 5(1)(e)) and consent proof (Art. 7).

Subsystems register a :class:`~baselith.core.privacy.provider.DataProvider`; the
:class:`~baselith.core.privacy.service.DataSubjectService` does the rest. Rectification
and restriction are *optional extensions* checked at runtime, so an existing
provider keeps working unchanged and simply reports as unsupported for those
rights instead of failing.
"""

from baselith.core.privacy.automated_decisions import (
    Art22Ground,
    AutomatedDecisionActivity,
    AutomatedDecisionRegistry,
    AutomatedDecisionStore,
    InMemoryAutomatedDecisionStore,
    SQLiteAutomatedDecisionStore,
    get_automated_decision_registry,
    reset_automated_decision_registry,
)
from baselith.core.privacy.consent import (
    ConsentRecord,
    ConsentService,
    ConsentStore,
    InMemoryConsentStore,
    SQLiteConsentStore,
    get_consent_service,
    reset_consent_service,
)
from baselith.core.privacy.holds import (
    DestructionHold,
    HoldQuery,
    HoldReport,
    HoldStatus,
    HoldsUnavailableError,
    active_holds,
    held_keys,
    register_hold_source,
    registered_hold_sources,
    unregister_hold_source,
)
from baselith.core.privacy.postgres import PostgresDataProvider
from baselith.core.privacy.provider import (
    DataProvider,
    DataProviderRegistry,
    DictDataProvider,
    RectificationProvider,
    RestrictionProvider,
    RetentionProvider,
    ScopedExportProvider,
    ScopedRectificationProvider,
)
from baselith.core.privacy.request_service import (
    DsrRequestService,
    get_dsr_request_service,
    reset_dsr_request_service,
)
from baselith.core.privacy.requests import (
    DsrRequest,
    DsrRequestError,
    DsrRequestNotFoundError,
    DsrRequestStatus,
    DsrRequestType,
    InMemoryDsrRequestStore,
    SQLiteDsrRequestStore,
)
from baselith.core.privacy.scheduler import RetentionScheduler
from baselith.core.privacy.service import (
    DataSubjectService,
    get_data_subject_service,
    register_data_provider,
)
from baselith.core.privacy.types import (
    ErasureReport,
    ObjectionOutcome,
    ObjectionRecord,
    PrivacyError,
    RectificationReport,
    RestrictionReport,
    RetentionReport,
    SubjectExport,
)

__all__ = [
    "Art22Ground",
    "AutomatedDecisionActivity",
    "AutomatedDecisionRegistry",
    "AutomatedDecisionStore",
    "ConsentRecord",
    "ConsentService",
    "ConsentStore",
    "DataProvider",
    "DataProviderRegistry",
    "DataSubjectService",
    "DestructionHold",
    "DictDataProvider",
    "ErasureReport",
    "HoldQuery",
    "HoldReport",
    "HoldStatus",
    "HoldsUnavailableError",
    "InMemoryAutomatedDecisionStore",
    "InMemoryConsentStore",
    "ObjectionOutcome",
    "ObjectionRecord",
    "PostgresDataProvider",
    "PrivacyError",
    "RectificationProvider",
    "RectificationReport",
    "RestrictionProvider",
    "RestrictionReport",
    "RetentionProvider",
    "RetentionReport",
    "RetentionScheduler",
    "ScopedExportProvider",
    "ScopedRectificationProvider",
    "SQLiteAutomatedDecisionStore",
    "SQLiteConsentStore",
    "SubjectExport",
    "active_holds",
    "get_automated_decision_registry",
    "get_consent_service",
    "DsrRequest",
    "DsrRequestError",
    "DsrRequestNotFoundError",
    "DsrRequestService",
    "DsrRequestStatus",
    "DsrRequestType",
    "InMemoryDsrRequestStore",
    "SQLiteDsrRequestStore",
    "get_dsr_request_service",
    "reset_dsr_request_service",
    "get_data_subject_service",
    "held_keys",
    "register_data_provider",
    "register_hold_source",
    "registered_hold_sources",
    "reset_automated_decision_registry",
    "reset_consent_service",
    "unregister_hold_source",
]
