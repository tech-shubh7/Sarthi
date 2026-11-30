"""Print a cover letter locally when Typst's native module cannot load."""

from datetime import date
from importlib import resources

from jinja2 import Environment, select_autoescape

from sarthi.documents.build import Letter
from sarthi.documents.html_pdf import Page, html_to_pdf
from sarthi.documents.render import contact_line, letter_date
from sarthi.profile.master import MasterResume

_TEMPLATES = resources.files("sarthi.documents") / "templates"


async def letter_pdf_html(master: MasterResume, letter: Letter, paper: str, today: date) -> bytes:
    """Print selectable text with the same content and paper as the Typst letter."""
    env = Environment(autoescape=select_autoescape(default_for_string=True))
    template = env.from_string((_TEMPLATES / "letter.html").read_text(encoding="utf-8"))
    html = template.render(
        name=master.name,
        contact=contact_line(master),
        date=letter_date(today, paper),
        letter=letter,
    )
    return await html_to_pdf(html, Page(paper=paper, top=57, right=65, bottom=57, left=65))
