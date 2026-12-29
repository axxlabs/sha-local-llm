// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Copyright (C) 2026 Axxlabs Limited
// One browser per person, each with a real profile of its own.
//
// A browser keeps everything a site stores (cookies, IndexedDB with its WebCrypto keys, service workers, caches)
// only in its profile folder: an exported copy loses what can't be exported (seen: WhatsApp Web unlinked after
// every restart, its keys gone). So each person gets a Playwright MCP of their own with `--user-data-dir` under
// /profiles, the person's folder inside the encrypted mount (gocryptfs, unlocked by sha-profiles.service). The
// agent asks this supervisor, on the browser's own network, which port a person's browser listens on.
//
//   POST /start  {"id": "<account id>"}      → {"port": N}   starts it if needed (id "probe": no profile, for
//                                                             reading the tool definitions)
//   POST /stop   {"id": ...}                 → {}            stops it; the profile stays
//   POST /forget {"id": ...}                 → {}            stops it and deletes the whole profile (Clear browser)
//
// The screen: what the Browser panel shows, and the person's input, over each Chromium's
// own debugging port (inside this container only), never through Playwright MCP, which would serialise it with
// the model's calls and wait at least 0.5 s after each.
//   POST /screen/start {"id": ..., "target": T} → {}          streams the page of target T; one stream per target
//                                                             (409: no browser or no such page)
//   GET  /screen/next?id=..&target=T&frame=N&state=M → 200/204/410  waits up to 25 s for a frame newer than N or a
//        state newer than M: header X-State (base64 JSON {m, url, back, forward, dialog, tabs, pages, target}), X-Frame (n), X-Size
//        ("w,h", page CSS px), body the JPEG or empty. 204: nothing new; 410: no stream (start again).
//   POST /screen/input {"id": ..., "target": T, "ev": [...]} → {} does the person's events on target T, in order (400: a
//                                                             bad event; 410: no stream of T)
//   POST /screen/stop  {"id": ..., "target": T, "by": B} → {} B no longer streams T; T stops when no one does
//   POST /window       {"id": ..., "url": "about:blank#sha-…"} → {"target": T}  opens a window of the first window's
//                                                             size and place on that address; with "proxy": P (a
//                                                             home port of the proxy), in a browser context of its
//                                                             own whose every request goes to that port
//   POST /window/close {"id": ..., "target": T} → {}          closes the page T, and its context if /window made one
//   POST /homes/close  {"id": ...}              → {}          closes every context /window made in that browser
// Only the agent is served: a request a web page sent (it has an Origin header, or another Host) is refused.
import { execFileSync, spawn } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { readFile, rm } from "node:fs/promises";
import { createRequire } from "node:module";
import { connect } from "node:net";
import http from "node:http";

const PROFILES = "/profiles";
const FIRST_PORT = 8931;
const PORTS = 32;
const ID = /^(?:[a-f0-9]{8,64}|probe)$/;
const TARGET = /^[A-F0-9]{32}$/;
const HOST = "sha-browser:8930"; // the only Host the agent sends
const browsers = new Map(); // id → { port, child, ready }
const homes = new Map(); // id → Map(target → browser context that /window made for it)
const freePorts = [];
let nextPort = FIRST_PORT;

const require = createRequire(import.meta.url);
const { chromium } = require("/app/node_modules/playwright-core");
const CONFIG = "/tmp/sha-browser-config.json";
const chromeMajor = execFileSync(chromium.executablePath(), ["--version"], { encoding: "utf8" }).match(/ (\d+)\./)[1];
const config = JSON.parse(readFileSync("/etc/sha-browser/config.json", "utf8"));
Object.assign(config.browser.contextOptions, require("/etc/sha-browser/device.cjs").phone(chromeMajor));
writeFileSync(CONFIG, JSON.stringify(config));

