"""The kinds of event the audit trail records.

Split out of :mod:`baselith.core.observability.audit`, which re-exports it.
"""

from __future__ import annotations

from enum import Enum


class AuditEventType(str, Enum):
    """Types of audit events."""

    # Authentication
    AUTH_LOGIN = "auth.login"
    AUTH_LOGOUT = "auth.logout"
    AUTH_FAILED = "auth.failed"

    # Data access
    DATA_READ = "data.read"
    DATA_WRITE = "data.write"
    DATA_DELETE = "data.delete"

    # API operations
    API_REQUEST = "api.request"
    API_ERROR = "api.error"

    # Agent operations
    AGENT_INVOKE = "agent.invoke"
    AGENT_COMPLETE = "agent.complete"
    AGENT_ERROR = "agent.error"

    # Tool invocations (emitted from the orchestration enforcement chokepoint)
    # TOOL_START: a call that can have an effect was allowed and is about to be made.
    TOOL_START = "tool.start"
    TOOL_INVOKE = "tool.invoke"
    TOOL_BLOCKED = "tool.blocked"
    # First resolution of whether a plugin's tool hooks may read argument and
    # result views (baselith.core.orchestration.hooks); success = granted.
    TOOL_HOOK_GRANT = "tool.hook_grant"

    # Human-in-the-loop: a reviewer approved or denied a paused run. Emitted by
    # baselith.core.orchestration.checkpoint_approvals with the deciding principal.
    APPROVAL_DECISION = "approval.decision"

    # An operator asked to stop a run (live, paused or orphaned). Emitted by
    # baselith.core.orchestration.run_cancel with the authenticated principal.
    RUN_CANCEL = "run.cancel"
    # An operator copied a run's state into a new, not started run. Emitted by
    # POST /runs/{run_id}/fork with the authenticated principal.
    RUN_FORK = "run.fork"
    # An administrator stopped every run, a tenant's or an agent's, or lifted such
    # a stop. Emitted by baselith.core.orchestration.run_stops.
    RUN_STOP = "run.stop"
    # A user added a message to a run they started. Emitted by
    # baselith.core.orchestration.run_messages; never carries the text.
    RUN_MESSAGE = "run.message"

    # Self-modification: any change the system makes to its own future
    # behavior (skill synthesis, prompt tuning, routing overrides).
    SELF_MODIFY_PROPOSE = "self_modify.propose"
    SELF_MODIFY_APPLY = "self_modify.apply"
    SELF_MODIFY_REJECT = "self_modify.reject"
    SELF_MODIFY_ROLLBACK = "self_modify.rollback"

    # Plugin operations
    PLUGIN_LOAD = "plugin.load"
    PLUGIN_UNLOAD = "plugin.unload"
    PLUGIN_ERROR = "plugin.error"

    # Chat operations
    CHAT_REQUEST = "chat.request"
    CHAT_RESPONSE = "chat.response"

    # Admin operations
    ADMIN_ACTION = "admin.action"
    CONFIG_CHANGE = "config.change"

    # Data-subject rights (GDPR Chapter III)
    PRIVACY_EXPORT = "privacy.export"
    PRIVACY_ERASE = "privacy.erase"
    PRIVACY_RECTIFY = "privacy.rectify"
    PRIVACY_RESTRICT = "privacy.restrict"
    PRIVACY_OBJECT = "privacy.object"
    PRIVACY_CONSENT = "privacy.consent"
    PRIVACY_RETENTION = "privacy.retention"
    PRIVACY_REQUEST = "privacy.request"

    # AI transparency (EU AI Act Art. 50)
    TRANSPARENCY_DISCLOSURE = "transparency.disclosure"
    TRANSPARENCY_MARK = "transparency.mark"

    # Regulatory incident reporting (NIS2 Art. 23, DORA Art. 19,
    # AI Act Art. 73, GDPR Art. 33/34)
    INCIDENT_OPEN = "incident.open"
    INCIDENT_MILESTONE = "incident.milestone"
    INCIDENT_CLOSE = "incident.close"

    # AI-system governance (EU AI Act Art. 11/17/27/72)
    COMPLIANCE_REGISTER = "compliance.register"
    COMPLIANCE_ASSESSMENT = "compliance.assessment"

    # Agent-initiated commerce (AP2 payment execution)
    PAYMENT_EXECUTED = "payment.executed"
    PAYMENT_FAILED = "payment.failed"

    # Generic
    CUSTOM = "custom"


__all__ = ["AuditEventType"]
