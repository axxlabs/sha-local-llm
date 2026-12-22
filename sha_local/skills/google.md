---
name: google
description: Reading Google's results page: its layout, and opening a result.
side: web
sites: google.com
tools: web_search
---
# Google's results page

- Brief web_search for each result's title, source, date, snippet and ref.
- AI Overview comes first: Google's own summary. A lead, not a source: check what matters on a result's page.
- The page holds no result's address: only Google's redirect and a breadcrumb (`https://www.site.com › a › b...`). Never write a result's address: it would be a guess.
- Open a result by its ref, copied exactly from the search's report, with fetch_url (reads its text) or browser_click.
- Report the address of the page opened: its report gives it.
- Another search: web_search, not the page's search box.
- "About this result", "Read more", filters, "Page 2" and the footer are Google's own controls: ignore them.