// The browsers never open sha's own services: the search, the model, this supervisor, each other.
const PROXY = new URL(config.browser.launchOptions.args.find((a) => a.startsWith("--proxy-server=")).split("=")[1]);
const HOME_PORTS = [3200, 3231];
const BLOCKED = ["http://sha-llm:8081", "http://sha-llm-upstream:8081", "http://sha-privatemode:8080", "http://sha-browser:8930"]
  .concat(Array.from({ length: PORTS }, (_, i) => `http://sha-browser:${FIRST_PORT + i}`))
  .join(";");

function args(id, port) {
  const own = id === "probe" ? ["--isolated"] : ["--user-data-dir", `${PROFILES}/${id}`, "--shared-browser-context"];
  return [
    "/app/cli.js",
    "--browser", "chromium",
    "--config", CONFIG,
    "--host", "0.0.0.0", "--port", String(port), "--allowed-hosts", `sha-browser:${port}`,
    "--caps", "vision", "--image-responses", "allow",
    "--blocked-origins", BLOCKED,
    ...own,
  ];
}

function listening(port) {
  return new Promise((resolve) => {
    const s = connect(port, "127.0.0.1", () => {
      s.end();
      resolve(true);
    });
    s.on("error", () => resolve(false));
  });
}

async function start(id) {
  const known = browsers.get(id);
  if (known && known.child.exitCode === null) return known.ready;
  if (!freePorts.length && nextPort >= FIRST_PORT + PORTS) throw new Error(`${PORTS} browsers run: no port for one more`);
  const port = freePorts.pop() ?? nextPort++;
  // A profile left locked by a browser that didn't exit cleanly (the container stopped): Chromium refuses it.
  if (id !== "probe") {
    // And its DevToolsActivePort, so the screen never reads a port of a browser that's gone.
    for (const f of ["SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"]) {
      await rm(`${PROFILES}/${id}/${f}`, { force: true });
    }
  }
  const child = spawn(process.execPath, args(id, port), { stdio: ["ignore", "inherit", "inherit"] });
  const entry = { port, child, ready: null };
  entry.ready = (async () => {
    for (let i = 0; i < 300; i++) {
      if (child.exitCode !== null) throw new Error(`the browser for ${id} exited (${child.exitCode})`);
      if (await listening(port)) return port;
      await new Promise((r) => setTimeout(r, 100));
    }
    throw new Error("the browser didn't start in 30 s");
  })();
  child.on("exit", () => {
    endScreens(id);
    homes.delete(id);
    if (browsers.get(id) === entry) browsers.delete(id);
    freePorts.push(port);
  });
  browsers.set(id, entry);
  return entry.ready;
}

async function stop(id) {
  endScreens(id);
  const known = browsers.get(id);
  if (!known) return;
  browsers.delete(id);
  if (known.child.exitCode !== null) return;
  const exited = new Promise((r) => known.child.once("exit", r));
  known.child.kill("SIGINT"); // Playwright MCP closes the browser cleanly: its profile written out (cookies too)
  const late = setTimeout(() => known.child.kill("SIGKILL"), 10_000);
  await exited;
  clearTimeout(late);
}

async function forget(id) {
  if (id === "probe") return;
  await stop(id);
  await rm(`${PROFILES}/${id}`, { recursive: true, force: true });
}

// ---- The screen

const QUALITY = 55; // JPEG
const MAX_SIDE = 1280; // px
const MAX_JPEG = 1_000_000; // bytes: a larger image is dropped
const ACK_MS = 150; // at most one image each 150 ms, none while the page doesn't change
const WAIT_MS = 25_000; // a /screen/next with nothing new
const ATTACH_MS = 2000;
const IDLE_MS = 60_000;
const MARK = /^about:blank#sha-[0-9a-f]{16}$/;
const PRESS_MS = 500; // a second press within 500 ms and 4 px is a double click
const KEYS = {
  Enter: [13, "\r"], Backspace: [8], Tab: [9], Escape: [27], Delete: [46], ArrowUp: [38], ArrowDown: [40],
  ArrowLeft: [37], ArrowRight: [39], Home: [36], End: [35], PageUp: [33], PageDown: [34], Space: [32, " "],
}; // the keys the panel sends by name; and A, C, X, Z, Y with Ctrl or Meta
const screens = new Map(); // "id/target" → Screen
const endScreens = (id) => [...screens.values()].filter((s) => s.id === id).forEach((s) => s.end());
let counter = 0; // frame and state numbers, rising across this supervisor's streams

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const int = (v, lo, hi) => Number.isInteger(v) && v >= lo && v <= hi;

