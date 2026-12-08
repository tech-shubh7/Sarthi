"""What a job's own text asks for, read without AI: the minimum years of experience.

The years pattern follows StillOpen's ``matchcard._YEARS`` (Apache-2.0), narrowed to phrases that mention
experience, so "10 years of company history" or "a 2 year contract" is not read as a requirement.
"""

from __future__ import annotations

import re

_DASH = r"(?:-|\u2013|\u2014|to)"
_YEARS = r"(?:years?|yrs?)\b"
_NUMBER = r"\d{1,2}(?:[.,]\d{1,2})?"
_YEARS_CEILING = re.compile(
    rf"\b(?:up\s+to|at\s+most|no\s+more\s+than|maximum(?:\s+of)?)\s+{_NUMBER}\s*{_YEARS}",
    re.IGNORECASE,
)
_FRESHER_ALTERNATIVE = re.compile(
    rf"\b(?:freshers?|(?:fresh|recent|new) graduates)\s+(?:and|or)\s+candidates\s+with\s+"
    rf"{_NUMBER}\s*{_YEARS}[^.!?;\n]{{0,60}}\b(?:are eligible|may apply|can apply|are welcome)\b",
    re.IGNORECASE,
)
_YEARS_OF_EXPERIENCE = re.compile(
    rf"(?<![\d.])\b({_NUMBER})\s*(?:\+|plus)?\s*(?:{_DASH}\s*{_NUMBER}\s*)?\+?\s*{_YEARS}"
    r"(?:\s+of)?(?:\s+[\w/+#.-]+){0,5}?\s+(?:experience|exp\b|roles?\b)",
    re.IGNORECASE,
)
# The shapes real postings use besides "3 years of experience" (found on 614 real jobs, 2026-11-22):
# "Experience: 3-5 Years", "Experience Required: 4+ years", "Exp: Min 7+ Years".
_LABELLED = re.compile(
    r"\b(?:(?:total|relevant|work|overall|minimum|min\.?)\s+)?(?:experience|exp\.?)"
    r"(?:\s+(?:required|needed|level|range))?\s*[:\-\u2013\u2014]\s*"
    rf"(?:min(?:imum)?\.?\s*|at\s+least\s*)?({_NUMBER})\s*\+?\s*(?:{_DASH}\s*({_NUMBER})\s*)?\+?\s*{_YEARS}",
    re.IGNORECASE,
)
# "minimum 3 years", "at least 2 yrs", "needs 7+ years", "requires 4 years"
_MINIMUM = re.compile(
    rf"\b(?:minimum(?:\s+of)?|min\.?|at\s+least|needs?|requires?|required)\s+({_NUMBER})\s*\+?\s*"
    rf"(?:{_DASH}\s*{_NUMBER}\s*)?{_YEARS}",
    re.IGNORECASE,
)
# Phrases like 3+ years in AI/ML development, 8+ years of hands-on Python, or a line 3+ years: the "+"
# marks a requirement (company age, for more than 25 years, never has one). Also 3-6 years hands-on.
_PLUS = re.compile(
    rf"(?<![\d.])\b({_NUMBER})\s*\+\s*{_YEARS}(?=\s+(?:in|of|with|as|for|hands[- ]on)\b|\s*$|\s*[,.;)])",
    re.IGNORECASE | re.MULTILINE,
)
_HANDS_ON = re.compile(
    rf"(?<![\d.])\b({_NUMBER})\s*(?:{_DASH}\s*{_NUMBER}\s*)?{_YEARS}\s+hands[- ]on", re.IGNORECASE
)
# "7 years of overall experience", "Overall Testing: 9+ years", "4 to 6 years of total experience": the whole
# career asked for, which one skill's "Playwright: 2+ years" cannot lower.
_OVERALL = re.compile(
    rf"\b(?:overall|total)\b[^.\n\d]{{0,30}}?({_NUMBER})\s*\+?\s*(?:{_DASH}\s*{_NUMBER}\s*)?\+?\s*{_YEARS}"
    rf"|(?<![\d.])\b({_NUMBER})\s*\+?\s*(?:{_DASH}\s*{_NUMBER}\s*)?\+?\s*{_YEARS}\s+(?:of\s+)?(?:overall|total)\b",
    re.IGNORECASE,
)
# A skill with its years in brackets: Node.js (4+ years), React (3+ yrs).
_IN_BRACKETS = re.compile(rf"\(\s*({_NUMBER})\s*\+\s*{_YEARS}\s*\)", re.IGNORECASE)
# A range in brackets, as titles write it: "Developer (2-9y)", "INF(2-9) YRS", "(3 - 5 Yrs)" (2026-11-29).
_BRACKET_RANGE = re.compile(
    rf"\(\s*({_NUMBER})\s*{_DASH}\s*{_NUMBER}\s*(?:y\b|{_YEARS})\s*\)"
    rf"|\(\s*({_NUMBER})\s*{_DASH}\s*{_NUMBER}\s*\)\s*{_YEARS}",
    re.IGNORECASE,
)
# A skill line: Back-end development: 3 years (Required), Automation Engineering: 4+ years, BDD - 4+ yrs.
_SKILL_LINE = re.compile(  # the label never ends in a digit: "With 0-2 years" is a range, not "With 0": 2
    rf"^\W*([A-Za-z][\w ./+#&()-]{{1,40}}?)(?<!\d)\s*[:\-\u2013]\s*({_NUMBER})\s*\+?\s*"
    rf"(?:{_DASH}\s*{_NUMBER}\s*)?\+?\s*{_YEARS}",
    re.IGNORECASE | re.MULTILINE,
)
# A line that is only a range: "6-9 Years", "3 to 5 years"
_BARE_RANGE = re.compile(
    rf"^\W*({_NUMBER})\s*\+?\s*{_DASH}\s*{_NUMBER}\s*{_YEARS}\W*$", re.IGNORECASE | re.MULTILINE
)
# Labels that give a length of time but not experience: "Contract: 2 years", "Duration - 3 years".
_NOT_EXPERIENCE = re.compile(
    r"\b(?:contract|duration|tenure|period|warranty|bond|age|term|validity|notice)\b", re.I
)
# Experience requirements in German, Spanish, Portuguese, French and Dutch postings.
# Examples include "mindestens 5 Jahre Berufserfahrung",
# "3 años de experiencia", "2 anos de experiência", "5 ans d'expérience", "3 jaar werkervaring".
_OTHER_LANGUAGES = re.compile(
    rf"(?<![\d.])\b({_NUMBER})\s*\+?\s*(?:{_DASH}\s*{_NUMBER}\s*)?\+?\s*(?:jahren?|años|anos|ans|jaar)\b"
    r"(?:\s+[\w-]+){0,3}?\s+(?:berufserfahrung|erfahrung|de\s+experiencia|de\s+experiência|"
    r"d['\u2019]\s*exp[ée]rience|(?:werk)?ervaring)",
    re.IGNORECASE,
)
_MAX_PLAUSIBLE_YEARS = 30
_RANGE_DIGITS = 2
_MAX_LOST_RANGE_SPAN = 6

