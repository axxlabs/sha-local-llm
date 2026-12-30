// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Copyright (C) 2026 Axxlabs Limited
// Runs in every page before the page's own scripts.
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

// This browser has no passkey and no security key, and every frame's page learns it: the checks answer no, and a
// request fails at once as one the person cancelled, so the site offers its other sign-in. A conditional request
// (the passkeys offered in a field's autofill) waits until the page ends it, as in a browser with none saved.
(() => {
  if (!window.PublicKeyCredential) return;
  const answer = (owner, name, apply) => {
    if (owner[name]) owner[name] = new Proxy(owner[name], { apply });
  };
  const refused = () => Promise.reject(new DOMException(
    "The operation either timed out or was not allowed. See: https://www.w3.org/TR/webauthn-2/#sctn-privacy-considerations-client.",
    "NotAllowedError"));
  const waiting = (signal) => new Promise((_, reject) => {
    signal?.throwIfAborted();
    signal?.addEventListener("abort", () => reject(signal.reason));
  });
  for (const name of ["isUserVerifyingPlatformAuthenticatorAvailable", "isConditionalMediationAvailable"]) {
    answer(PublicKeyCredential, name, () => Promise.resolve(false));
  }
  answer(PublicKeyCredential, "getClientCapabilities", async (has, self, args) =>
    Object.fromEntries(Object.keys(await Reflect.apply(has, self, args)).map((name) => [name, false])));
  answer(CredentialsContainer.prototype, "create", (create, self, args) =>
    args[0]?.publicKey ? refused() : Reflect.apply(create, self, args));
  answer(CredentialsContainer.prototype, "get", (get, self, args) =>
    !args[0]?.publicKey ? Reflect.apply(get, self, args)
      : args[0].mediation === "conditional" ? waiting(args[0].signal) : refused());
})();

// A link or form aimed at a new tab or window opens in this one, and so does window.open with an
// address. Anything else that opens a page, one-tab.cjs moves into its opener's tab.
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
