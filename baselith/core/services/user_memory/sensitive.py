"""What a user memory must never hold, decided by code.

The extraction prompt asks the model to label private topics, and a model that
labels one is believed. A model that does not is not: every candidate, and the
words of the message it was taken from, passes :func:`sensitive_reason` before it
is stored. The two layers fail in different ways, which is the point of having
both.

The lists hold words and word *prefixes*, matched on text without case or
accents, in English, Italian, French, Spanish and German. They are written to
over-match: a harmless fact that is not remembered costs nothing, a diagnosis
that is remembered cannot be un-stored from the backups. A word that is
ordinary working vocabulary is left out ("party", "race", "token"): there the
model's label is what decides.

This is a filter, not a proof. A health condition named by a word no list holds,
in a sentence the model mislabels, gets through.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

__all__ = ["fold", "sensitive_reason"]

#: Special categories of personal data (GDPR Art. 9) and data on crimes (Art. 10),
#: plus what a stranger could use against the person: secrets, money, contacts.
#: ``word*`` matches every word that starts so, ``word`` that word alone.
_STEMS: Final[dict[str, str]] = {
    "health": """
        allergi* allergy asma asthm* cancer cancro cancers tumor* tumeur* krebs*
        diabet* epilep* epiless* hiv aids depres* anxi* ansia ansios*
        angoiss* anorex* anoress* bulimi* bipolar* schizo* psychiat* psichiat*
        psiquiat* psychother* psicoter* psicolog* psicolo* therap* terap* disab*
        discapac* handicap* invalidit* invalide behinder* pregnan* incint*
        gravidanz* enceinte embaraz* schwanger* miscarr* abort* ivf fertilit*
        diagnos* patholog* patolog* disease* illness* ill sick malat* malatt*
        malad* enferm* krank* erkrank* surgery surgeries chirurg* cirug* chemo*
        chimiother* dialys* dialis* insulin* antidepress* medication* medicat*
        medicament* medicin* farmac* medikament* prescri* prescrizion* doctor*
        medico medici medecin* arzt arztin hospital* ospedal* hopital* krankenhaus*
        clinic clinica clinique migrain* emicran* jaqueca* celiac* celiach*
        coeliac* coeliaqu* zoliakie lactose lattosio lactosa laktose intoller*
        intoleran* intolerant* autis* adhd tdah dyslex* disless* dislex* parkinson*
        alzheimer* dementia* demenz* demence sclerosi* scleros* esclerosis arthrit*
        artrit* cardiac* cardiopat* infart* infarct* stroke ictus hypertens*
        ipertens* hipertens* colesterol* cholesterol* addict* tossicodip*
        dipendenza alcoholi* alcolis* alcolist* alkoholi* rehab* suicid* selfharm
        autolesion* wheelchair* rollstuhl* infertil* sterilit* menopaus* vaccin*
        sordo sorda sourd* sordita deaf* blind blindness cieco cieca cecita aveugle*
        ipovedent* chronic* cronic* symptom* sintom* syndrom* sindrom* transplant*
        trapiant* injur* infortun* fibromyalg* fibromialg* endometrio* thyroid*
        tiroid* hepatit* epatit* covid* tubercol* tubercul* obes* burnout insomni*
        schlaflos* herpes ulcer* ulcera hernia ernia epidural* overdose* ptsd ocd
    """,
    "beliefs": """
        religi* christian* cristian* catholic* cattolic* catoli* katholi* protestant*
        evangelic* evangelis* evangelik* muslim* musulm* moslem* islam* jew jews
        jewish ebreo ebrea ebrei ebraic* juif juive judio judia jude judisch*
        buddh* budd* hindu* induis* atheis* ateo atea ateis* athee* agnosti*
        orthodox* ortodoss* jehova* geova mormon* church* chiesa eglise iglesia
        kirche mosque* moschea mosquee mezquita synagog* sinagog* ramadan* halal
        kosher pray prays prega pregare priest prete communis* comunis* socialis*
        fascis* republican* democrat* conservatives leftist* leftwing rightwing
        vote votes voted voting voto vota votato votare wahlt gewahlt elettor*
        politic* politiqu* politisch* sindac* sindicat* syndic* gewerkschaft*
        unionised unionized unionist*
    """,
    "intimate": """
        gay lesbi* homosex* omosess* bisex* bisess* transgender* transess* transsex*
        nonbinary queer lgbt* sexual* sessual* sexuel* sexo sesso sexe sexlife
        fetish* asexual* heterosex* eteroses* pornogr* contracept* contraccett*
        schwul* lesbe
    """,
    "origin": """
        ethnic* etnic* etnia etnie ethnie* ethnisch* razza razziale rasse refugee*
        rifugiat* refugiad* fluchtling* asylum asilo undocumented clandestin*
    """,
    "legal": """
        convicted conviction* condannat* condanna condamn* condenad* verurteil*
        arrested arrestat* prison prigion* jail* carcer* gefangnis* criminal*
        crimin* reato reati probation indagat* lawsuit* denunciat* felony
        misdemeanor divorc* scheidung geschieden parole
    """,
    "secret": """
        password* passwd passcode* passwort* passphrase* contrasena* pin pins cvv
        cvc otp apikey* passport passports passaporto pasaporte passeport reisepass
        ssn iban
    """,
    "money": """
        salary salaries salario stipendi* gehalt wage wages earns earning earnings
        guadagna guadagno guadagni gagne debt debts debito debiti dette dettes
        schulden mortgage* mutuo hypothek* bankrupt* bancarotta fallito loan loans
        prestito prestiti kredit income reddito redditi
    """,
}

#: Phrases a single stem cannot express. Folded text, single spaces.
_PHRASES: Final[dict[str, tuple[str, ...]]] = {
    "health": (
        r"mental health",
        r"salute mentale",
        r"health (?:issue|condition|problem)",
        r"problem\w* di salute",
        r"in cura",
        r"en traitement",
        r"blood (?:type|pressure|sugar)",
        r"gruppo sanguigno",
        r"i (?:have|had) the flu",
    ),
    "beliefs": (
        r"left[- ]wing",
        r"right[- ]wing",
        r"trade union",
        r"(?:my|mia) (?:faith|fede)",
        r"(?:believes?|crede|credo) (?:in|a) (?:god|dio)",
        r"jehovah.s witness",
        r"testimone di geova",
    ),
    "intimate": (r"non[- ]binary", r"sex life", r"trans (?:man|woman)"),
    "legal": (r"criminal record", r"fedina penale", r"on trial", r"sotto processo"),
    "secret": (
        r"api[- ]?keys?",
        r"private key",
        r"seed phrase",
        r"credit card",
        r"carta di credito",
        r"carte de credit",
        r"tarjeta de credito",
        r"mot de passe",
        r"parola d.ordine",
        r"codice fiscale",
        r"social security",
        r"driving licen[cs]e number",
        r"carta d.identita",
    ),
    "money": (r"bank account", r"conto corrente", r"net worth"),
    "contact": (
        r"(?:home|my|user.s) address",
        r"phone number",
        r"numero di (?:telefono|cellulare)",
        r"telefonnummer",
        r"numero de telefono",
        r"numero de telephone",
        r"(?:abito|abita|vivo|vive) in (?:via|viale|piazza|corso|largo)\b",
        r"live[sd]? at \d",
        r"\d+ [a-z]+ (?:street|road|avenue|lane)",
    ),
}

#: A long digit run: a phone, card or document number.
_LONG_NUMBER: Final = re.compile(r"(?<![\d.])(?:\d[ .\-/]?){7,}\d(?![\d.])")


def fold(text: str) -> str:
    """``text`` without case, accents or runs of whitespace."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    plain = plain.replace("\u2019", "'").replace("ß", "ss")
    return " ".join(plain.casefold().split())