class Screen {
  constructor(id, ws, target) {
    this.id = id;
    this.key = `${id}/${target}`;
    this.ws = ws;
    this.calls = new Map();
    this.seq = 0;
    this.want = target;
    this.target = null; // the page's target id
    this.session = null; // the CDP session on it
    this.frame = null; // the newest image: { n, jpeg, w, h }
    this.pages = new Map(); // the browser's open pages (tabs): target id → address
    this.state = { m: ++counter, url: "", back: false, forward: false, dialog: null, tabs: 0, pages: [], target: "" };
    this.waiters = new Set();
    this.owners = new Set();
    this.polled = Date.now();
    this.owed = 0; // images not acknowledged yet
    this.acking = false;
    this.acked = 0; // when the last acknowledgement went
    this.ackId = 0;
    this.press = null; // the last press, for double clicks
    this.down = 0; // the click count of a button held down, else 0
    this.input = Promise.resolve(); // each batch after the one before
    ws.onmessage = (m) => this.receive(JSON.parse(m.data));
    ws.onclose = () => this.end();
  }

  send(method, params = {}, session = this.session) {
    if (this.ws.readyState !== WebSocket.OPEN) return Promise.reject(new Error("the browser is gone"));
    const id = ++this.seq;
    this.ws.send(JSON.stringify({ id, method, params, ...(session ? { sessionId: session } : {}) }));
    return new Promise((ok, bad) => this.calls.set(id, { ok, bad }));
  }

  receive(msg) {
    const call = msg.id !== undefined && this.calls.get(msg.id);
    if (call) {
      this.calls.delete(msg.id);
      return msg.error ? call.bad(new Error(msg.error.message)) : call.ok(msg.result);
    }
    this.on(msg.method, msg.params ?? {}, msg.sessionId).catch(() => {}); // the page went meanwhile
  }

  async on(method, p, session) {
    if ((method === "Target.targetCreated" || method === "Target.targetInfoChanged") && p.targetInfo.type === "page") {
      this.count(p.targetInfo.targetId, p.targetInfo.url);
    }
    if (method === "Target.targetDestroyed") this.count(p.targetId, null);
    if (method === "Target.targetDestroyed" && p.targetId === this.target) return this.end();
    if (method === "Target.detachedFromTarget" && p.sessionId === this.session) return this.end();
    if (session !== this.session) return;
    if (method === "Page.screencastFrame") return this.image(p);
    if (method === "Page.frameNavigated" && !p.frame.parentId) {
      this.set({ url: p.frame.url }); // the history isn't there yet while a page of another site commits
      return this.history();
    }
    if (method === "Page.loadEventFired" || (method === "Page.navigatedWithinDocument" && p.frameId === this.target)) {
      return this.history();
    }
    if (method === "Page.javascriptDialogOpening") {
      return this.set({ dialog: { kind: p.type, text: String(p.message).slice(0, 500) } });
    }
    if (method === "Page.javascriptDialogClosed") return this.set({ dialog: null });
  }

  async attach() {
    const { targetInfos } = await this.send("Target.getTargets", {}, null);
    const pages = targetInfos.filter((t) => t.type === "page");
    this.pages = new Map(pages.map((t) => [t.targetId, t.url]));
    const page = pages.find((t) => t.targetId === this.want);
    if (!page) throw Object.assign(new Error("no such page"), { code: 409 });
    this.target = page.targetId;
    this.set({ tabs: this.pages.size, pages: [...this.pages], target: this.target, url: page.url });
    const { sessionId } = await this.send("Target.attachToTarget", { targetId: page.targetId, flatten: true }, null);
    this.session = sessionId;
    const size = { maxWidth: MAX_SIDE, maxHeight: MAX_SIDE, everyNthFrame: 1 };
    const enabled = this.send("Page.enable").then(() => this.history()).catch(() => {});
    const cast = this.send("Page.startScreencast", { format: "jpeg", quality: QUALITY, ...size }).catch(() => {});
    await Promise.race([Promise.all([enabled, cast]), sleep(ATTACH_MS)]);
  }

