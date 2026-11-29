// Filter dropdowns apply as soon as they change; the Search/Filter button stays for keyboards.
for (const select of document.querySelectorAll("form.filters select")) {
  select.addEventListener("change", () => select.form.requestSubmit());
}