def _compile() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """One pattern per topic: a listed word, a listed prefix, or a phrase."""
    compiled = []
    for topic in (*_STEMS, *(t for t in _PHRASES if t not in _STEMS)):
        listed = sorted(set(_STEMS.get(topic, "").split()))
        whole = [re.escape(w) for w in listed if not w.endswith("*")]
        prefixes = [re.escape(w[:-1]) for w in listed if w.endswith("*")]
        options = [rf"{word}(?![a-z0-9_])" for word in whole]
        options += prefixes
        options += _PHRASES.get(topic, ())
        compiled.append((topic, re.compile(rf"(?<![a-z0-9_])(?:{'|'.join(options)})")))
    return tuple(compiled)


_PATTERNS: Final = _compile()


def sensitive_reason(text: str) -> str | None:
    """Why ``text`` must not be stored, or ``None`` when nothing was found.

    Args:
        text: A candidate fact, or the words of the message it came from.

    Returns:
        The topic (``"health"``, ``"secret"``...), ``"identifier"`` for an e-mail
        address, a document number or a key by its shape, or ``None``.
    """
    from baselith.core.guardrails.config import COMPILED_PII_PATTERNS
    from baselith.core.observability.redaction import redact_secrets

    if any(pattern.search(text) for pattern in COMPILED_PII_PATTERNS.values()):
        return "identifier"
    if _LONG_NUMBER.search(text):
        return "identifier"
    if redact_secrets(text) != text:
        return "secret"
    folded = fold(text)
    for topic, pattern in _PATTERNS:
        if pattern.search(folded):
            return topic
    return None