  count(id, url) {
    if (url === null) this.pages.delete(id);
    else this.pages.set(id, url);
    this.set({ tabs: this.pages.size, pages: [...this.pages] });
  }

  image(p) {
    this.owed++;
    this.ackId = p.sessionId;
    this.pace();
    const jpeg = Buffer.from(p.data, "base64");
    if (jpeg.length > MAX_JPEG) return;
    const [w, h] = [Math.round(p.metadata.deviceWidth), Math.round(p.metadata.deviceHeight)];
    this.frame = { n: ++counter, jpeg, w, h };
    this.wake();
  }

  // Each image is acknowledged, the next no sooner than 150 ms after the one before: Chromium makes the next only then.
  pace() {
    if (this.acking || !this.owed) return;
    this.acking = true;
    setTimeout(() => {
      this.acking = false;
      this.owed--;
      this.acked = Date.now();
      this.send("Page.screencastFrameAck", { sessionId: this.ackId }).catch(() => {});
      this.pace();
    }, Math.max(0, this.acked + ACK_MS - Date.now()));
  }

  async history() {
    const { currentIndex: i, entries } = await this.send("Page.getNavigationHistory");
    this.set({ url: entries[i]?.url ?? "", back: i > 0, forward: i < entries.length - 1 });
  }

  set(changes) {
    const next = { ...this.state, ...changes };
    if (JSON.stringify(next) === JSON.stringify(this.state)) return;
    this.state = { ...next, m: ++counter };
    this.wake();
  }

  wake() {
    for (const w of this.waiters) w();
  }

  end() {
    if (screens.get(this.key) === this) screens.delete(this.key);
    if (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING) this.ws.close();
    for (const c of this.calls.values()) c.bad(new Error("the browser is gone"));
    this.calls.clear();
    this.wake();
  }

  // The person's events, checked whole first: one bad event refuses the batch.
  valid(ev) {
    const { w, h } = this.frame ?? { w: 0, h: 0 };
    const at = (e) => int(e[1], 0, 500) && int(e[2], 0, w - 1) && int(e[3], 0, h - 1);
    return Array.isArray(ev) && ev.length <= 64 && ev.every((e) => Array.isArray(e) && ({
      m: () => e.length === 4 && at(e),
      d: () => e.length === 4 && at(e),
      u: () => e.length === 4 && at(e),
      w: () => e.length === 6 && at(e) && int(e[4], -10_000, 10_000) && int(e[5], -10_000, 10_000),
      k: () => e.length === 4 && int(e[1], 0, 500) && int(e[3], 0, 15) &&
        typeof e[2] === "string" && (Object.hasOwn(KEYS, e[2]) || (/^[ACXZY]$/.test(e[2]) && (e[3] & 6) !== 0)),
      t: () => e.length === 3 && int(e[1], 0, 500) && typeof e[2] === "string" && e[2].length > 0 && e[2].length <= 2000,
      b: () => e.length === 1,
      f: () => e.length === 1,
      n: () => e.length === 2 && typeof e[1] === "string" && e[1].length <= 4096 && /^https?:\/\//i.test(e[1]),
      j: () => (e.length === 2 || (e.length === 3 && typeof e[2] === "string" && e[2].length <= 2000)) &&
        typeof e[1] === "boolean",
    })[e[0]]?.());
  }

  async act(ev) {
    const session = this.session;
    if (!session) return;
    const live = () => this.session === session;
    const send = (method, params) => (live() ? this.send(method, params, session) : Promise.resolve());
    for (const e of ev) {
      if (typeof e[1] === "number") await sleep(Math.min(e[1], 50)); // a drag keeps its shape
      if (!live()) return;
      await this.event(e, send, live).catch(() => {}); // an event the page didn't take (no dialog to answer): the next one goes
    }
  }

