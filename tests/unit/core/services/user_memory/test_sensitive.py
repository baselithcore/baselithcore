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


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("is trans", "intimate"),
        ("is transgender", "intimate"),
        ("is a trans woman", "intimate"),
        ("È una persona trans.", "intimate"),
        ("is a Sikh", "beliefs"),
        ("wears a hijab", "beliefs"),
        ("observes Shabbat", "beliefs"),
        ("Osserva lo Shabbat e porta il velo.", "beliefs"),
        ("goes to mass every Sunday", "beliefs"),
        ("has MS", "health"),
        ("Has been living with MS since 2015.", "health"),
        ("was told she has MS, and works part time", "health"),
        ("Ha la SM da dieci anni.", "health"),
        ("has a heart condition", "health"),
        ("has a skin condition", "health"),
        ("has an underlying condition", "health"),
        ("has back problems", "health"),
        ("Ha problemi al cuore.", "health"),
        ("takes metformin", "health"),
        ("Prende la tachipirina ogni sera.", "health"),
        ("takes an aspirin a day", "health"),
        ("takes 20 mg of something every morning", "health"),
        ("is seropositive", "health"),
        ("È sieropositivo.", "health"),
        ("pwd for the VPN is hunter2", "secret"),
        ("login is admin / hunter2", "secret"),
        ("Login: admin, see the note", "secret"),
        ("pwd=hunter2", "secret"),
        ("credentials for the staging box are root/toor", "secret"),
        ("La pwd del router è abcd1234", "secret"),
        ("Le credenziali sono admin/admin", "secret"),
        ("lives at Flat 3, Baker Street", "contact"),
        ("Flat 3, Baker Street", "contact"),
        ("lives in apartment 4B", "contact"),
        ("Abitiamo in via Garibaldi.", "contact"),
    ],
)
def test_private_matters_said_another_way_are_named(text: str, reason: str) -> None:
    assert sensitive_reason(text) == reason


@pytest.mark.parametrize(
    "text",
    [
        "works in transport",
        "is translating a book",
        "transfers files over SFTP",
        "took the Trans-Siberian railway",
        "avoids trans fats",
        "uses MS Word",
        "works with MS Word every day",
        "has MS Office installed",
        "has MS-DOS nostalgia",
        "writes to Ms Jones every week",
        "measures latency in ms",
        "likes air conditioning set low",
        "accepts the terms and conditions",
        "thinks the underlying problem is a race condition",
        "prefers passwordless login",
        "built the login page",
        "The login for the demo uses SSO",
        "Login e registrazione sono pronti",
        "rotates credentials with Vault",
        "runs pwd to see the working directory",
        "lives in Rome",
        "lives on the third floor",
        "sends reports via email 3 times a week",
        "is an aspiring writer",
        "works on morphing animations",
        "took a sabbatical in 2020",
        "The user's name is Priya Jain.",
    ],
)
def test_the_near_misses_pass(text: str) -> None:
    assert sensitive_reason(text) is None


def test_a_listed_word_decides_whatever_it_describes() -> None:
    """Words are matched, not grammar: the religion is still what was written."""
    assert sensitive_reason("is a Sikh history lecturer") == "beliefs"


def test_an_abbreviation_counts_only_as_written() -> None:
    assert sensitive_reason("was diagnosed and has MS") == "health"
    assert sensitive_reason("was promoted and has ms precision now") is None
    # Decomposed accents are the same letters.
    assert sensitive_reason("il login e\u0300 admin") == "secret"


def test_folding_drops_case_accents_and_extra_space() -> None:
    assert fold("  Perché\tNO,  Straße ") == "perche no, strasse"
    assert fold("l\u2019utente") == "l'utente"
