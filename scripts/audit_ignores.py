#!/usr/bin/env python3
"""Turn the accepted-risk register into ``pip-audit --ignore-vuln`` flags.

``.trivyignore.yaml`` is the one place where an unfixable CVE is argued, and
every entry there carries an ``expired_at`` so the finding resurfaces instead of
decaying into a permanent blind spot. Trivy honours that date; ``pip-audit``
takes ids on the command line and knows nothing about it, so a hand-written
``--ignore-vuln`` would outlive the argument that justified it — the blind spot
the register exists to prevent.

This prints the flags for the entries that are still in date, and nothing for
the ones that are not, so an expired exception simply fails the audit again.

    pip-audit --skip-editable $(python scripts/audit_ignores.py)
"""

from __future__ import annotations

import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTER = REPO_ROOT / ".trivyignore.yaml"

#: Advisory ids are pasted from scanner output into a shell command; keep them
#: to the shape every scanner actually emits.
VALID_ID = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{2,63}$")


def _expiry(raw: object) -> date | None:
    """The entry's expiry as a date, or None when it is missing or unreadable.

    YAML reads a bare ``2026-12-11`` as a date but a quoted one as a string, and
    an entry with no date at all as nothing. The unreadable cases must not mean
    "never expires": that is exactly the blind spot the register exists to stop.
    """
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw.strip())
        except ValueError:
            return None
    return None


def ignored_ids(register: Path = REGISTER, today: date | None = None) -> list[str]:
    """Advisory ids whose accepted-risk entry has not expired."""
    if not register.exists():
        return []
    document = yaml.safe_load(register.read_text(encoding="utf-8")) or {}
    now = today or datetime.now(UTC).date()
    live: list[str] = []
    for entry in document.get("vulnerabilities") or []:
        advisory = str(entry.get("id", "")).strip()
        if not VALID_ID.match(advisory):
            print(f"skipping malformed register id {advisory!r}", file=sys.stderr)
            continue
        expiry = _expiry(entry.get("expired_at"))
        if expiry is None:
            print(
                f"{advisory}: accepted-risk entry has no usable `expired_at` "
                "(missing, or not a YYYY-MM-DD date) — treated as expired; "
                "the audit will report it again",
                file=sys.stderr,
            )
            continue
        if expiry < now:
            print(
                f"{advisory}: accepted-risk entry expired on {expiry} — "
                "re-argue it or drop the entry; the audit will report it again",
                file=sys.stderr,
            )
            continue
        live.append(advisory)
    return live


def main() -> int:
    print(" ".join(f"--ignore-vuln {advisory}" for advisory in ignored_ids()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
