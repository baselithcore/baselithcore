"""A credential held in a dataclass or model never prints in its ``repr``.

``repr()`` of an object is what a traceback, a log line and Sentry's captured
frame variables show. A dataclass that carried an API key or a bearer token as a
plain ``str`` printed it there. The convention is ``SecretStr`` for anything
stored; where a value has to stay a ``str`` (a short-lived target built at the
wire boundary, a frozen request), the field is hidden with ``repr=False``.

The scan below is the guard: it reads every ``baselith/core`` module as text,
so it costs nothing at import, and fails on a new credential-named ``str`` field
that is neither a ``SecretStr`` nor hidden.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from baselith.core.auth.oauth import TokenExchangeRequest
from baselith.core.services.voice._elevenlabs import ElevenLabsTarget
from baselith.core.services.voice._openai_wire import WireTarget
from baselith.core.services.voice.models import VoiceOverrides

pytestmark = pytest.mark.unit

SECRET = "credential-that-must-not-print"

#: A field is credential-shaped when its name ENDS with one of these words, so
#: ``max_tokens`` and ``token_url`` are not (they are a count and an address).
CREDENTIAL_NAME = re.compile(
    r"(api_?key|secret_?key|private_?key|signing_?key|access_?key|encryption_?key"
    r"|secret|password|passwd|token|credentials?|bearer|authorization|auth_header)$",
    re.IGNORECASE,
)
CORE = Path(__file__).resolve().parents[3] / "baselith" / "core"


class TestTheKnownHoldersHideTheirKey:
    @pytest.mark.parametrize(
        "obj",
        [
            ElevenLabsTarget(api_key=SECRET),
            WireTarget(base_url="https://api.example.test", api_key=SECRET),
            VoiceOverrides(elevenlabs_api_key=SECRET),
            TokenExchangeRequest(
                subject_token=SECRET,
                subject_token_type="urn:ietf:params:oauth:token-type:jwt",
                requested_token_type=None,
                scope=frozenset({"read"}),
            ),
        ],
        ids=lambda obj: type(obj).__name__,
    )
    def test_repr_and_str_do_not_print_the_credential(self, obj: object) -> None:
        assert SECRET not in repr(obj)
        assert SECRET not in str(obj)

    def test_hiding_it_from_repr_does_not_hide_it_from_the_code(self) -> None:
        target = ElevenLabsTarget(api_key=SECRET)

        assert target.api_key == SECRET
        assert target.secrets() == (SECRET,)
        assert WireTarget("https://x.test", SECRET).secrets() == (SECRET,)
        assert ElevenLabsTarget(api_key=SECRET) == target


def _is_dataclass_or_model(cls: ast.ClassDef) -> tuple[bool, bool]:
    dataclass = any("dataclass" in ast.unparse(d) for d in cls.decorator_list)
    model = any(
        ast.unparse(base).endswith(("BaseModel", "BaseSettings")) for base in cls.bases
    )
    return dataclass, model


def _exposed_credential_fields() -> list[str]:
    found: list[str] = []
    for path in sorted(CORE.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:  # pragma: no cover - a broken file fails elsewhere
            continue
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            if not any(_is_dataclass_or_model(cls)):
                continue
            for stmt in cls.body:
                if not (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and CREDENTIAL_NAME.search(stmt.target.id)
                ):
                    continue
                annotation = ast.unparse(stmt.annotation)
                if "SecretStr" in annotation or "SecretBytes" in annotation:
                    continue
                if not re.search(r"\bstr\b|\bbytes\b", annotation):
                    continue
                default = ast.unparse(stmt.value) if stmt.value is not None else ""
                if "repr=False" in default:
                    continue
                found.append(f"{path.relative_to(CORE)}:{cls.name}.{stmt.target.id}")
    return found


def test_no_core_dataclass_or_model_prints_a_credential_in_its_repr() -> None:
    exposed = _exposed_credential_fields()

    assert not exposed, (
        "credential-named str fields that print in repr(); make them SecretStr "
        "or field(repr=False): " + ", ".join(exposed)
    )


def test_the_scan_sees_a_field_it_should_flag(tmp_path: Path, monkeypatch) -> None:
    """The guard is not vacuous: an exposed field in a module is reported."""
    module = tmp_path / "leaky.py"
    module.write_text(
        "from dataclasses import dataclass, field\n"
        "from pydantic import SecretStr\n\n"
        "@dataclass\nclass Leaky:\n"
        "    api_key: str\n"
        "    safe_key: SecretStr\n"
        "    token: str = field(repr=False)\n"
        "    max_tokens: int = 0\n"
        "    token_url: str = ''\n"
    )
    monkeypatch.setattr(f"{__name__}.CORE", tmp_path)

    assert _exposed_credential_fields() == ["leaky.py:Leaky.api_key"]