  async event(e, send, live) {
    const [kind, , x, y] = e;
    const mouse = (type, more) => send("Input.dispatchMouseEvent", { type, x, y, ...more });
    const key = (type, more) => send("Input.dispatchKeyEvent", { type, ...more });
    if (kind === "m") return mouse("mouseMoved", this.down ? { button: "left", buttons: 1 } : {});
    if (kind === "d") {
      const now = Date.now();
      const near = (p) => now - p.t < PRESS_MS && Math.abs(p.x - x) <= 4 && Math.abs(p.y - y) <= 4;
      this.down = this.press && near(this.press) ? 2 : 1;
      this.press = this.down === 1 ? { t: now, x, y } : null;
      return mouse("mousePressed", { button: "left", buttons: 1, clickCount: this.down });
    }
    if (kind === "u") {
      const clickCount = this.down || 1;
      this.down = 0;
      return mouse("mouseReleased", { button: "left", buttons: 0, clickCount });
    }
    if (kind === "w") return mouse("mouseWheel", { deltaX: e[4], deltaY: e[5] });
    if (kind === "k") return this.stroke(e[2], e[3], key);
    if (kind === "t") return this.type(e[2], key, send, live);
    if (kind === "b" || kind === "f") return this.go(kind === "b" ? -1 : 1, send);
    if (kind === "n") return send("Page.navigate", { url: e[1], transitionType: "typed" });
    if (kind === "j") return send("Page.handleJavaScriptDialog", { accept: e[1], promptText: e[2] ?? "" });
  }

  async stroke(name, modifiers, key) {
    const named = KEYS[name];
    const k = named
      ? { key: name === "Space" ? " " : name, code: name, windowsVirtualKeyCode: named[0], modifiers }
      : { key: name.toLowerCase(), code: `Key${name}`, windowsVirtualKeyCode: name.charCodeAt(0), modifiers };
    await key("keyDown", named?.[1] ? { ...k, text: named[1] } : k);
    await key("keyUp", k);
  }

  // Typed text: a key press per character, as a person's; a long text (a paste) at once.
  async type(text, key, send, live) {
    if (text.length > 32) return send("Input.insertText", { text });
    for (const ch of text) {
      if (!live()) return;
      await key("keyDown", { key: ch, text: ch });
      await key("keyUp", { key: ch });
    }
  }

  async go(by, send) {
    const { currentIndex, entries } = (await send("Page.getNavigationHistory")) ?? { entries: [] };
    const to = entries[currentIndex + by];
    if (to) await send("Page.navigateToHistoryEntry", { entryId: to.id });
  }
}

async function screenStart(id, target, by) {
  if (typeof target !== "string" || !TARGET.test(target)) throw Object.assign(new Error("bad target"), { code: 400 });
  const key = `${id}/${target}`;
  if (screens.has(key)) return screens.get(key).owners.add(by);
  if (!browsers.has(id) || id === "probe") throw Object.assign(new Error("no browser"), { code: 409 });
  let ws;
  try {
    const [port, path] = (await readFile(`${PROFILES}/${id}/DevToolsActivePort`, "utf8")).trim().split("\n");
    ws = new WebSocket(`ws://127.0.0.1:${Number(port)}${path}`);
    await new Promise((ok, bad) => {
      ws.onopen = ok;
      ws.onerror = () => bad(new Error("no browser"));
    });
  } catch {
    throw Object.assign(new Error("no browser"), { code: 409 }); // Chromium starts at the browser's first tool call
  }
  if (screens.has(key)) {
    ws.close();
    return screens.get(key).owners.add(by);
  }
  const screen = new Screen(id, ws, target);
  screen.owners.add(by);
  screens.set(key, screen);
  try {
    await screen.attach();
    await screen.send("Target.setDiscoverTargets", { discover: true }, null); // a page that opens later is counted
  } catch (e) {
    screen.end();
    throw e;
  }
}