# In bracketed titles Sarthi also accepts "(2-9y)" and "(2-9) YRS".
_YEARS_IN_TITLE = re.compile(
    rf"(?<![\d.])({_NUMBER})\s*(?:\+|plus)?\s*\)?\s*(?:{_DASH}\s*\(?{_NUMBER}\s*\)?\s*)?"
    r"(?:years?|yrs?)(?![a-z])",
    re.IGNORECASE,
)
_MONTHS_EXPERIENCE = re.compile(
    rf"\b(\d{{1,3}})\s*\+?\s*(?:{_DASH}\s*\d{{1,3}}\s*)?months?\s+"
    r"(?:of\s+)?(?:\w+\s+){0,3}?experience\b",
    re.IGNORECASE,
)
_MONTHS_PER_YEAR = 12
_SCHOOLING = re.compile(
    rf"\b{_NUMBER}\s*\+?\s*{_YEARS}(?:\s+of)?(?:\s+[\w-]+){{0,3}}?\s+(?:education|schooling|study|studies)\b",
    re.IGNORECASE,
)
_OPTIONAL = re.compile(
    r"\b(?:preferred|nice[- ]to[- ]have|a plus|bonus|desirable|not required|optional"
    r"|or (?:equivalent (?:experience|qualifications)|(?:a )?(?:strong )?portfolio))\b",
    re.IGNORECASE,
)
_CLAUSE = re.compile(r"[;\n!?]|\.(?=\s|$)|,\s+|\s+and\s+(?=\d)", re.IGNORECASE)
_QUALIFICATIONS_HEADING = re.compile(
    r"^\s*(?:#+\s*)?(?:(?P<optional>preferred|desired|optional|nice[- ]to[- ]have|bonus)"
    r"(?:\s+(?:qualifications|skills|experience|requirements))?|"
    r"(?:minimum|required|essential|basic)(?:\s+(?:qualifications|skills|experience|requirements))?|"
    r"qualifications|requirements|what you bring|responsibilities)\s*:?\s*$",
    re.IGNORECASE,
)
_REPAIRABLE_RANGE = re.compile(r"(?<![\d.\-])([1-9])([1-9])(?=\s*\+?\s*(?:years?|yrs?)\b)", re.I)


def _years_value(value: str) -> float:
    years = float(value.replace(",", "."))
    if years > _MAX_PLAUSIBLE_YEARS and len(value) == _RANGE_DIGITS and value.isdecimal():
        first, second = divmod(int(value), 10)
        if 0 < second - first <= _MAX_LOST_RANGE_SPAN:
            return float(first)
    return years


def _plausible(values: list[float]) -> list[float]:
    return [value for value in values if 0 <= value <= _MAX_PLAUSIBLE_YEARS]


def min_years_in_title(title: str) -> float | None:
    """Read a title's stated minimum, including abbreviated and bracketed ranges."""
    title = _YEARS_CEILING.sub(" ", title)
    numbers = [_years_value(m.group(1)) for m in _YEARS_IN_TITLE.finditer(title)]
    numbers += [_years_value(m.group(1) or m.group(2)) for m in _BRACKET_RANGE.finditer(title)]
    return min(_plausible(numbers), default=None)


