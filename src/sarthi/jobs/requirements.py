"""What a job's own text asks for, read without AI: the minimum years of experience.

The years pattern follows StillOpen's ``matchcard._YEARS`` (Apache-2.0), narrowed to phrases that mention
experience, so "10 years of company history" or "a 2 year contract" is not read as a requirement.
"""

from __future__ import annotations

import re

_DASH = r"(?:-|\u2013|\u2014|to)"
_YEARS = r"(?:years?|yrs?)\b"
_YEARS_OF_EXPERIENCE = re.compile(
    rf"\b(\d{{1,2}})\s*(?:\+|plus)?\s*(?:{_DASH}\s*\d{{1,2}}\s*)?\+?\s*{_YEARS}"
    r"(?:\s+of)?(?:\s+[\w/+#.-]+){0,5}?\s+(?:experience|exp\b|roles?\b)",
    re.IGNORECASE,
)
# The shapes real postings use besides "3 years of experience" (found on 614 real jobs, 2026-11-22):
# "Experience: 3-5 Years", "Experience Required: 4+ years", "Exp: Min 7+ Years".
_LABELLED = re.compile(
    r"\b(?:(?:total|relevant|work|overall|minimum|min\.?)\s+)?(?:experience|exp\.?)"
    r"(?:\s+(?:required|needed|level|range))?\s*[:\-\u2013\u2014]\s*"
    rf"(?:min(?:imum)?\.?\s*|at\s+least\s*)?(\d{{1,2}})\s*\+?\s*(?:{_DASH}\s*(\d{{1,2}})\s*)?\+?\s*{_YEARS}",
    re.IGNORECASE,
)
# "minimum 3 years", "at least 2 yrs", "needs 7+ years", "requires 4 years"
_MINIMUM = re.compile(
    rf"\b(?:minimum(?:\s+of)?|min\.?|at\s+least|needs?|requires?|required)\s+(\d{{1,2}})\s*\+?\s*"
    rf"(?:{_DASH}\s*\d{{1,2}}\s*)?{_YEARS}",
    re.IGNORECASE,
)
# Phrases like 3+ years in AI/ML development, 8+ years of hands-on Python, or a line 3+ years: the "+"
# marks a requirement (company age, for more than 25 years, never has one). Also 3-6 years hands-on.
_PLUS = re.compile(
    rf"\b(\d{{1,2}})\s*\+\s*{_YEARS}(?=\s+(?:in|of|with|as|for|hands[- ]on)\b|\s*$|\s*[,.;)])",
    re.IGNORECASE | re.MULTILINE,
)
_HANDS_ON = re.compile(rf"\b(\d{{1,2}})\s*(?:{_DASH}\s*\d{{1,2}}\s*)?{_YEARS}\s+hands[- ]on", re.IGNORECASE)
# "7 years of overall experience", "Overall Testing: 9+ years", "4 to 6 years of total experience": the whole
# career asked for, which one skill's "Playwright: 2+ years" cannot lower.
_OVERALL = re.compile(
    rf"\b(?:overall|total)\b[^.\n\d]{{0,30}}?(\d{{1,2}})\s*\+?\s*(?:{_DASH}\s*\d{{1,2}}\s*)?\+?\s*{_YEARS}"
    rf"|\b(\d{{1,2}})\s*\+?\s*(?:{_DASH}\s*\d{{1,2}}\s*)?\+?\s*{_YEARS}\s+(?:of\s+)?(?:overall|total)\b",
    re.IGNORECASE,
)
# A skill with its years in brackets: Node.js (4+ years), React (3+ yrs).
_IN_BRACKETS = re.compile(rf"\(\s*(\d{{1,2}})\s*\+\s*{_YEARS}\s*\)", re.IGNORECASE)
# A range in brackets, as titles write it: "Developer (2-9y)", "INF(2-9) YRS", "(3 - 5 Yrs)" (2026-11-29).
_BRACKET_RANGE = re.compile(
    rf"\(\s*(\d{{1,2}})\s*{_DASH}\s*\d{{1,2}}\s*(?:y\b|{_YEARS})\s*\)"
    rf"|\(\s*(\d{{1,2}})\s*{_DASH}\s*\d{{1,2}}\s*\)\s*{_YEARS}",
    re.IGNORECASE,
)
# A skill line: Back-end development: 3 years (Required), Automation Engineering: 4+ years, BDD - 4+ yrs.
_SKILL_LINE = re.compile(  # the label never ends in a digit: "With 0-2 years" is a range, not "With 0": 2
    rf"^\W*([A-Za-z][\w ./+#&()-]{{1,40}}?)(?<!\d)\s*[:\-\u2013]\s*(\d{{1,2}})\s*\+?\s*"
    rf"(?:{_DASH}\s*\d{{1,2}}\s*)?\+?\s*{_YEARS}",
    re.IGNORECASE | re.MULTILINE,
)
# A line that is only a range: "6-9 Years", "3 to 5 years"
_BARE_RANGE = re.compile(
    rf"^\W*(\d{{1,2}})\s*\+?\s*{_DASH}\s*\d{{1,2}}\s*{_YEARS}\W*$", re.IGNORECASE | re.MULTILINE
)
# Labels that give a length of time but not experience: "Contract: 2 years", "Duration - 3 years".
_NOT_EXPERIENCE = re.compile(
    r"\b(?:contract|duration|tenure|period|warranty|bond|age|term|validity|notice)\b", re.I
)
# Experience requirements in German, Spanish, Portuguese, French and Dutch postings.
# Examples include "mindestens 5 Jahre Berufserfahrung",
# "3 años de experiencia", "2 anos de experiência", "5 ans d'expérience", "3 jaar werkervaring".
_OTHER_LANGUAGES = re.compile(
    rf"\b(\d{{1,2}})\s*\+?\s*(?:{_DASH}\s*\d{{1,2}}\s*)?\+?\s*(?:jahren?|años|anos|ans|jaar)\b"
    r"(?:\s+[\w-]+){0,3}?\s+(?:berufserfahrung|erfahrung|de\s+experiencia|de\s+experiência|"
    r"d['\u2019]\s*exp[ée]rience|(?:werk)?ervaring)",
    re.IGNORECASE,
)
_MAX_PLAUSIBLE_YEARS = 30
_DASH_LOST_BELOW = 10  # "Experience: 37 Years": a "3-7" whose dash a feed dropped, not thirty-seven years
_DASH_LOST_SPAN = 6
# Titles often carry the range themselves: "Java Support Engineer - (8-10) YRS", "Generative AI 5- 9yrs".
_YEARS_IN_TITLE = re.compile(
    r"(?<![\d.])(\d{1,2})\s*(?:\+|plus)?\s*\)?\s*(?:(?:-|\u2013|to)\s*\(?\d{1,2}\s*\)?\s*)?(?:years?|yrs?)(?![a-z])",
    re.IGNORECASE,
)


