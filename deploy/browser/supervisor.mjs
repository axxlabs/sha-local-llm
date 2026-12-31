// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Copyright (C) 2026 Axxlabs Limited
// One person's browser, with a real profile of its own, in a container of its own.
//
// A browser keeps everything a site stores (cookies, IndexedDB with its WebCrypto keys, service workers, caches)
// only in its profile folder: an exported copy loses what can't be exported (seen: WhatsApp Web unlinked after
// every restart, its keys gone). So the person's Playwright MCP has `--user-data-dir` /profile, the person's own
// encrypted folder (gocryptfs, mounted by start.sh with the person's own key). This container holds nothing of
// anyone else: a page that breaks out of Chromium finds one person's browser.
//
// The agent is served on one socket, which systemd listens on and passes here (fd 3): its file is outside this
// container, so nothing in a browser container can open another's. The person's id is in SHA_PERSON ("probe": the
// container of no one's, for reading the tool definitions); a call that names another is refused.
//
//   POST /start  {"id": "<account id>"}      → {}            starts the browser if needed
//   *    /mcp                                                 the browser's Playwright MCP (inside this container
//                                                             only), passed through
//   POST /stop   {"id": ...}                 → {}            stops it; the profile stays
//   POST /forget {"id": ...}                 → {}            stops it and deletes the whole profile (Clear browser)
//
// The screen: what the Browser panel shows, and the person's input, over each Chromium's
// own debugging port (inside this container only), never through Playwright MCP, which would serialise it with
// the model's calls and wait at least 0.5 s after each.
//   POST /screen/start {"id": ..., "target": T} → {}          streams the page of target T; one stream per target
//                                                             (409: no browser or no such page)
//   GET  /screen/next?id=..&target=T&frame=N&state=M → 200/204/410  waits up to 25 s for a frame newer than N or a
//        state newer than M: header X-State (base64 JSON {m, url, back, forward, dialog, box, tabs, pages, target}), X-Frame (n), X-Size
//        ("w,h", page CSS px), body the JPEG or empty. 204: nothing new; 410: no stream (start again).
//   POST /screen/input {"id": ..., "target": T, "ev": [...]} → {} does the person's events on target T, in order (400: a
//                                                             bad event; 410: no stream of T)
// A box of Chromium itself over a page (a sign-in, a permission, "Open …?", print, any other) is in no page image
// and takes the page's input. Each browser has a display of its own, and Chromium's own list of its windows' boxes
// is read (its UI inspection port, inside this container only). While a box is open over a streamed page, `box`
// names it, the images are of the browser's window on its display, and the pointer, keys and text go to the
// display, so the box is seen and worked as the page is. Text for a box goes to the display only.
//   POST /box/close    {"id": ..., "target": T} → {"box": B, "closed": bool}  Escape for the box over T ("": none)
//   POST /screen/stop  {"id": ..., "target": T, "by": B} → {} B no longer streams T; T stops when no one does
//   POST /window       {"id": ..., "url": "about:blank#sha-…"} → {"target": T}  opens a window of the first window's
//                                                             size and place on that address; with "proxy": P (a
//                                                             home port of the proxy), in a browser context of its
//                                                             own whose every request goes to that port
//   POST /window/close {"id": ..., "target": T} → {}          closes the page T, and its context if /window made one
//   POST /homes/close  {"id": ...}              → {}          closes every context /window made in that browser
// Only the agent is served: a request a web page sent (it has an Origin header, or another Host) is refused.
import { execFile, execFileSync, spawn } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { readdir, readFile, rm } from "node:fs/promises";
import { createRequire } from "node:module";
import { connect } from "node:net";
import http from "node:http";

const PROFILE = "/profile";
const PERSON = process.env.SHA_PERSON;
const PORT = 8931; // the Playwright MCP, on this container's loopback
const TARGET = /^[A-F0-9]{32}$/;
const HOST = "sha-browser"; // the only Host the agent sends
const browsers = new Map(); // id → { port, child, ready }
const homes = new Map(); // id → Map(target → browser context that /window made for it)