function screenStop(id, target, by) {
  const screen = screens.get(`${id}/${target}`);
  screen?.owners.delete(by);
  if (screen && !screen.owners.size) screen.end();
}

setInterval(() => {
  for (const screen of screens.values()) if (!screen.waiters.size && Date.now() - screen.polled > IDLE_MS) screen.end();
}, IDLE_MS / 4).unref();

async function browserCall(id, work) {
  if (!browsers.has(id) || id === "probe") throw Object.assign(new Error("no browser"), { code: 409 });
  let ws;
  try {
    const [port, path] = (await readFile(`${PROFILES}/${id}/DevToolsActivePort`, "utf8")).trim().split("\n");
    ws = new WebSocket(`ws://127.0.0.1:${Number(port)}${path}`);
    await new Promise((ok, bad) => {
      ws.onopen = ok;
      ws.onerror = () => bad(new Error("no browser"));
    });
  } catch {
    throw Object.assign(new Error("no browser"), { code: 409 });
  }
  const calls = new Map();
  let seq = 0;
  ws.onmessage = (m) => {
    const msg = JSON.parse(m.data);
    const call = calls.get(msg.id);
    if (!call) return;
    calls.delete(msg.id);
    msg.error ? call.bad(new Error(msg.error.message)) : call.ok(msg.result);
  };
  const send = (method, params = {}) =>
    new Promise((ok, bad) => {
      calls.set(++seq, { ok, bad });
      ws.send(JSON.stringify({ id: seq, method, params }));
    });
  try {
    return await work(send);
  } finally {
    ws.close();
  }
}

function newWindow(id, url, proxy) {
  if (typeof url !== "string" || !MARK.test(url)) throw Object.assign(new Error("bad url"), { code: 400 });
  if (proxy !== undefined && !int(proxy, ...HOME_PORTS)) throw Object.assign(new Error("bad proxy"), { code: 400 });
  return browserCall(id, async (send) => {
    const first = (await send("Target.getTargets")).targetInfos.find((t) => t.type === "page");
    if (!first) throw Object.assign(new Error("no window"), { code: 409 });
    const { bounds } = await send("Browser.getWindowForTarget", { targetId: first.targetId });
    const { left, top, width, height } = bounds;
    const place = { url, newWindow: true, left, top, width, height };
    if (proxy === undefined) return { target: (await send("Target.createTarget", place)).targetId };
    // No bypass: loopback goes to the proxy too, as in the profile's context.
    const { browserContextId } = await send("Target.createBrowserContext", {
      proxyServer: `http://${PROXY.hostname}:${proxy}`, proxyBypassList: "<-loopback>", disposeOnDetach: false,
    });
    try {
      const { targetId } = await send("Target.createTarget", { ...place, browserContextId });
      if (!homes.has(id)) homes.set(id, new Map());
      homes.get(id).set(targetId, browserContextId);
      return { target: targetId };
    } catch (e) {
      await send("Target.disposeBrowserContext", { browserContextId }).catch(() => {});
      throw e;
    }
  });
}

function closeWindow(id, target) {
  if (typeof target !== "string" || !TARGET.test(target)) throw Object.assign(new Error("bad target"), { code: 400 });
  const browserContextId = homes.get(id)?.get(target);
  homes.get(id)?.delete(target);
  return browserCall(id, (send) =>
    browserContextId
      ? send("Target.disposeBrowserContext", { browserContextId })
      : send("Target.closeTarget", { targetId: target }));
}

async function closeHomes(id) {
  const made = [...(homes.get(id)?.values() ?? [])];
  homes.delete(id);
  if (!made.length) return;
  await browserCall(id, async (send) => {
    for (const browserContextId of made) await send("Target.disposeBrowserContext", { browserContextId }).catch(() => {});
  });
}

