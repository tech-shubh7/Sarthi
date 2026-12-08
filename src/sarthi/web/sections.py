"""Stable route names for single-purpose dashboard pages."""

SETTINGS_SECTIONS = {
    "profile": "Profile",
    "automation": "Automation",
    "logins": "Job-site logins",
    "email": "Email",
    "telegram": "Telegram",
}
ACTIVITY_SECTIONS = {
    "timeline": "Timeline",
    "questions": "Employer questions",
    "auto-apply": "Scheduled auto-apply",
}
SOURCE_SECTIONS = {
    "readers": "Source readers",
    "listings": "Recent listings",
    "sites": "Sites with jobs",
    "companies": "Company career pages",
}

# What each kind of notice on the Timeline is called.
NOTICE_KINDS = {
    "documents": "Documents", "questions": "Questions", "preview": "Ready to submit", "result": "Application",
    "reply": "Reply", "followup": "Follow-up", "source": "Source", "auto_apply": "Auto-apply",
    "catchup": "Catch-up", "browser": "Browser",
}  # fmt: skip
TIMELINE_SORTS = {"newest": "Newest first", "oldest": "Oldest first"}


def notice_kind(kind: str) -> str:
    """A notice kind's name ('auto_apply' -> 'Auto-apply'; an unknown one in plain words)."""
    return NOTICE_KINDS.get(kind, kind.replace("_", " ").capitalize())


MATCH_SORTS = {
    "found": "Newly found",
    "newest": "Newest posted",
    "score": "Best match",
    "company": "Company A-Z",
}
# Matches by the user's answer; the first is the default (2026-11-29: "All" mixed applied jobs with new ones).
MATCH_ANSWERS = {
    "todo": "Still to decide", "applied": "Applied or applying", "later": "Saved for later",
    "skipped": "Skipped", "any": "Everything",
}  # fmt: skip
