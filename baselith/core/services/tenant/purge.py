"""Tenant data purge — GDPR right-to-be-forgotten.

Deletes every row scoped to a tenant across **all** public tables that carry a
``tenant_id`` column — core (``interactions``/``feedback``) and any plugin store
(any plugin's own tables). The table set is discovered dynamically from
``information_schema`` so no hand-maintained list can drift out of date.

Foreign keys are handled by a **fixpoint** loop: a table whose delete fails
because a not-yet-purged child still references it is retried on the next pass,
until no further progress is made. The pool is autocommit, so a failed delete
never poisons later statements.

**Erasure must never quietly do nothing.** A purge runs as the ``system``
tenant, and ``DELETE`` is governed by a row-level-security policy's ``USING``
clause: rows the policy hides are not *refused*, they are simply not there, so
the statement reports ``0`` and the caller sees an erasure that "succeeded"
having deleted nothing. Migration ``010_system_tenant_rls_exemption`` is what
makes those rows visible to the system identity.

:func:`assert_purge_visible` is what refuses to let a blocked purge look like a
completed one. It works by **counting the rows under the target tenant's own
identity** before deleting them under ``system``: that count is taken by the one
session every ordinary policy is guaranteed to show those rows to, so
``expected > 0`` with ``deleted == 0`` is conclusive — the rows exist and the
maintenance identity could not reach them.

An earlier version asked the catalogue instead, checking that each table's
policy expression mentioned the system tenant. That was wrong for the input this
module actually has. It is applied to the tables discovered from
``information_schema``, which by design includes arbitrary plugin stores whose
policies this repository never wrote; and even on core's own tables a policy
reading ``… AND kind <> 'system'`` or a split ``FOR SELECT`` / ``FOR DELETE``
pair satisfies a substring test while the ``DELETE`` still removes nothing.
Counting observes the outcome rather than guessing at it from the schema.

**A destruction hold stops the whole purge.** Most tables have no column for the
person a hold is about, and a tenant half erased around one person is not what was
asked for. So while the tenant has any hold
(:mod:`baselith.core.privacy.holds`), or when the holds cannot be read, nothing is
deleted and :class:`TenantPurgeHeldError` says so.
"""

from __future__ import annotations

from typing import Any

from baselith.core.context import reset_tenant_context, set_tenant_context
from baselith.core.db import connection as db_connection
from baselith.core.db.batched_delete import delete_in_batches
from baselith.core.db.connection import get_async_cursor, system_tenant_scope
from baselith.core.observability.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "TenantPurgeBlockedError",
    "TenantPurgeHeldError",
    "TenantPurgeResult",
    "assert_purge_visible",
    "purge_tenant_data",
    "tenant_scoped_tables",
]


