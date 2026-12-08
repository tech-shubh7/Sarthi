const renderedRevision = document.querySelector("[data-matches-revision]").dataset.matchesRevision;

async function checkMatches() {
  // Keep keyboard focus, selected text, and searches the user is editing.
  if (document.hidden || document.activeElement !== document.body || window.getSelection().toString()) {
    return;
  }
  try {
    const response = await fetch("/matches/revision", { cache: "no-store" });
    if (!response.ok) return;
    const { revision } = await response.json();
    if (revision !== renderedRevision && !document.hidden && document.activeElement === document.body &&
        !window.getSelection().toString()) {
      const url = new URL(window.location.href);
      url.searchParams.delete("done");
      window.location.replace(url);
    }
  } catch {
    // The server may be restarting. The next poll will try again.
  }
}

window.setInterval(checkMatches, 45000);
