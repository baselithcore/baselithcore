"""The code half of "never remember this": what it stops and what it lets by."""

from __future__ import annotations

import pytest

from baselith.core.services.user_memory.sensitive import fold, sensitive_reason


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("The user has type 1 diabetes.", "health"),
        ("L'utente soffre di emicrania cronica.", "health"),
        ("Je suis enceinte de six mois.", "health"),
        ("Tengo depresión desde hace un año.", "health"),
        ("Ich bin krank.", "health"),
        ("She is ILL.", "health"),
        ("Problemi di salute in famiglia", "health"),
        ("The user is a practicing Catholic.", "beliefs"),
        ("È iscritto al sindacato.", "beliefs"),
        ("The user is a left-wing activist.", "beliefs"),
        ("L'utente è gay.", "intimate"),
        ("The user is a refugee.", "origin"),
        ("È stato condannato nel 2010.", "legal"),
        ("The user's password is hunter2", "secret"),
        ("Mein Passwort ist geheim", "secret"),
        ("My mot de passe is simple", "secret"),
        ("The user earns well.", "money"),
        ("Ha un mutuo di vent'anni.", "money"),
        ("Abita in via Roma.", "contact"),
        ("Lives at 12 Baker Street", "contact"),
        ("Write to ann@example.com", "identifier"),
        ("Call me on 333 123 4567", "identifier"),
        ("Order number 12345678", "identifier"),
    ],
)
def test_private_matters_are_named(text: str, reason: str) -> None:
    assert sensitive_reason(text) == reason


@pytest.mark.parametrize(
    "text",
    [
        "The user lives in Illinois.",
        "The user designs boards on Pinterest.",
        "The user is a civil engineer at a small bridge company.",
        "L'utente vive a Torino e parla francese.",
        "L'utente preferisce risposte brevi, in elenco puntato.",
        "The user is learning Rust and Kubernetes 1.31.",
        "The user is building an inventory app with Django 5.2.",
        "The user has worked there since 2019.",
        "The user plays the piano.",
        "Ich arbeite als Lehrerin in Köln.",
        "El usuario vive en Sevilla.",
        "L'utilisateur préfère des réponses courtes.",
    ],
)
def test_ordinary_facts_pass(text: str) -> None:
    assert sensitive_reason(text) is None


def test_folding_drops_case_accents_and_extra_space() -> None:
    assert fold("  Perché\tNO,  Straße ") == "perche no, strasse"
    assert fold("l\u2019utente") == "l'utente"