class TenantPurgeBlockedError(RuntimeError):
    """The database hid the rows a purge was meant to delete.

    Raised instead of returning a row count of zero that cannot be trusted. The
    usual remedy is to apply migration ``010_system_tenant_rls_exemption``, which
    extends each ``tenant_isolation`` policy to admit the ``system`` tenant; a
    deployment with hand-written policies on plugin tables has to extend those
    itself, or grant the maintenance role ``BYPASSRLS``.

    A blocked purge is **partial**, so the exception carries what actually
    happened: an erasure that deleted four tables and was then blocked on the
    fifth is a different operational situation from one that deleted nothing,
    and a caller that can only report "it failed" forces someone to go and look.

    Attributes:
        purged: ``{table: rows_deleted}`` for the tables completed before the
            block — the same map a successful call returns.
        pending: Tables never attempted, or attempted and deferred by the
            foreign-key fixpoint loop. Re-running the purge after fixing the
            policy is safe: the deletes are idempotent.
        unreachable: Stores the purge never reads in this deployment, with the
            reason (see :class:`TenantPurgeResult`).
    """

    def __init__(
        self,
        message: str,
        *,
        purged: dict[str, int] | None = None,
        pending: list[str] | None = None,
        unreachable: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.purged: dict[str, int] = dict(purged or {})
        self.pending: list[str] = list(pending or [])
        self.unreachable: dict[str, str] = dict(unreachable or {})


class TenantPurgeHeldError(TenantPurgeBlockedError):
    """A destruction hold covers the tenant, or the holds could not be read.

    Nothing was deleted: ``purged`` is empty and ``pending`` names everything. Run
    the purge again once the holds are released.

    Attributes:
        hold_ids: The holds found, empty when they could not be read.
    """

    hold_ids: tuple[str, ...] = ()


class TenantPurgeResult(dict[str, int]):
    """``{table: rows_deleted}``, plus the stores the purge did not reach.

    A plain ``dict`` to every existing caller (it serialises, compares and
    iterates as the table map always did); ``unreachable`` is the addition:
    ``{store: reason}`` for each store this deployment runs that the purge does
    not read (a SQLite checkpoint file, the consent log, the audit trail,
    per-process caches). An empty map means nothing this module knows of was
    missed; it is not a claim about stores it has never heard of.
    """

    unreachable: dict[str, str]

    def __init__(
        self,
        deleted: dict[str, int] | None = None,
        unreachable: dict[str, str] | None = None,
    ) -> None:
        super().__init__(deleted or {})
        self.unreachable = dict(unreachable or {})

    def to_dict(self) -> dict[str, Any]:
        """Both halves, for a report: ``{"deleted": ..., "unreachable": ...}``."""
        return {"deleted": dict(self), "unreachable": dict(self.unreachable)}


def _rls_enabled() -> bool:
    """Whether row-level security is switched on for this deployment.

    Read through the module object so a test (and an operator reading the code)
    sees one source of truth. Unlike the CLI's copy in ``baselith.core.cli.handlers`` this
    needs no guarded lazy import: nothing in this module can run without
    ``baselith.core.db.connection`` already imported at the top.
    """
    return bool(db_connection.DB_RLS_ENABLED)


async def _rows_visible_to_tenant(table: str, tenant_id: str) -> int:
    """Count *tenant_id*'s rows in *table*, bound as that tenant.

    The session identity is the tenant being erased, so an ordinary
    ``tenant_id = current_setting(...)`` policy — the shape every core table and
    every conventional plugin store uses — shows exactly these rows. That is what
    makes the number a *floor* on what a correctly configured purge must delete.

    Args:
        table: A tenant-scoped table, from ``information_schema``.
        tenant_id: The tenant being erased.

    Returns:
        The number of rows the tenant itself can see, or ``0`` when the count
        could not be taken (a table the role cannot read at all, for instance —
        that is not evidence of hiding, so it must not block the purge).
    """
    token = set_tenant_context(tenant_id)
    try:
        async with get_async_cursor() as cur:
            # Same quoting rule as the DELETE below: the identifier comes from
            # information_schema, the value is parameterised.
            await cur.execute(
                f'SELECT count(*) FROM "{table}" WHERE tenant_id = %s',  # noqa: S608  # nosec B608
                (tenant_id,),
            )
            row = await cur.fetchone()
        return int(row[0]) if row else 0
    except Exception as exc:
        logger.debug("Tenant purge pre-count unavailable for %s: %s", table, exc)
        return 0
    finally:
        reset_tenant_context(token)


def assert_purge_visible(
    table: str, tenant_id: str, *, expected: int, deleted: int
) -> None:
    """Refuse to report a blocked erasure as a completed one.

    ``expected`` rows existed a moment ago, seen by the tenant's own session;
    ``deleted`` is what the ``DELETE`` under the maintenance identity actually
    removed. Rows present and none removed means the policy hid them from
    ``system``, and the caller has no other way to tell that from "there was
    nothing left to erase" — both are ``0``.

    Args:
        table: The table just purged.
        tenant_id: The tenant being erased.
        expected: Rows visible to the tenant before the delete.
        deleted: Rows the delete reported.

    Raises:
        TenantPurgeBlockedError: Rows existed and none were removed.
    """
    if expected <= 0 or deleted > 0:
        return
    raise TenantPurgeBlockedError(
        f"Purging tenant '{tenant_id}' removed 0 of {expected} row(s) from "
        f"'{table}': the maintenance identity cannot see them, so the erasure "
        "did not happen. Apply migration 010_system_tenant_rls_exemption, extend "
        f"that table's row-level-security policy to admit the '{tenant_id}' "
        "rows for maintenance, or grant the maintenance role BYPASSRLS."
    )


async def tenant_scoped_tables() -> list[str]:
    """Public tables that carry a ``tenant_id`` column.

    Runs inside :func:`baselith.core.db.connection.system_tenant_scope`: reading the
    catalogue is maintenance work with no request behind it, and under
    ``DB_RLS_ENABLED`` an unbound tenant is refused rather than degraded.
    """
    with system_tenant_scope():
        async with get_async_cursor() as cur:
            await cur.execute(
                "SELECT table_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND column_name = 'tenant_id' "
                "ORDER BY table_name"
            )
            rows = await cur.fetchall()
    return [r[0] for r in rows]


def _unreachable_stores() -> dict[str, str]:
    """:func:`~purge_stores.unreachable_stores`, which must never break an erasure.

    The report is advice about what the purge does not read. If the
    configuration it is derived from cannot be read, the purge still runs and
    the report says it could not be made, which is itself the honest answer.
    """
    from baselith.core.services.tenant.purge_stores import unreachable_stores

    try:
        return unreachable_stores()
    except Exception as exc:
        logger.warning("Tenant purge could not list its unreached stores: %s", exc)
        return {
            "unknown": f"the deployment's stores could not be listed ({type(exc).__name__})"
        }


async def _refuse_while_held(tenant_id: str, *, include_stores: bool) -> None:
    """Raise :class:`TenantPurgeHeldError` unless nothing of the tenant is held."""
    from baselith.core.privacy.holds import active_holds

    report = await active_holds(tenant_id=tenant_id)
    if not report.holds and not report.unavailable:
        return
    if report.unavailable:
        reason = "its destruction holds could not be read"
    else:
        reason = f"it has destruction holds ({', '.join(report.hold_ids)})"
    logger.error("Tenant %s not purged, nothing deleted: %s", tenant_id, reason)
    pending = await tenant_scoped_tables()
    error = TenantPurgeHeldError(
        f"Tenant '{tenant_id}' was not purged and nothing was deleted: {reason}.",
        pending=[*pending, "vectorstore"] if include_stores else pending,
        unreachable=_unreachable_stores(),
    )
    error.hold_ids = report.hold_ids
    raise error


async def purge_tenant_data(
    tenant_id: str, *, include_stores: bool = True
) -> TenantPurgeResult:
    """Delete all rows scoped to ``tenant_id`` across every tenant-scoped table.

    Returns a ``{table: rows_deleted}`` map (a :class:`TenantPurgeResult`, which
    also names in ``.unreachable`` the stores this deployment runs that the purge
    does not read). Idempotent (a second call deletes nothing). Tenant-scoped
    data only — the tenant entity row (``auth_tenants``) and membership are
    owned by the consuming application's tenant lifecycle.

    With ``include_stores`` (the default) the tenant's vector points and Redis
    cache keyspace are erased too, after the tables — see
    :func:`baselith.core.services.tenant.purge_stores.purge_tenant_stores`. A vector
    store that could not be purged blocks the erasure (raised as
    :class:`TenantPurgeBlockedError` with ``pending=["vectorstore"]``); a cache
    failure is only logged, since every cached entry expires on its TTL.

    Runs inside :func:`baselith.core.db.connection.system_tenant_scope`. A purge is
    cross-tenant by construction — it deletes *another* tenant's rows — so it
    cannot be attributed to the tenant being erased, and under
    ``DB_RLS_ENABLED`` an unbound caller is refused outright. ``system`` is the
    identity a deployment grants the privileges this work needs.

    Raises:
        TenantPurgeHeldError: The tenant has a destruction hold, or the holds
            could not be read. Checked first: nothing was deleted.
        TenantPurgeBlockedError: A table held rows the tenant itself can see and
            the delete removed none of them, so the reported ``0`` would be an
            erasure that did not happen (see :func:`assert_purge_visible`). The
            purge is then **partial** — tables completed before the block stay
            deleted — and the exception carries ``purged`` and ``pending`` so the
            caller can report what happened rather than a bare failure. Fix the
            policy and re-run: every delete here is idempotent.
    """
    await _refuse_while_held(tenant_id, include_stores=include_stores)
    deleted: dict[str, int] = {}
    unreachable = _unreachable_stores()
    verify = _rls_enabled()
    with system_tenant_scope():
        tables = await tenant_scoped_tables()
        pending = set(tables)
        progress = True
        while pending and progress:
            progress = False
            for table in sorted(pending):
                # Taken before the delete and outside the try, as the tenant
                # rather than as ``system``: after the fact there is nothing left
                # to count, and a count under the maintenance identity would be
                # hidden by the very policy this is trying to detect.
                expected = (
                    await _rows_visible_to_tenant(table, tenant_id) if verify else 0
                )
                try:
                    # Bounded batches, one commit each: a tenant with a large
                    # history would otherwise run one delete past
                    # ``DB_STATEMENT_TIMEOUT_MS``, be cancelled, and report the
                    # table as stuck. ``table`` comes from information_schema
                    # (trusted) and is quoted as an identifier; the value is
                    # parameterised. Rows are picked by physical address so the
                    # statement needs no knowledge of the table's key; the
                    # ``tenant_id`` check is repeated on the outer delete.
                    # Counts are taken per committed batch, so a failure part-way
                    # (a foreign key retried below) still reports what was erased.
                    before = deleted.get(table, 0)

                    def _count(n: int, _table: str = table) -> None:
                        deleted[_table] = deleted.get(_table, 0) + n

                    await delete_in_batches(
                        f'DELETE FROM "{table}" WHERE tenant_id = %s AND ctid = ANY('  # noqa: S608  # nosec B608
                        f'ARRAY(SELECT ctid FROM "{table}" WHERE tenant_id = %s LIMIT %s))',
                        (tenant_id, tenant_id),
                        progress=_count,
                        cursor_factory=get_async_cursor,
                    )
                    # A table that matched nothing is still reported, as 0.
                    deleted[table] = deleted.get(table, 0)
                    removed = deleted[table] - before
                except Exception as exc:
                    logger.debug("Tenant purge retry for %s: %s", table, exc)
                    continue
                # Checked before the table leaves ``pending``, and outside the
                # broad handler above: a block is not a foreign-key deferral to
                # retry, and reporting it as pending is what makes the partial
                # outcome readable — ``pending`` means "not erased".
                try:
                    assert_purge_visible(
                        table, tenant_id, expected=expected, deleted=removed
                    )
                except TenantPurgeBlockedError as exc:
                    # Carry the partial outcome out with the failure. Without
                    # it the map of what WAS erased dies with the exception and
                    # the caller can only say "it failed".
                    exc.purged = dict(deleted)
                    exc.pending = sorted(pending)
                    exc.unreachable = dict(unreachable)
                    raise
                pending.discard(table)
                progress = True
    if pending:
        logger.warning(
            "Tenant %s purge incomplete; tables still pending: %s",
            tenant_id,
            sorted(pending),
        )
    if unreachable:
        logger.warning(
            "Tenant %s purge does not reach: %s", tenant_id, sorted(unreachable)
        )
    if include_stores:
        await _purge_stores(tenant_id, deleted, sorted(pending), unreachable)
    return TenantPurgeResult(deleted, unreachable)


async def _purge_stores(
    tenant_id: str,
    deleted: dict[str, int],
    pending: list[str],
    unreachable: dict[str, str],
) -> None:
    """Erase the non-relational stores; a vector failure blocks the purge."""
    from baselith.core.services.tenant import purge_stores

    outcome = await purge_stores.purge_tenant_stores(tenant_id)
    logger.info(
        "Tenant %s store purge: vectors=%s cache_keys=%d errors=%s",
        tenant_id,
        outcome.vector_collections,
        outcome.cache_keys_deleted,
        sorted(outcome.errors),
    )
    if "vectorstore" in outcome.errors:
        raise TenantPurgeBlockedError(
            f"Purging tenant '{tenant_id}': database rows erased, but the "
            f"vector store could not be purged ({outcome.errors['vectorstore']}). "
            "Tenant vectors may remain; re-run once the store is reachable.",
            purged=deleted,
            pending=[*pending, "vectorstore"],
            unreachable=unreachable,
        )
