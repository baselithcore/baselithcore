"""
Prompt registry — versioned storage, label resolution, A/B selection.

The registry holds many versions per prompt name. Callers resolve a prompt by
explicit version, by label (``production`` etc.), or by "latest", then render it
with variables. For experimentation, :meth:`PromptRegistry.select_variant`
deterministically buckets a stable subject (tenant/user/session) across weighted
versions so the same subject always sees the same variant.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Mapping
from typing import Protocol, runtime_checkable

from baselith.core.observability.audit import AuditEventType
from baselith.core.observability.logging import get_logger
from baselith.core.observability.self_modify import audit_self_modification
from baselith.core.prompts.content_audit import refused_overwrite
from baselith.core.prompts.rendering import render_template
from baselith.core.prompts.types import (
    PromptConflictError,
    PromptNotFoundError,
    PromptVersion,
    RenderedPrompt,
)

logger = get_logger(__name__)

# Resolution buckets are taken over this space; mirrors the feature-flag rollout
# hashing so A/B bucketing is consistent across the codebase.
_BUCKET_SPACE = 10_000


@runtime_checkable
class PromptStore(Protocol):
    """Storage interface for prompt versions and labels."""

    def put(self, version: PromptVersion) -> None: ...

    def get(self, name: str, version: str) -> PromptVersion | None: ...

    def versions(self, name: str) -> list[PromptVersion]: ...

    def resolve_label(self, name: str, label: str) -> str | None: ...

    def set_label(self, name: str, label: str, version: str) -> None: ...

    def names(self) -> list[str]: ...

    def labels(self, name: str) -> dict[str, str]: ...


class InMemoryPromptStore:
    """Process-local, thread-safe prompt store (insertion-ordered versions)."""

    def __init__(self) -> None:
        self._versions: dict[str, dict[str, PromptVersion]] = {}
        self._order: dict[str, list[str]] = {}
        self._labels: dict[str, dict[str, str]] = {}
        self._lock = threading.RLock()

    def put(self, version: PromptVersion) -> None:
        with self._lock:
            byver = self._versions.setdefault(version.name, {})
            if version.version not in byver:
                self._order.setdefault(version.name, []).append(version.version)
            byver[version.version] = version
            for label in version.labels:
                self._labels.setdefault(version.name, {})[label] = version.version

    def get(self, name: str, version: str) -> PromptVersion | None:
        return self._versions.get(name, {}).get(version)

    def versions(self, name: str) -> list[PromptVersion]:
        order = self._order.get(name, [])
        byver = self._versions.get(name, {})
        return [byver[v] for v in order if v in byver]

    def resolve_label(self, name: str, label: str) -> str | None:
        return self._labels.get(name, {}).get(label)

    def set_label(self, name: str, label: str, version: str) -> None:
        with self._lock:
            self._labels.setdefault(name, {})[label] = version

    def names(self) -> list[str]:
        """Registered prompt names, in first-registration order."""
        return list(self._versions.keys())

    def labels(self, name: str) -> dict[str, str]:
        """Label → version mapping for ``name`` (empty when none)."""
        return dict(self._labels.get(name, {}))


def _bucket(name: str, subject: str) -> int:
    """Deterministic bucket in ``[0, _BUCKET_SPACE)`` for (name, subject)."""
    digest = hashlib.sha256(f"{name}:{subject}".encode()).hexdigest()
    return int(digest[:8], 16) % _BUCKET_SPACE


class PromptRegistry:
    """Facade over a :class:`PromptStore` with resolution and rendering."""

    def __init__(self, store: PromptStore | None = None) -> None:
        self._store: PromptStore = store or InMemoryPromptStore()

    @property
    def store(self) -> PromptStore:
        return self._store

    def register(
        self,
        name: str,
        template: str,
        *,
        version: str = "1",
        labels: set[str] | None = None,
        description: str | None = None,
        variables: list[str] | None = None,
        metadata: Mapping[str, object] | None = None,
        audit_label_moves: bool = True,
        actor: str | None = None,
    ) -> PromptVersion:
        """Register a prompt version (idempotent for identical content).

        A version registered *with labels* moves those labels to itself. A label
        that already pointed at another version is a promotion like any other,
        and is recorded on the audit trail the way :meth:`promote` records it;
        a label with no previous target (a catalog loaded at boot) is not a
        change of decision and records nothing.

        A version is immutable. Registering ``name@version`` again with the same
        text is a no-op; with different text it is refused, because the text
        behind a version is what every caller that resolves it renders, and a
        label such as ``production`` may point at it. The refusal is recorded
        on the audit trail.

        Args:
            audit_label_moves: ``False`` when the caller records the decision
                itself, so the same change is not written twice (the automatic
                prompt tuner does).
            actor: Who registers, for the audit records (``"system:<component>"``
                for automation). ``None`` takes the user bound to the request.

        Raises:
            PromptConflictError: ``name@version`` exists with a different template.
        """
        pv = PromptVersion(
            name=name,
            version=version,
            template=template,
            labels=set(labels or set()),
            description=description,
            variables=list(variables or []),
            metadata=dict(metadata or {}),
        )
        self.ensure_unchanged(pv, actor=actor, via="register")
        moves = self._label_moves(pv) if audit_label_moves else []
        self._store.put(pv)
        logger.info(
            "prompt_registered",
            extra={"prompt": pv.key(), "labels": sorted(pv.labels)},
        )
        self._audit_label_moves(pv, moves, via="register", actor=actor)
        return pv

    def ensure_unchanged(
        self, pv: PromptVersion, *, actor: str | None, via: str
    ) -> None:
        """Refuse to replace the text behind an existing ``name@version``.

        A re-post with the text it already has passes. One with another text
        changes the system prompt of every caller that resolves the version (a
        ``production`` label may point at it) and is the one write that no
        promotion record would show, so it is refused and the attempt is
        recorded.

        Args:
            pv: The version about to be written.
            actor: Who writes, for the audit record.
            via: The write path (``"register"``, ``"push_version"``).

        Raises:
            PromptConflictError: ``pv.name@pv.version`` exists with a different
                template.
        """
        existing = self._store.get(pv.name, pv.version)
        if existing is None or existing.checksum == pv.checksum:
            return
        refused_overwrite(
            self._store,
            pv.name,
            pv.version,
            existing.checksum,
            pv.checksum,
            actor=actor,
            via=via,
        )
        raise PromptConflictError(
            f"{pv.key()} already exists with different content "
            f"(checksum {existing.checksum}, offered {pv.checksum}); "
            "register the new text under a new version"
        )

    def _label_moves(self, pv: PromptVersion) -> list[tuple[str, str]]:
        """``(label, previous version)`` for each label ``pv`` would move."""
        moves: list[tuple[str, str]] = []
        for label in sorted(pv.labels):
            previous = self._store.resolve_label(pv.name, label)
            if previous is not None and previous != pv.version:
                moves.append((label, previous))
        return moves

    def _audit_label_moves(
        self,
        pv: PromptVersion,
        moves: list[tuple[str, str]],
        *,
        via: str,
        actor: str | None = None,
    ) -> None:
        for label, previous in moves:
            self._audit_label_move(
                pv.name, label, previous, pv.version, actor=actor, reason=None, via=via
            )

    @staticmethod
    def _audit_label_move(
        name: str,
        label: str,
        before: str | None,
        after: str,
        *,
        actor: str | None,
        reason: str | None,
        via: str,
    ) -> None:
        """Record one label move on the audit trail; never raises."""
        try:
            audit_self_modification(
                AuditEventType.SELF_MODIFY_APPLY,
                resource=f"prompt:{name}",
                action="prompt.promote",
                before=before,
                after=after,
                reason=reason or f"label {label!r} moved to version {after}",
                actor=actor,
                details={"label": label, "via": via},
            )
        except Exception:  # silent-ok: audit never blocks a promotion
            logger.debug("prompt_promotion_audit_failed", exc_info=True)

    def get(
        self,
        name: str,
        *,
        version: str | None = None,
        label: str | None = None,
    ) -> PromptVersion:
        """Resolve a prompt by explicit version, label, or latest.

        Precedence: ``version`` > ``label`` > latest registered.
        """
        if version is not None:
            pv = self._store.get(name, version)
            if pv is None:
                raise PromptNotFoundError(f"{name}@{version} not found")
            return pv
        if label is not None:
            resolved = self._store.resolve_label(name, label)
            if resolved is None:
                raise PromptNotFoundError(f"{name} has no version labelled {label!r}")
            pv = self._store.get(name, resolved)
            if pv is None:  # pragma: no cover - label points at a missing version
                raise PromptNotFoundError(
                    f"{name}@{resolved} (label {label!r}) missing"
                )
            return pv
        versions = self._store.versions(name)
        if not versions:
            raise PromptNotFoundError(f"No versions registered for {name!r}")
        return versions[-1]

    def promote(
        self,
        name: str,
        version: str,
        label: str,
        *,
        actor: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Point ``label`` at ``version`` (e.g. promote to ``production``).

        Moving a label changes which prompt every caller that resolves it gets,
        so a promotion that actually changes the label's target is recorded on
        the audit trail (``self_modify.apply``) with the version it replaced.
        Promoting the version already in place writes the label again, as it
        always did, and records nothing: no decision changed.

        Args:
            name: Prompt name.
            version: Version the label should point at.
            label: Label to move (e.g. ``"production"``).
            actor: Who decided, for the audit record: ``"system:<component>"``
                for automation. ``None`` takes the user bound to the request.
            reason: Why, for the audit record.

        Raises:
            PromptNotFoundError: ``name@version`` is not registered.
        """
        if self._store.get(name, version) is None:
            raise PromptNotFoundError(f"{name}@{version} not found")
        previous = self._store.resolve_label(name, label)
        self._store.set_label(name, label, version)
        logger.info(
            "prompt_promoted",
            extra={"prompt": f"{name}@{version}", "label": label},
        )
        if previous == version:
            return
        self._audit_label_move(
            name,
            label,
            previous,
            version,
            actor=actor,
            reason=reason,
            via="promote",
        )

    def list_versions(self, name: str) -> list[PromptVersion]:
        return self._store.versions(name)

    def render(
        self,
        name: str,
        variables: Mapping[str, object] | None = None,
        *,
        version: str | None = None,
        label: str | None = None,
        strict: bool = True,
    ) -> RenderedPrompt:
        """Resolve a prompt and render it with ``variables``.

        Emits a ``prompt.render`` span carrying the rendered prompt's
        identity attributes (``prompt.name`` / ``prompt.version`` /
        ``prompt.checksum``) so downstream LLM spans in the same trace can be
        grouped by prompt version — the foundation of online prompt
        evaluation and A/B analysis.
        """
        pv = self.get(name, version=version, label=label)
        var_map = dict(variables or {})
        text = render_template(pv.template, var_map, strict=strict)
        rendered = RenderedPrompt(
            text=text,
            name=pv.name,
            version=pv.version,
            checksum=pv.checksum,
            variables=var_map,
        )
        from baselith.core.observability import get_tracer

        with get_tracer("prompt-registry").start_span(
            f"prompt.render {pv.name}", attributes=dict(rendered.span_attributes())
        ):
            pass  # marker span: identity attributes only, render is sub-ms
        return rendered

    def select_variant(
        self,
        name: str,
        subject: str,
        weights: Mapping[str, int],
    ) -> PromptVersion:
        """Deterministically choose a version for ``subject`` by weight.

        ``weights`` maps version → relative weight. The same ``(name, subject)``
        always resolves to the same version, so an A/B experiment is stable per
        subject. Raises if no weighted version exists in the store.
        """
        items = [(v, w) for v, w in weights.items() if w > 0]
        if not items:
            raise PromptNotFoundError(f"No weighted variants supplied for {name!r}")
        total = sum(w for _, w in items)
        point = _bucket(name, subject) % total
        cumulative = 0
        chosen = items[-1][0]
        for ver, weight in items:
            cumulative += weight
            if point < cumulative:
                chosen = ver
                break
        pv = self._store.get(name, chosen)
        if pv is None:
            raise PromptNotFoundError(f"{name}@{chosen} (variant) not found")
        return pv


_registry: PromptRegistry | None = None


def get_prompt_registry() -> PromptRegistry:
    """Get or create the global prompt registry.

    On first construction, prompt files under ``BASELITH_PROMPTS_DIR`` (if
    set) are auto-loaded, so deployments make their prompt catalog available
    process-wide without wiring code.
    """
    global _registry
    if _registry is None:
        _registry = PromptRegistry()
        import os

        prompts_dir = os.getenv("BASELITH_PROMPTS_DIR", "").strip()
        if prompts_dir:
            from baselith.core.prompts.loader import load_prompts_from_dir

            load_prompts_from_dir(_registry, prompts_dir)
    return _registry
