"""Boolean environment flags, read the same way everywhere.

The framework reads a few dozen on/off switches straight from ``os.environ``
(kill switches, fail-closed opt-outs, debug toggles) — values that must be
readable before, or without, the pydantic settings classes. Each call site
used to carry its own truthy set: some accepted ``on``, some did not, some
trimmed whitespace, some treated anything unrecognised as ``False`` even when
the flag defaults to ``True``. ``API_V1_ENABLED=on`` unmounted ``/v1`` that
way. :func:`env_bool` is the one parser they now share:

* ``1``/``true``/``yes``/``on`` are true and ``0``/``false``/``no``/``off``
  are false, case-insensitive, surrounding whitespace ignored;
* unset or empty means the caller's default;
* anything else also means the default, and logs one WARNING naming the
  variable, so a typo is visible instead of silently flipping the flag.

Deliberately **stdlib-only** (the plugin integrity gates run before pydantic
is importable in some CI jobs) and logging through the standard library
rather than ``baselith.core.observability.logging``, which imports this
package's siblings.
"""

from __future__ import annotations

import logging
import os
import threading

__all__ = ["FALSE_VALUES", "TRUE_VALUES", "env_bool"]

logger = logging.getLogger(__name__)

#: Spellings read as ``True`` (after ``strip().lower()``).
TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
#: Spellings read as ``False`` (after ``strip().lower()``).
FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})

#: Longest raw value echoed in the warning; a flag is a word, not a payload.
_MAX_ECHO = 40

# (variable, raw value) pairs already warned about. Several flags are read on
# every request, so an unrecognised value would otherwise log on every request.
_warned: set[tuple[str, str]] = set()
_warned_lock = threading.Lock()


def env_bool(name: str, default: bool) -> bool:
    """Read a boolean flag from the environment.

    Args:
        name: The environment variable.
        default: The value when the variable is unset, empty or unrecognised.

    Returns:
        ``True`` for ``1``/``true``/``yes``/``on``, ``False`` for
        ``0``/``false``/``no``/``off`` (case-insensitive, whitespace
        trimmed), otherwise ``default``.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if not value:
        return default
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    _warn_unrecognised(name, raw, default)
    return default


def _warn_unrecognised(name: str, raw: str, default: bool) -> None:
    """Log an unrecognised value once per (variable, value)."""
    key = (name, raw)
    with _warned_lock:
        if key in _warned:
            return
        _warned.add(key)
    echoed = raw if len(raw) <= _MAX_ECHO else raw[:_MAX_ECHO] + "..."
    logger.warning(
        "Ignoring unrecognised value %r for boolean %s; using the default (%s). "
        "Accepted: 1/true/yes/on, 0/false/no/off.",
        echoed,
        name,
        "true" if default else "false",
    )
