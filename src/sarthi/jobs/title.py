"""Tokenize job titles and descriptions, preserving technical names and multilingual synonyms."""

from __future__ import annotations

import re

_STOP_WORDS = """
a an and are as at be by for from has have in is it of on or our that the their this to we with you
your will can all any not but if more most other such than then them they who what when where which
while about across into over per via experience work working team teams role company years year
strong ability skills including etc using use new help build building looking join us job position
candidate responsibilities requirements qualifications benefits equal opportunity employer
"""
_STOP = frozenset(_STOP_WORDS.split())
# Unicode letters keep accented words and titles in scripts such as Japanese and Cyrillic intact.
_TOKEN = re.compile(r"[^\W_](?:[\w+#.]*[\w+#])?")
_MIN_STEM_LENGTH = 3


def _stem(word: str) -> str:
    """Plural to singular ("apis" -> "api"); tech names with ``.``, ``+`` or ``#`` ("node.js") are kept."""
    if len(word) <= _MIN_STEM_LENGTH or not word.endswith("s") or word.endswith("ss") or not word.isalnum():
        return word
    return word[:-1]


def tokens(text: str) -> list[str]:
    """Lower-cased word tokens, keeping tech names such as ``c++``, ``c#`` and ``node.js``."""
    return [_stem(t) for t in _TOKEN.findall(text.lower())]


def significant_words(text: str) -> list[str]:
    """Read word tokens after removing common job-description filler."""
    return [t for t in tokens(text) if t not in _STOP and len(t) > 1]


# One spelling for words titles write in several ways, so "AI/ML Developer" matches "ML Engineer".
_TITLE_SYNONYMS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.I), replacement)
    for pattern, replacement in (
        (r"\bback[- ]end\b", "backend"),
        (r"\bfront[- ]end\b", "frontend"),
        (r"\bfull[- ]?stack\b", "fullstack"),
        (r"\bartificial intelligence\b", "ai"),
        (r"\bmachine learning\b", "ml"),
        (r"\bgen(?:erative)?[- ]?ai\b", "genai ai"),
        (r"\b(?:developer|programmer|dev)s?\b", "engineer"),
        (r"\bnode(?:\.?js)?\b", "node.js"),
        (r"\bsw\b", "software"),
        # Common job terms in Portuguese, Spanish, German, French and Dutch, with phrases first.
        (r"\b(?:suporte|atendimento|sucesso)\s+(?:ao|do|a|de)\s+clientes?\b", "customer support"),
        (r"\b(?:soporte|atenci[oó]n|servicio)\s+al\s+cliente\b", "customer support"),
        (r"\b(?:support|service)\s+client(?:s|èle)?\b", "customer support"),
        (r"\b(?:kundenservice|kundensupport|kundenbetreuung|klantenservice)\b", "customer support"),
        (r"\b(?:suporte|soporte)\b", "support"),
        (r"\b(?:clientes?|kunden)\b", "customer"),
        (r"\banalista\b", "analyst"),
        (r"\bespecialista\b", "specialist"),
        (r"\b(?:engenheir[oa]|ingenier[oa]|ingenieur(?:in)?|ingénieur)\b", "engineer"),
        (r"\b(?:desenvolvedor(?:a)?|desarrollador(?:a)?|entwickler(?:in)?|développeur)\b", "engineer"),
        (r"\b(?:enfermeir[oa]|enfermer[oa]|krankenpfleger(?:in)?|pflegefachkraft|infirmi[eè]re?|"
         r"verpleegkundige)\b", "nurse"),
        (r"\b(?:professora|profesora|lehrer(?:in)?|leraar|lerares|leerkracht(?:en)?|docent(?:e|en)?|"
         r"enseignante?)\b", "teacher"),
        (r"\b(?:contador(?:a)?|buchhalter(?:in)?|comptable|boekhouder)\b", "accountant"),
        (r"\b(?:vendas|ventas|vertrieb)\b", "sales"),
        (r"\b(?:gerente|leiter(?:in)?)\b", "manager"),
    )
)  # fmt: skip


def title_words(text: str) -> list[str]:
    """Significant words of a job title, with common synonyms made the same."""
    for pattern, replacement in _TITLE_SYNONYMS:
        text = pattern.sub(replacement, text)
    return significant_words(text)