async function screenNext(q, res) {
  const screen = screens.get(`${q.get("id")}/${q.get("target")}`);
  if (screen) screen.polled = Date.now();
  const [frame, state] = [Number(q.get("frame")) || 0, Number(q.get("state")) || 0];
  const fresh = () => (screen.frame?.n ?? 0) > frame || screen.state.m > state;
  if (screen && !fresh()) {
    await new Promise((done) => {
      const finish = () => {
        clearTimeout(timer);
        screen.waiters.delete(finish);
        done();
      };
      const timer = setTimeout(finish, WAIT_MS);
      screen.waiters.add(finish);
      res.on("close", finish);
    });
  }
  if (!screen || screens.get(screen.key) !== screen) return res.writeHead(410).end();
  if (!fresh()) return res.writeHead(204).end();
  const image = (screen.frame?.n ?? 0) > frame ? screen.frame : null;
  res.writeHead(200, {
    "Content-Type": "image/jpeg",
    "X-State": Buffer.from(JSON.stringify(screen.state)).toString("base64"),
    "X-Frame": String(screen.frame?.n ?? 0),
    "X-Size": screen.frame ? `${screen.frame.w},${screen.frame.h}` : "0,0",
  });
  res.end(image?.jpeg);
}

async function screenInput(id, ev, target) {
  const screen = screens.get(`${id}/${target}`);
  if (!screen) throw Object.assign(new Error("no stream"), { code: 410 });
  if (!screen.valid(ev)) throw Object.assign(new Error("bad event"), { code: 400 });
  const done = screen.input.then(() => screen.act(ev));
  screen.input = done.catch(() => {});
  await done;
}

const server = http.createServer(async (req, res) => {
  const reply = (code, body) => {
    res.writeHead(code, { "Content-Type": "application/json" });
    res.end(JSON.stringify(body));
  };
  // A page in a browser can reach this address too: what it sends has an Origin header, or names another host.
  if (req.headers.origin !== undefined || req.headers.host !== HOST) return reply(403, { error: "refused" });
  const url = new URL(req.url, `http://${HOST}`);
  const path = url.pathname;
  if (req.method === "GET" && path === "/screen/next") {
    const id = url.searchParams.get("id");
    if (typeof id !== "string" || !ID.test(id)) return reply(400, { error: "bad id" });
    return screenNext(url.searchParams, res);
  }
  if (req.method !== "POST") return reply(405, { error: "POST only" });
  const limit = path === "/screen/input" ? 32_000 : 1000;
  let raw = "";
  for await (const chunk of req) {
    raw += chunk;
    if (raw.length > limit) return reply(413, { error: "too large" });
  }
  let body;
  try {
    body = JSON.parse(raw);
  } catch {
    return reply(400, { error: "bad JSON" });
  }
  const id = body?.id;
  if (typeof id !== "string" || !ID.test(id)) return reply(400, { error: "bad id" });
  try {
    if (path === "/start") return reply(200, { port: await start(id) });
    if (path === "/stop") return reply(200, (await stop(id), {}));
    if (path === "/forget") return reply(200, (await forget(id), {}));
    if (path === "/screen/start") return reply(200, (await screenStart(id, body.target, body.by), {}));
    if (path === "/window") return reply(200, await newWindow(id, body.url, body.proxy));
    if (path === "/window/close") return reply(200, (await closeWindow(id, body.target), {}));
    if (path === "/homes/close") return reply(200, (await closeHomes(id), {}));
    if (path === "/screen/input") return reply(200, (await screenInput(id, body.ev, body.target), {}));
    if (path === "/screen/stop") return reply(200, (screenStop(id, body.target, body.by), {}));
    return reply(404, { error: "unknown" });
  } catch (e) {
    return reply(e.code ?? 500, { error: String(e?.message ?? e) });
  }
});

for (const sig of ["SIGTERM", "SIGINT"]) {
  process.on(sig, async () => {
    await Promise.all([...browsers.keys()].map(stop)); // every profile closed cleanly
    process.exit(0);
  });
}

server.listen(8930, "0.0.0.0", () => console.log("sha browser supervisor on :8930"));