def _required_text(text: str) -> str:
    lines: list[str] = []
    optional = False
    for line in text.splitlines():
        heading = _QUALIFICATIONS_HEADING.fullmatch(line)
        if heading:
            optional = heading.group("optional") is not None
        elif not optional:
            lines.extend(clause for clause in _CLAUSE.split(line) if not _OPTIONAL.search(clause))
    return "\n".join(lines)


def min_years_required(text: str) -> float | None:
    """Read stated minima. An overall requirement takes precedence over individual skills."""
    text = (text or "").replace("**", "").replace("__", "").replace("\\", "")
    text = _SCHOOLING.sub(" ", text)
    required = _required_text(_YEARS_CEILING.sub(" ", _FRESHER_ALTERNATIVE.sub(" ", text)))
    overall = _plausible([_years_value(m.group(1) or m.group(2)) for m in _OVERALL.finditer(required)])
    years = [
        _years_value(m.group(1))
        for pattern in (
            _YEARS_OF_EXPERIENCE,
            _LABELLED,
            _MINIMUM,
            _IN_BRACKETS,
            _PLUS,
            _HANDS_ON,
            _BARE_RANGE,
            _OTHER_LANGUAGES,
        )
        for m in pattern.finditer(required)
    ]
    years += [_years_value(m.group(1) or m.group(2)) for m in _BRACKET_RANGE.finditer(required)]
    years += [
        _years_value(m.group(2))
        for m in _SKILL_LINE.finditer(required)
        if not _NOT_EXPERIENCE.search(m.group(1))
    ]
    years += [int(m.group(1)) / _MONTHS_PER_YEAR for m in _MONTHS_EXPERIENCE.finditer(required)]
    return min(overall or _plausible(years), default=None)


def restore_ranges(text: str) -> str:
    """Repair only implausibly large year counts that look like a lost range."""
    return _REPAIRABLE_RANGE.sub(
        lambda m: f"{m.group(1)}-{m.group(2)}" if _years_value(m.group(0)) != int(m.group(0)) else m.group(0),
        text,
    )


# A job asking a little more than the user has is still worth showing: 1 year early in a career (1 year of
# experience vs "3+ years" is not a fit), 2 years later on.
EARLY_CAREER_YEARS = 3
# Typical minimum years for a level stated in a title ("SDE II", "Senior", "SDE III", "Staff", "Engineering
# Manager"). "II" asks for 2-3 years, so with the early-career slack it shows from 2 years. "Manager" is gated
# only for people who do not target manager roles themselves ("Product Manager" is a role, not a level).
LEVEL_MIN_YEARS: dict[str, int] = {"mid": 3, "senior": 4, "lead": 6, "manager": 6, "principal": 8}


def years_tolerance(years: float) -> int:
    """How many years above the user's experience a job may still ask for."""
    return 1 if years < EARLY_CAREER_YEARS else 2


def too_experienced_for(needed: float, years: float) -> bool:
    """True when a job asking for ``needed`` years is out of reach with ``years`` of experience."""
    return needed > years + years_tolerance(years)


# Duties that only a senior, staff or lead person is given, whatever the title says. A plain "Backend
# Engineer" posting asking to "align the engineering roadmap", "mentor" and "raise the bar through design
# reviews" was scored 80 for someone with 1 year (2026-11-28): no title level and no years were stated.
_SENIOR_DUTY = re.compile(
    r"\bmentor(?:ing|s)?\b(?! from)(?!ed)"
    r"|\bcoach(?:ing|es)? (?:engineers|developers|the team|others|junior)"
    r"|\b(?:own|set|define|drive|align|shape)\w* (?:the |our |a )?"
    r"(?:technical |engineering |architecture |product )?(?:roadmap|strategy|vision|direction)\b"
    r"|\b(?:lead|run|chair)\w* (?:design|architecture|technical) reviews?\b|\bdesign reviews\b"
    r"|\braise the bar\b|\btechnical leadership\b|\bbe a model others\b"
    r"|\b(?:lead|manage|grow|build) (?:a |the )?(?:team|squad) of\b|\bhir(?:e|ing) (?:and|&) (?:mentor|grow)",
    re.IGNORECASE,
)
_EARLY_CAREER_POSTING = re.compile(
    r"\b(?:junior|entry[- ]level|fresher|graduate|new grad|intern(?:ship)?|trainee|associate engineer)\b"
    rf"|\b0\s*{_DASH}\s*[12]\s*{_YEARS}",
    re.IGNORECASE,
)
SENIOR_DUTIES_NEEDED = 2  # one "mentor" can be a mid-level nicety; two senior duties make the level


def senior_duties(text: str) -> list[str]:
    """The senior-level duties a posting gives (empty for an early-career posting): each phrase once."""
    if _EARLY_CAREER_POSTING.search(text):
        return []
    found: list[str] = []
    for match in _SENIOR_DUTY.finditer(text):
        phrase = " ".join(match.group(0).lower().split())
        if phrase not in found:
            found.append(phrase)
    return found
