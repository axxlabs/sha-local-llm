// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Copyright (C) 2026 Axxlabs Limited
// Playwright MCP runs this for each page the browser opens (SPEC §3.4). A page that another page opened (a pop-up, a
// modified click, a link init.js didn't catch) is closed, and its address opens in its opener's tab instead. A tab
// sha opens has no opener and stays. Never throws: an error here would break the page it runs for.
const LOAD_MS = 5000; // how long a new page has to get an address of its own

const folded = new Set();

exports.default = async ({ page }) => {
  try {
    const first = await page.opener();
    if (!first || first === page) return;
    const cdp = await page.context().newCDPSession(page);
    const { targetInfo } = await cdp.send("Target.getTargetInfo");
    await cdp.detach();
    if (folded.has(targetInfo.targetId)) return;
    folded.add(targetInfo.targetId);
    if (page.url() === "about:blank") {
      await page.waitForURL((u) => u.href !== "about:blank", { waitUntil: "commit", timeout: LOAD_MS }).catch(() => {});
    }
    const url = page.url();
    await page.close().catch(() => {});
    if (/^https?:/i.test(url)) await first.goto(url, { waitUntil: "commit" }).catch(() => {});
  } catch {}
};
