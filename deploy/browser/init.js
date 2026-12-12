// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Copyright (C) 2026 Axxlabs Limited
// Runs in every page before the page's own scripts (SPEC §3.4).
// The page's console calls never reach DevTools: an object logged to the console is previewed over CDP, which a
// page can detect. Nobody reads this browser's console. Proxies keep the functions looking native.
(() => {
  const names = ["debug", "log", "info", "warn", "error", "dir", "dirxml", "table", "trace", "group",
    "groupCollapsed", "assert", "count", "timeLog"];
  for (const name of names) {
    const f = console[name];
    if (typeof f === "function") console[name] = new Proxy(f, { apply() { return undefined; } });
  }
})();

// One tab per person: a link or form aimed at a new tab or window opens in this one, and so does window.open with an
// address. Anything else that opens a page, one-tab.cjs moves into the first tab.
(() => {
  if (window !== window.top) return;
  const frame = (name) => [...document.getElementsByName(name)].some((el) => /^i?frame$/i.test(el.tagName));
  const elsewhere = (el) => {
    const target = (el.getAttribute("target") ?? document.querySelector("base[target]")?.getAttribute("target") ?? "").trim();
    return target !== "" && !/^_(self|parent|top)$/i.test(target) && !frame(target);
  };
  const here = (e) => {
    const el = e.type === "submit" ? e.target : e.target?.closest?.("a[href], area[href]");
    if (el && elsewhere(el)) el.setAttribute("target", "_self");
  };
  window.addEventListener("click", here, true);
  window.addEventListener("submit", here, true);
  window.open = new Proxy(window.open, {
    apply(open, self, args) {
      if (args[0] === undefined || args[0] === null || String(args[0]) === "") return Reflect.apply(open, self, args);
      location.assign(new URL(String(args[0]), location.href).href);
      return null;
    },
  });
})();