const require = createRequire(import.meta.url);
const { chromium } = require("/app/node_modules/playwright-core");
const { jpegjs } = require("/app/node_modules/playwright-core/lib/utilsBundle");
const CONFIG = "/tmp/sha-browser-config";
const UI_PORT = 100; // a browser's UI inspection port: its own port + 100
const DISPLAY = 100; // a browser's display: :100 for the first port
const DISPLAY_SIZE = { w: 520, h: 1000 };
const displays = new Map(); // port → its Xvfb
const chromeMajor = execFileSync(chromium.executablePath(), ["--version"], { encoding: "utf8" }).match(/ (\d+)\./)[1];
const config = JSON.parse(readFileSync("/etc/sha-browser/config.json", "utf8"));
Object.assign(config.browser.contextOptions, require("/etc/sha-browser/device.cjs").phone(chromeMajor));
const configFor = (port) => {
  const own = structuredClone(config);
  own.browser.launchOptions.args.push(`--enable-ui-devtools=${port + UI_PORT}`);
  writeFileSync(`${CONFIG}-${port}.json`, JSON.stringify(own));
  return `${CONFIG}-${port}.json`;
};
const displayOf = (port) => port - PORT + DISPLAY;
const displayFolder = (port) => `/tmp/sha-display-${displayOf(port)}`;

function display(port) {
  if (displays.has(port)) return;
  mkdirSync(displayFolder(port), { recursive: true });
  const size = `${DISPLAY_SIZE.w}x${DISPLAY_SIZE.h}x24`;
  const xvfb = spawn("Xvfb", [`:${displayOf(port)}`, "-screen", "0", size, "-nolisten", "tcp", "-fbdir", displayFolder(port)], { stdio: "ignore" });
  displays.set(port, xvfb);
  xvfb.on("exit", () => displays.get(port) === xvfb && displays.delete(port));
}

// The browser never opens sha's own services: the search, the model, its own Playwright MCP.
const PROXY = new URL(config.browser.launchOptions.args.find((a) => a.startsWith("--proxy-server=")).split("=")[1]);
const HOME_PORTS = [3200, 3231];
const BLOCKED = ["http://sha-llm:8081", "http://sha-llm-upstream:8081", "http://sha-privatemode:8080", `http://127.0.0.1:${PORT}`, `http://localhost:${PORT}`].join(";");