def min_years_in_title(title: str) -> int | None:
    """The years a job title itself asks for ("Data Scientist 5 To 12 Years" -> 5), or None."""
    years = [range_lost(int(m.group(1))) for m in _YEARS_IN_TITLE.finditer(title or "")]
    plausible = [n for n in years if 0 < n <= _MAX_PLAUSIBLE_YEARS]
    return min(plausible) if plausible else None


def min_years_required(text: str) -> int | None:
    """The smallest "N years of experience" the text asks for, or None when it states none.

    The smallest is used so a nice-to-have "10+ years of leadership experience" never hides a job whose
    main requirement is "3+ years of Python experience". Besides "N years of experience" it reads the
    labelled shapes postings use ("Experience: 3-5 Years", "Node.js (4+ years)", a line "6-9 Years").
    """
    text = (text or "").replace("**", "").replace("__", "").replace("\\", "")
    text = _SCHOOLING.sub(" ", text)  # "Minimum 15 years of full time education" is schooling, not work
    text = _DECIMAL_YEARS.sub(r"\1", text)  # "7.5 years" asks 7 (it was read as "5 years")
    years = [int(m.group(1)) for m in _YEARS_OF_EXPERIENCE.finditer(text)]
    for m in _LABELLED.finditer(text):
        years.append(_dash_lost(int(m.group(1))) if m.group(2) is None else int(m.group(1)))
    years += [int(m.group(1)) for m in _MINIMUM.finditer(text)]
    years += [int(m.group(1)) for m in _IN_BRACKETS.finditer(text)]
    years += [int(m.group(1) or m.group(2)) for m in _BRACKET_RANGE.finditer(text)]
    years += [int(m.group(1)) for m in _PLUS.finditer(text)]
    years += [int(m.group(1)) for m in _HANDS_ON.finditer(text)]
    years += [int(m.group(2)) for m in _SKILL_LINE.finditer(text) if not _NOT_EXPERIENCE.search(m.group(1))]
    years += [int(m.group(1)) for m in _BARE_RANGE.finditer(text)]
    years += [int(m.group(1)) for m in _OTHER_LANGUAGES.finditer(text)]
    years = [range_lost(n) for n in years]
    if 0 in years:
        return None  # "0-2 years": freshers are welcome, so there is no minimum to fall short of
    plausible = [n for n in years if 0 < n <= _MAX_PLAUSIBLE_YEARS]
    if not plausible:
        return None
    overall = [int(m.group(1) or m.group(2)) for m in _OVERALL.finditer(text)]
    overall = [n for n in overall if 0 < n <= _MAX_PLAUSIBLE_YEARS]
    return max(min(plausible), min(overall)) if overall else min(plausible)


