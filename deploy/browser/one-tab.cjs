// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Copyright (C) 2026 Axxlabs Limited
// One tab per person (SPEC §3.4): Playwright MCP runs this for each page the browser opens. A page that opens while
// another one is open (a pop-up, a modified click, a link init.js didn't catch) is closed, and its address opens in
// the first page instead. Never throws: an error here would break the page it runs for.
const LOAD_MS = 5000; // how long a new page has to get an address of its own

exports.default = async ({ page }) => {
  try {
    const first = (await page.opener()) ?? page.context().pages().find((p) => p !== page);
    if (!first || first === page) return;
    if (page.url() === "about:blank") {
      await page.waitForURL((u) => u.href !== "about:blank", { waitUntil: "commit", timeout: LOAD_MS }).catch(() => {});
    }
    const url = page.url();
    await page.close().catch(() => {});
    if (/^https?:/i.test(url)) await first.goto(url, { waitUntil: "commit" }).catch(() => {});
  } catch {}
};
