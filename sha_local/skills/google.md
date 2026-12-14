---
name: google
description: Reading Google's results page: its layout, and opening a result.
side: web
sites: google.com
tools: web_search
---
# Google's results page

- Always navigate by clicking, do not form URL

The page is Playwright's YAML: each line `- role "name" [ref=…]`, what's inside it indented below.

- AI Overview comes first: Google's own summary. A lead, not a source: check what matters on a result's page.
- A result:
  ```yaml
  - link "The six biggest moments from Jensen Huang's grilling in ..." [ref=f2e1207]:
    - /url: /goto?url=CAESkwEB…
  - generic: The Guardian
  - generic: "4 Dec 2026 — The Nvidia CEO endured brutal questioning…"
  ```
  The link's name is the title; the lines after it, the source and the snippet.
- `/url: /goto?url=…` is Google's redirect: the result's address is not on the page. `https://www.site.com › a › b...` is a breadcrumb, not an address.
- Open a result by its ref, the id after ref= in the page's snapshot, with fetch_url (reads its text) or browser_click. Never write a result's address: it would be a guess.
- Cite the address of the page opened: fetch_url returns it.
- More results: browser_read_more. Another search: web_search, not the page's search box.
- "About this result", "Read more", filters, "Page 2" and the footer are Google's own controls: ignore them.