# Accenture-style "15 years of full time education" / "16 years of schooling": a degree, not experience.
_SCHOOLING = re.compile(
    rf"\b\d{{1,2}}\s*\+?\s*{_YEARS}(?:\s+of)?(?:\s+[\w-]+){{0,3}}?\s+(?:education|schooling|study|studies)\b",
    re.IGNORECASE,
)
_DECIMAL_YEARS = re.compile(r"\b(\d{1,2})\.\d\b(?=\s*\+?\s*(?:years?|yrs?)\b)", re.IGNORECASE)
_RANGE_LOST_FROM = 20  # "23 years of experience" in a junior posting is a "2-3" whose dash a feed dropped


_LOST_RANGE_TEXT = re.compile(r"(?<![\d.\-])([23])([3-9])(?=\s*\+?\s*(?:years?|yrs?)\b)", re.IGNORECASE)


def restore_ranges(text: str) -> str:
    """A lost range written back ("23 years" -> "2-3 years"), so the AI does not read twenty-three."""
    return _LOST_RANGE_TEXT.sub(
        lambda m: (
            f"{m.group(1)}-{m.group(2)}" if range_lost(int(m.group(0))) != int(m.group(0)) else m.group(0)
        ),
        text,
    )


def range_lost(n: int) -> int:
    """23 -> 2 and 24 -> 2 ("2-3", "2-4" with the dash lost); real asks of 20+ years do not start lower.

    Only from 20: "12 years" or "15 years" are real senior asks, while no posting asks 23 or 24 years.
    """
    first, second = divmod(n, 10)
    if n >= _RANGE_LOST_FROM and 0 < first < second and second - first <= _DASH_LOST_SPAN:
        return first
    return n


def _dash_lost(n: int) -> int:
    """37 -> 3 when the number reads as a range whose dash was dropped ("3-7"); else n unchanged."""
    first, second = divmod(n, 10)
    if n > _DASH_LOST_BELOW and 0 < first < second and second - first <= _DASH_LOST_SPAN:
        return first
    return n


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
