// SPDX-License-Identifier: AGPL-3.0-or-later
// Copyright (C) 2026 Axxlabs Limited
const SIZE = { width: 412, height: 839 };
const SCREEN = { width: 412, height: 915 };
const DESKTOP_HOSTS = new Set(["web.whatsapp.com"]);

const phoneAgent = (major) =>
  `Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major}.0.0.0 Mobile Safari/537.36`;

exports.phone = (major) => ({
  userAgent: phoneAgent(major), viewport: SIZE, screen: SCREEN, deviceScaleFactor: 1, isMobile: true, hasTouch: true,
});

const identities = (desktopAgent, major) => ({
  phone: {
    agent: phoneAgent(major), navigator: "Linux armv81",
    hints: { platform: "Android", platformVersion: "10", architecture: "arm", model: "Pixel 4", mobile: true },
  },
  desktop: {
    agent: desktopAgent, navigator: "Linux x86_64",
    hints: { platform: "Linux", platformVersion: "", architecture: "x86", model: "", mobile: false },
  },
});

const wanted = (url) => {
  try {
    return DESKTOP_HOSTS.has(new URL(url).hostname) ? "desktop" : "phone";
  } catch {
    return "phone";
  }
};

const withIdentity = (headers, id) => {
  const set = { "user-agent": id.agent, "sec-ch-ua-mobile": id.hints.mobile ? "?1" : "?0", "sec-ch-ua-platform": `"${id.hints.platform}"` };
  return Object.entries(headers).map(([name, value]) => ({ name, value: set[name.toLowerCase()] ?? value }));
};

exports.default = async ({ page }) => {
  try {
    const cdp = await page.context().newCDPSession(page);
    const { userAgent, product } = await cdp.send("Browser.getVersion");
    const all = identities(userAgent, product.split("/")[1].split(".")[0]);
    const { frameTree } = await cdp.send("Page.getFrameTree");
    const main = frameTree.frame.id;
    const acceptLanguage = await page.evaluate(() => navigator.languages.join(","));
    let now = null;
    const become = (name) => {
      if (name === now) return;
      now = name;
      const id = all[name];
      return Promise.all([
        cdp.send("Emulation.setUserAgentOverride", {
          userAgent: id.agent, acceptLanguage, platform: id.navigator, userAgentMetadata: id.hints,
        }),
        cdp.send("Emulation.setDeviceMetricsOverride", {
          ...SIZE, deviceScaleFactor: 1, mobile: id.hints.mobile, screenWidth: SCREEN.width, screenHeight: SCREEN.height,
        }),
      ]);
    };
    cdp.on("Fetch.requestPaused", async (p) => {
      try {
        if (p.frameId !== main) return await cdp.send("Fetch.continueRequest", { requestId: p.requestId });
        const changed = become(wanted(p.request.url));
        await cdp.send("Fetch.continueRequest", { requestId: p.requestId, headers: withIdentity(p.request.headers, all[now]) });
        await changed;
      } catch {}
    });
    cdp.on("Page.frameNavigated", (p) => {
      if (!p.frame.parentId) become(wanted(p.frame.url))?.catch(() => {});
    });
    await cdp.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 5 });
    await cdp.send("Page.enable");
    await cdp.send("Fetch.enable", { patterns: [{ urlPattern: "*", resourceType: "Document", requestStage: "Request" }] });
    await become(wanted(page.url()));
  } catch {}
};