function args(port) {
  return [
    "/app/cli.js",
    "--browser", "chromium",
    "--config", configFor(port),
    "--host", "127.0.0.1", "--port", String(port), "--allowed-hosts", `127.0.0.1:${port}`,
    "--caps", "vision", "--image-responses", "allow",
    "--blocked-origins", BLOCKED,
    "--user-data-dir", PROFILE, "--shared-browser-context",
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
  const port = PORT;
  // A profile left locked by a browser that didn't exit cleanly (the container stopped): Chromium refuses it.
  // And its DevToolsActivePort, so the screen never reads a port of a browser that's gone.
  for (const f of ["SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"]) {
    await rm(`${PROFILE}/${f}`, { force: true });
  }
  display(port);
  const env = { ...process.env, DISPLAY: `:${displayOf(port)}` };
  const child = spawn(process.execPath, args(port), { stdio: ["ignore", "inherit", "inherit"], env });
  const entry = { port, child, ready: null };
  entry.ready = (async () => {
    for (let i = 0; i < 300; i++) {
      if (child.exitCode !== null) throw new Error(`the browser for ${id} exited (${child.exitCode})`);
      if (existsSync(`/tmp/.X11-unix/X${displayOf(port)}`) && (await listening(port))) return port;
      await new Promise((r) => setTimeout(r, 100));
    }
    throw new Error("the browser didn't start in 30 s");
  })();
  child.on("exit", () => {
    endScreens(id);
    boxes.get(id)?.end();
    homes.delete(id);
    if (browsers.get(id) === entry) browsers.delete(id);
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
  await stop(id);
  for (const name of await readdir(PROFILE)) await rm(`${PROFILE}/${name}`, { recursive: true, force: true });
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

// ---- Chromium's own boxes

const BOX_MS = 150; // between two images of a window with a box
const SEEN_MS = 1000;
const HIDDEN_MS = 300;
const CORNER = 8; // px
const BOX_QUALITY = 80; // JPEG: text of Chromium's own
const WHEEL = 50; // px of a wheel event per wheel click on the display
// Not boxes: what asks nothing, and a page's own dialog or its question before it is left (`dialog`, `j`).
const NOT_A_BOX = /^(|BrowserWidget|StatusBubble|DownloadBubbleDialog|JavaScript.*|MessageBoxView)$/;
const X_KEYS = {
  Enter: "Return", Backspace: "BackSpace", Tab: "Tab", Escape: "Escape", Delete: "Delete", ArrowUp: "Up", ArrowDown: "Down",
  ArrowLeft: "Left", ArrowRight: "Right", Home: "Home", End: "End", PageUp: "Prior", PageDown: "Next", Space: "space",
};
const boxes = new Map(); // id → Boxes
const fronts = new Map(); // id → the page whose window was last brought to the front of the display
const named = (node) => node.attributes?.[node.attributes.indexOf("name") + 1] ?? "";

// What a browser's windows have open over their pages, from Chromium's UI inspection port: per browser window, in
// the order the windows opened, the names of the boxes shown.
class Boxes {
  constructor(id, port) {
    this.id = id;
    this.port = port;
    this.calls = new Map();
    this.seq = 0;
    this.open = [];
    this.watchers = new Set();
    this.reading = null;
    this.root = null; // Chromium's tree of windows, widgets and views: read once, then kept by its changes
    this.nodes = new Map();
    this.ws = new WebSocket(`ws://127.0.0.1:${port + UI_PORT}/0`);
    this.ready = new Promise((ok, bad) => {
      this.ws.onopen = ok;
      this.ws.onerror = () => bad(new Error("no boxes"));
    }).then(() => this.send("DOM.enable")).then(() => this.send("CSS.enable")).then(() => this.send("DOM.getDocument")).then(({ root }) => {
      this.root = root;
      this.keep(root, null);
      return this.read();
    });
    this.ready.catch(() => this.end());
    this.ws.onclose = () => this.end();
    this.ws.onmessage = (m) => {
      const msg = JSON.parse(m.data);
      const call = this.calls.get(msg.id);
      if (!call) return void (this.changed(msg.method, msg.params) && this.read().catch(() => {}));
      this.calls.delete(msg.id);
      msg.error ? call.bad(new Error(msg.error.message)) : call.ok(msg.result);
    };
  }

  send(method, params = {}) {
    if (this.ws.readyState !== WebSocket.OPEN) return Promise.reject(new Error("no boxes"));
    return new Promise((ok, bad) => {
      this.calls.set(++this.seq, { ok, bad });
      this.ws.send(JSON.stringify({ id: this.seq, method, params }));
    });
  }

  keep(node, parent) {
    node.parent = parent;
    this.nodes.set(node.nodeId, node);
    for (const child of node.children ?? []) this.keep(child, node);
  }

  drop(node) {
    this.nodes.delete(node.nodeId);
    for (const child of node.children ?? []) this.drop(child);
  }

  // A second read of the whole tree would rebuild it in Chromium and send every node as removed.
  changed(method, p) {
    if (method === "DOM.childNodeInserted" && this.nodes.has(p.parentNodeId)) {
      const parent = this.nodes.get(p.parentNodeId);
      parent.children ??= [];
      parent.children.splice(parent.children.findIndex((c) => c.nodeId === p.previousNodeId) + 1, 0, p.node);
      this.keep(p.node, parent);
      return true;
    }
    if (method === "DOM.childNodeRemoved" && this.nodes.has(p.nodeId)) {
      const node = this.nodes.get(p.nodeId);
      node.parent.children = node.parent.children.filter((c) => c !== node);
      this.drop(node);
      return true;
    }
    return false;
  }

  // One read at a time; a change that comes during a read is read after it.
  read() {
    if (this.reading) return (this.again = true), this.reading;
    this.reading = this.list().then((open) => {
      const changed = JSON.stringify(open) !== JSON.stringify(this.open);
      this.open = open;
      this.reading = null;
      if (changed) for (const w of this.watchers) w();
      if (this.again) return (this.again = false), this.read();
    }, (e) => {
      this.reading = null;
      throw e;
    });
    return this.reading;
  }

  async list() {
    const open = [];
    let hidden = false;
    for (const top of (this.root.children ?? []).filter((n) => named(n) === "BrowserWidget")) {
      const shown = [];
      for (const [holder, name] of held(top)) {
        if (await this.visible(holder)) shown.push({ name, holder });
        else hidden = true;
      }
      open.push(shown);
    }
    clearTimeout(this.later); // a box made hidden is shown with no word of it: looked at again
    if (hidden) this.later = setTimeout(() => this.read().catch(() => {}), HIDDEN_MS);
    return open;
  }

  async facts(nodeId) {
    const { matchedCSSRules } = await this.send("CSS.getMatchedStylesForNode", { nodeId });
    return (matchedCSSRules ?? []).flatMap((r) => r.rule.style.cssProperties);
  }

  async visible(nodeId) {
    return (await this.facts(nodeId)).some((p) => p.name === "visible" && p.value === "true");
  }

  // A point just inside a box's corner, on the display: a press there gives the box the keys and presses none
  // of its buttons.
  async corner(box) {
    const bounds = (await this.facts(box.holder)).find((p) => p.name === "BoundsInScreen")?.value.match(/^(-?\d+),(-?\d+) /);
    return bounds ? [Number(bounds[1]) + CORNER, Number(bounds[2]) + CORNER] : null;
  }

  // The box over a page: its window is found by its place among the browser's windows, oldest first.
  async over(target, send) {
    const { targetInfos } = await send("Target.getTargets");
    const windows = new Map();
    for (const t of targetInfos.filter((t) => t.type === "page")) {
      const window = await send("Browser.getWindowForTarget", { targetId: t.targetId }).catch(() => null); // a box's own page has none
      if (window) windows.set(t.targetId, window.windowId);
    }
    const order = [...new Set(windows.values())].sort((a, b) => a - b);
    if (order.length !== this.open.length || !windows.has(target)) return null;
    return this.open[order.indexOf(windows.get(target))][0] ?? null;
  }

  end() {
    if (boxes.get(this.id) === this) boxes.delete(this.id);
    clearTimeout(this.later);
    if (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING) this.ws.close();
    for (const c of this.calls.values()) c.bad(new Error("no boxes"));
    this.calls.clear();
    for (const w of this.watchers) w();
  }
}

// Each window inside a browser window that holds a widget of its own: [the holder's node, the widget's name].
function held(window, found = []) {
  for (const child of window.children ?? []) {
    if (child.nodeName === "Window") held(child, found);
    else if (child.nodeName === "Widget" && !NOT_A_BOX.test(named(child))) found.push([window.nodeId, named(child)]);
  }
  return found;
}

async function boxesOf(id) {
  const browser = browsers.get(id);
  if (!browser) throw Object.assign(new Error("no browser"), { code: 409 });
  if (!boxes.has(id)) boxes.set(id, new Boxes(id, browser.port));
  const known = boxes.get(id);
  await known.ready;
  return known;
}

const onDisplay = (port, args, text) =>
  new Promise((ok, bad) => {
    const env = { ...process.env, DISPLAY: `:${displayOf(port)}` };
    const run = execFile("xdotool", args, { env, timeout: 10_000 }, (e) => (e ? bad(new Error("the display took no input")) : ok()));
    run.stdin.end(text ?? "");
  });

// The display's image file (XWD): its part inside `bounds`, as RGBA.
function displayImage(port, bounds) {
  const file = readFileSync(`${displayFolder(port)}/Xvfb_screen0`);
  const [width, height, line] = [file.readUInt32BE(16), file.readUInt32BE(20), file.readUInt32BE(48)];
  const start = file.readUInt32BE(0) + file.readUInt32BE(76) * 12;
  const [left, top] = [Math.max(0, bounds.left), Math.max(0, bounds.top)];
  const [w, h] = [Math.min(width, bounds.left + bounds.width) - left, Math.min(height, bounds.top + bounds.height) - top];
  if (w <= 0 || h <= 0) return null;
  const data = Buffer.allocUnsafe(w * h * 4);
  for (let y = 0; y < h; y++) {
    const from = start + (top + y) * line + left * 4;
    for (let x = 0, i = y * w * 4; x < w; x++, i += 4) {
      data[i] = file[from + x * 4 + 2];
      data[i + 1] = file[from + x * 4 + 1];
      data[i + 2] = file[from + x * 4];
      data[i + 3] = 255;
    }
  }
  return { data, w, h, left, top };
}

// Escape for the box over a page. One that hasn't the keys (a bubble beside the address) stays: a press inside its
// corner gives it the keys, then Escape again.
async function shutBox(known, target, send) {
  await known.read();
  const box = await known.over(target, send);
  if (!box) return { box: "", closed: false };
  fronts.set(known.id, target);
  await send("Target.activateTarget", { targetId: target });
  for (const pressed of [false, true]) {
    const at = pressed && (await known.corner(box).catch(() => null));
    if (at) await onDisplay(known.port, ["mousemove", String(at[0]), String(at[1]), "click", "1"]);
    await onDisplay(known.port, ["key", "Escape"]);
    for (let i = 0; i < 8; i++) {
      await sleep(100);
      await known.read();
      if ((await known.over(target, send))?.holder !== box.holder) return { box: box.name, closed: true };
    }
  }
  return { box: box.name, closed: false };
}

async function closeBox(id, target) {
  if (typeof target !== "string" || !TARGET.test(target)) throw Object.assign(new Error("bad target"), { code: 400 });
  const known = await boxesOf(id);
  return browserCall(id, (send) => shutBox(known, target, send));
}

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
    this.state = { m: ++counter, url: "", back: false, forward: false, dialog: null, box: "", tabs: 0, pages: [], target: "" };
    this.boxes = null; // the browser's Boxes, once read
    this.window = null; // with a box open: the window's image last sent { data, w, h, left, top }
    this.bounds = null; // its window's place on the display
    this.seen = 0; // when the boxes were last read again: one hidden and not closed is found so
    this.showing = false;
    this.rolled = 0; // wheel distance not yet a wheel click
    this.look = () => this.looked().catch(() => {});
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

  // A box over this page opened or closed. Open: the images are the window's from now. Closed: the page's again,
  // a first one at once.
  async looked() {
    const over = this.boxes && boxes.get(this.id) === this.boxes ? await this.boxes.over(this.target, (m, p) => this.send(m, p, null)) : null;
    const box = over?.name ?? "";
    if (box === this.state.box) return;
    this.set({ box });
    clearInterval(this.shows);
    this.window = null;
    if (fronts.get(this.id) === this.target) fronts.delete(this.id);
    if (box) return void (this.shows = setInterval(() => this.show().catch(() => {}), BOX_MS));
    await this.send("Page.stopScreencast");
    await this.send("Page.startScreencast", { format: "jpeg", quality: QUALITY, maxWidth: MAX_SIDE, maxHeight: MAX_SIDE, everyNthFrame: 1 });
  }

  // Bringing a window to the front puts the keys back on its box's first field: done only when another was there.
  async front() {
    if (fronts.get(this.id) === this.target) return;
    fronts.set(this.id, this.target);
    await this.send("Target.activateTarget", { targetId: this.target }, null);
    this.bounds = (await this.send("Browser.getWindowForTarget", { targetId: this.target }, null)).bounds;
  }

  async show() {
    if (this.showing || !this.state.box) return;
    this.showing = true;
    try {
      await this.front();
      if (Date.now() - this.seen > SEEN_MS) {
        this.seen = Date.now();
        this.boxes.read().catch(() => {});
      }
      const now = displayImage(this.boxes.port, this.bounds);
      if (!now || !this.state.box || (this.window && now.data.equals(this.window.data))) return;
      this.window = now;
      const jpeg = jpegjs.encode({ data: now.data, width: now.w, height: now.h }, BOX_QUALITY).data;
      this.frame = { n: ++counter, jpeg, w: now.w, h: now.h };
      this.wake();
    } finally {
      this.showing = false;
    }
  }

  image(p) {
    this.owed++;
    this.ackId = p.sessionId;
    this.pace();
    if (this.state.box) return;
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
    clearInterval(this.shows);
    this.boxes?.watchers.delete(this.look);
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
      x: () => e.length === 1,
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

  // An event for the display: the box over the page gets it, as a person's at the browser's window.
  async boxEvent(e) {
    const [kind, , x, y] = e;
    const port = this.boxes.port;
    await this.front();
    const at = () => ["mousemove", String(this.window.left + x), String(this.window.top + y)];
    if (kind === "m") return onDisplay(port, at());
    if (kind === "d") return onDisplay(port, [...at(), "mousedown", "1"]);
    if (kind === "u") return onDisplay(port, [...at(), "mouseup", "1"]);
    if (kind === "w") {
      this.rolled += e[5];
      const clicks = Math.trunc(this.rolled / WHEEL);
      this.rolled -= clicks * WHEEL;
      if (clicks) return onDisplay(port, [...at(), "click", "--repeat", String(Math.min(20, Math.abs(clicks))), clicks > 0 ? "5" : "4"]);
    }
    if (kind === "x") return shutBox(this.boxes, this.target, (m, p) => this.send(m, p, null));
    if (kind === "t") return onDisplay(port, ["type", "--delay", "10", "--file", "-"], e[2]);
    if (kind === "k") {
      const held = [e[3] & 1 && "alt", e[3] & 6 && "ctrl", e[3] & 8 && "shift"].filter(Boolean);
      return onDisplay(port, ["key", [...held, X_KEYS[e[2]] ?? e[2].toLowerCase()].join("+")]);
    }
  }

  async event(e, send, live) {
    const [kind, , x, y] = e;
    if (this.state.box && "mduwkt".includes(kind)) return this.window ? this.boxEvent(e) : undefined;
    if (kind === "x") return this.state.box ? this.boxEvent(e) : undefined;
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
  if (!browsers.has(id)) throw Object.assign(new Error("no browser"), { code: 409 });
  let ws;
  try {
    const [port, path] = (await readFile(`${PROFILE}/DevToolsActivePort`, "utf8")).trim().split("\n");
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
  boxesOf(id).then((known) => {
    if (screens.get(key) !== screen) return;
    screen.boxes = known;
    known.watchers.add(screen.look);
    screen.look();
  }, () => {});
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
  if (!browsers.has(id)) throw Object.assign(new Error("no browser"), { code: 409 });
  let ws;
  try {
    const [port, path] = (await readFile(`${PROFILE}/DevToolsActivePort`, "utf8")).trim().split("\n");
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
  fronts.delete(id);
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
  // The answer to a dialog goes at once: the press that opened the dialog ends only when the dialog closes.
  if (ev.every((e) => e[0] === "j")) return screen.act(ev);
  const done = screen.input.then(() => screen.act(ev));
  screen.input = done.catch(() => {});
  await done;
}

// The agent's connection to the browser's Playwright MCP.
// A client that goes without closing its MCP session (it died, or its call was cut) leaves the session in Playwright
// MCP, which then stops answering the next clients. The session's own stream (GET) lasts as long as its client:
// when it closes, the session is closed for it.
function endSession(port, session) {
  const headers = { host: `127.0.0.1:${port}`, "mcp-session-id": session };
  http.request({ host: "127.0.0.1", port, path: "/mcp", method: "DELETE", headers }, (answer) => answer.resume())
    .on("error", () => {})
    .end();
}

function toBrowser(req, res) {
  const port = browsers.get(PERSON)?.port;
  if (!port) return res.writeHead(503).end();
  const headers = { ...req.headers, host: `127.0.0.1:${port}` };
  const out = http.request({ host: "127.0.0.1", port, path: req.url, method: req.method, headers }, (answer) => {
    res.writeHead(answer.statusCode, answer.headers);
    answer.pipe(res);
  });
  const session = req.method === "GET" ? req.headers["mcp-session-id"] : undefined;
  out.on("error", () => res.destroy());
  res.on("close", () => {
    out.destroy();
    if (typeof session === "string") endSession(port, session);
  });
  req.pipe(out);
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
  if (path === "/mcp") return toBrowser(req, res);
  if (req.method === "GET" && path === "/screen/next") {
    if (url.searchParams.get("id") !== PERSON) return reply(400, { error: "bad id" });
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
  if (id !== PERSON) return reply(400, { error: "bad id" });
  try {
    if (path === "/start") return reply(200, (await start(id), {}));
    if (path === "/stop") return reply(200, (await stop(id), {}));
    if (path === "/forget") return reply(200, (await forget(id), {}));
    if (path === "/screen/start") return reply(200, (await screenStart(id, body.target, body.by), {}));
    if (path === "/window") return reply(200, await newWindow(id, body.url, body.proxy));
    if (path === "/window/close") return reply(200, (await closeWindow(id, body.target), {}));
    if (path === "/homes/close") return reply(200, (await closeHomes(id), {}));
    if (path === "/screen/input") return reply(200, (await screenInput(id, body.ev, body.target), {}));
    if (path === "/box/close") return reply(200, await closeBox(id, body.target));
    if (path === "/screen/stop") return reply(200, (screenStop(id, body.target, body.by), {}));
    return reply(404, { error: "unknown" });
  } catch (e) {
    return reply(e.code ?? 500, { error: String(e?.message ?? e) });
  }
});

for (const sig of ["SIGTERM", "SIGINT"]) {
  process.on(sig, async () => {
    await Promise.all([...browsers.keys()].map(stop)); // the profile closed cleanly
    process.exit(0);
  });
}

server.listen({ fd: 3 }, () => console.log("sha browser supervisor on its socket"));
