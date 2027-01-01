// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Copyright (C) 2026 Axxlabs Limited
const NARROW = { width: 412, height: 839 };
const WIDE = { width: 824, height: 1678 };
const WIDE_HOSTS = new Set(["web.whatsapp.com"]);

exports.viewport = NARROW;

const sizeFor = (url) => (URL.canParse(url) && WIDE_HOSTS.has(new URL(url).hostname) ? WIDE : NARROW);

const sized = new WeakSet();

exports.default = async ({ page }) => {
  if (sized.has(page)) return;
  sized.add(page);
  let cdp = null;
  let last = Promise.resolve();
  const fit = (url) => (last = last.catch(() => {}).then(async () => {
    const want = sizeFor(url);
    const have = page.viewportSize();
    if (have?.width !== want.width || have?.height !== want.height) await page.setViewportSize(want);
    await cdp.send("Emulation.setDeviceMetricsOverride", { ...want, deviceScaleFactor: 1, mobile: false });
  }));
  page.on("framenavigated", (frame) => {
    if (frame === page.mainFrame()) fit(frame.url()).catch(() => {});
  });
  try {
    cdp = await page.context().newCDPSession(page);
    await cdp.send("WebAuthn.enable");
    await fit(page.url());
  } catch {
    sized.delete(page);
  }
};
