import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import vm from "node:vm";
import zlib from "node:zlib";
import { chromium } from "playwright-core";

const chromiumPath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE ||
  path.join(os.userInfo().homedir, ".cache/ms-playwright/chromium-1248/chrome-linux64/chrome");
const backgroundSource = await fs.readFile(new URL("../../src/background.js", import.meta.url), "utf8");
const sitesJson = JSON.parse(await fs.readFile(new URL("../../sites.json", import.meta.url), "utf8"));
const sourceByHost = Object.fromEntries(
  Object.entries(sitesJson).flatMap(([id, cfg]) => cfg.hosts.map((h) => [h.toLowerCase(), id])),
);

function crc32(buf) {
  let c;
  const table = [];
  for (let n = 0; n < 256; n++) {
    c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c >>> 0;
  }
  let crc = 0xffffffff;
  for (const b of buf) crc = table[(crc ^ b) & 0xff] ^ (crc >>> 8);
  return (crc ^ 0xffffffff) >>> 0;
}

function pngChunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length);
  const body = Buffer.concat([Buffer.from(type, "ascii"), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(body));
  return Buffer.concat([len, body, crc]);
}

function makePng(width, height, noisy = false) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8;
  ihdr[9] = 2;
  const raw = Buffer.alloc(height * (1 + width * 3), 0);
  let seed = 1234567;
  for (let y = 0; y < height; y++) {
    const rowStart = y * (1 + width * 3);
    for (let x = 0; x < width; x++) {
      const off = rowStart + 1 + x * 3;
      if (noisy) {
        seed = (seed * 1664525 + 1013904223) >>> 0;
        raw[off] = (seed >>> 16) & 0xff;
        raw[off + 1] = (seed >>> 8) & 0xff;
        raw[off + 2] = seed & 0xff;
      } else {
        raw[off] = (x * 7) & 0xff;
        raw[off + 1] = (y * 5) & 0xff;
        raw[off + 2] = 0x80;
      }
    }
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", zlib.deflateSync(raw)),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
}

const SMALL_PNG = makePng(64, 64);
const HUGE_PNG = makePng(600, 600, true);
assert.ok(SMALL_PNG.length < 180_000, `SMALL_PNG should be <180KB, got ${SMALL_PNG.length}`);
assert.ok(HUGE_PNG.length > 180_000, `HUGE_PNG should be >180KB, got ${HUGE_PNG.length}`);

// --- Part 1: Deterministic background.js VM unit tests ---
let now = Date.parse("2026-12-14T12:00:00Z");
class FakeDate extends Date {
  constructor(...args) {
    super(...(args.length ? args : [now]));
  }
  static now() {
    return now;
  }
}

function createHarness(initialStorage = {}) {
  const storage = {
    enabled: true,
    token: "tok",
    endpoint: "http://127.0.0.1:8765",
    explicitImageFetch: false,
    sites: Object.fromEntries(Object.keys(sitesJson).map((k) => [k, true])),
    ...initialStorage,
  };
  const posted = [];
  const fetched = [];
  let dnrRules = [];
  let storageChanged = null;
  let fetchResponder = async () => ({
    ok: true,
    status: 200,
    headers: new Headers({ "content-type": "image/png", "content-length": String(SMALL_PNG.length) }),
    arrayBuffer: async () => SMALL_PNG.buffer.slice(SMALL_PNG.byteOffset, SMALL_PNG.byteOffset + SMALL_PNG.byteLength),
  });

  const noop = { addListener() {} };
  const browser = {
    action: { setBadgeText() {} },
    alarms: { create() {}, onAlarm: noop },
    contextMenus: { create() {}, removeAll: () => Promise.resolve(), onClicked: noop },
    tabs: { onUpdated: noop },
    declarativeNetRequest: {
      async updateSessionRules({ removeRuleIds = [], addRules = [] }) {
        dnrRules = dnrRules.filter((r) => !removeRuleIds.includes(r.id));
        dnrRules.push(...structuredClone(addRules));
      },
      async getSessionRules() {
        return structuredClone(dnrRules);
      },
    },
    runtime: {
      getManifest: () => ({ version: "0.1.6" }),
      onMessage: noop,
      onInstalled: noop,
      onStartup: noop,
    },
    storage: {
      onChanged: {
        addListener(fn) {
          storageChanged = fn;
        },
      },
      local: {
        async get(keys) {
          if (typeof keys === "string") return structuredClone({ [keys]: storage[keys] });
          return structuredClone({ ...keys, ...storage });
        },
        async set(values) {
          Object.assign(storage, structuredClone(values));
        },
      },
    },
  };

  const ctx = vm.createContext({
    browser,
    self: { addEventListener() {} },
    Date: FakeDate,
    URL,
    AbortController,
    TextEncoder,
    Headers,
    Uint8Array,
    btoa,
    crypto,
    setTimeout,
    clearTimeout,
    ATELIER_SITES: structuredClone(sitesJson),
    ATELIER_SOURCE_BY_HOST: structuredClone(sourceByHost),
    async fetch(url, options = {}) {
      if (String(url).startsWith("http://127.0.0.1:8765/api/collect")) {
        posted.push(JSON.parse(options.body));
        return { ok: true, status: 201, text: async () => "{}" };
      }
      fetched.push({ url: String(url), options });
      return fetchResponder(String(url), options);
    },
  });
  vm.runInContext(backgroundSource, ctx);

  return {
    storage,
    posted,
    fetched,
    getDnrRules: () => dnrRules,
    setResponder: (fn) => { fetchResponder = fn; },
    async setStorage(patch) {
      const changes = {};
      for (const [k, v] of Object.entries(patch)) {
        changes[k] = { oldValue: storage[k], newValue: v };
        storage[k] = structuredClone(v);
      }
      storageChanged?.(changes);
      await vm.runInContext("imageFetchDnrSync", ctx);
    },
    postEvent: (input) => vm.runInContext(`postEvent(${JSON.stringify(input)})`, ctx),
    waitDnr: () => vm.runInContext("imageFetchDnrSync", ctx),
  };
}

// 1. Default OFF: zero external fetches, zero DNR rules, keeps cors_blocked
{
  const h = createHarness();
  await h.waitDnr();
  assert.equal(h.getDnrRules().length, 0, "default OFF must register 0 DNR rules");
  await h.postEvent({
    source: "x",
    action: "like",
    route: "action",
    item: { type: "post", id: "1", url: "https://x.com/alice/status/1", title: "" },
    images: [{ url: "https://pbs.twimg.com/media/A1?format=jpg&name=large", download_error: "cors_blocked" }],
  });
  assert.equal(h.fetched.length, 0, "default OFF must make 0 external image fetches");
  assert.equal(h.posted.length, 1);
  assert.equal(h.posted[0].images[0].download_error, "cors_blocked");
  assert.equal(h.posted[0].images[0].data, undefined);
}

// 2. Opt-in ON: explicit like/save/click fetches allowlisted CDN, strips credentials, preserves query for fetch while redacting event URL, enforces credentials=omit & redirect=error & force-cache
{
  const h = createHarness({ explicitImageFetch: true });
  await h.waitDnr();
  assert.equal(h.getDnrRules().length, 1, "ON must register Pixiv Referer DNR session rule");
  assert.deepEqual(h.getDnrRules()[0].condition.tabIds, [-1], "DNR rule must target tabIds: [-1] only");
  assert.equal(h.getDnrRules()[0].condition.urlFilter, "||i.pximg.net/");
  assert.equal(h.getDnrRules()[0].action.requestHeaders[0].value, "https://www.pixiv.net/");

  await h.postEvent({
    source: "x",
    action: "like",
    route: "action",
    item: { type: "post", id: "2", url: "https://x.com/alice/status/2", title: "" },
    images: [{
      url: "https://user:pass@pbs.twimg.com/media/X2?format=jpg&name=large#frag",
      download_error: "cors_blocked",
    }],
  });
  assert.equal(h.fetched.length, 1);
  assert.equal(h.fetched[0].url, "https://pbs.twimg.com/media/X2?format=jpg&name=large");
  assert.equal(h.fetched[0].options.credentials, "omit");
  assert.equal(h.fetched[0].options.redirect, "error");
  assert.equal(h.fetched[0].options.cache, "force-cache");
  assert.equal(h.posted.length, 1);
  assert.equal(h.posted[0].images[0].url, "https://pbs.twimg.com/media/X2");
  assert.equal(h.posted[0].images[0].content_type, "image/png");
  assert.equal(h.posted[0].images[0].download_error, undefined);
  assert.equal(h.posted[0].images[0].data, SMALL_PNG.toString("base64"));

  // Turning OFF removes Pixiv DNR session rule immediately
  await h.setStorage({ explicitImageFetch: false });
  assert.equal(h.getDnrRules().length, 0, "turning explicitImageFetch OFF must remove DNR rules");

  // Re-enable, then turn Pixiv site OFF -> removes DNR rule
  await h.setStorage({ explicitImageFetch: true });
  assert.equal(h.getDnrRules().length, 1);
  await h.setStorage({ sites: { ...h.storage.sites, pixiv: false } });
  assert.equal(h.getDnrRules().length, 0, "turning pixiv site OFF must remove Pixiv DNR rule");
}

// 3. Disallowed actions/routes (seen/sample, page_collect, open/tab, removed:true) and non-allowlisted / non-HTTPS hosts make 0 fetches even when ON
{
  const h = createHarness({ explicitImageFetch: true });
  const nonEligible = [
    { source: "x", action: "seen", route: "sample", item: { type: "image", id: null, url: "https://x.com/home", title: "" }, images: [{ url: "https://pbs.twimg.com/media/S1?format=jpg", download_error: "cors_blocked" }] },
    { source: "x", action: "seen", route: "page_collect", item: { type: "post", id: "3", url: "https://x.com/a/status/3", title: "" }, images: [{ url: "https://pbs.twimg.com/media/P1?format=jpg", download_error: "cors_blocked" }] },
    { source: "x", action: "open", route: "tab", item: { type: "image", id: null, url: "https://x.com/home", title: "" }, images: [{ url: "https://pbs.twimg.com/media/T1?format=jpg", download_error: "cors_blocked" }] },
    { source: "x", action: "like", route: "action", removed: true, item: { type: "post", id: "4", url: "https://x.com/a/status/4", title: "" }, images: [{ url: "https://pbs.twimg.com/media/R1?format=jpg", download_error: "cors_blocked" }] },
    { source: "x", action: "like", route: "action", item: { type: "post", id: "5", url: "https://x.com/a/status/5", title: "" }, images: [{ url: "https://evil.example/media/E1.png", download_error: "cors_blocked" }] },
    { source: "x", action: "like", route: "action", item: { type: "post", id: "6", url: "https://x.com/a/status/6", title: "" }, images: [{ url: "http://pbs.twimg.com/media/H1.png", download_error: "cors_blocked" }] },
    { source: "x", action: "like", route: "action", item: { type: "post", id: "7", url: "https://x.com/a/status/7", title: "" }, images: [{ url: "https://pbs.twimg.com/media/N1.png", download_error: "not_displayed" }] },
  ];
  for (const ev of nonEligible) await h.postEvent(ev);
  assert.equal(h.fetched.length, 0, `expected 0 fetches for ineligible events, got ${h.fetched.length}`);
}

// 4. SVG / non-image / spoofed magic bytes are rejected
{
  const h = createHarness({ explicitImageFetch: true });
  const svgBytes = Buffer.from("<svg xmlns='http://www.w3.org/2000/svg'></svg>");
  h.setResponder(async () => ({
    ok: true,
    status: 200,
    headers: new Headers({ "content-type": "image/svg+xml" }),
    arrayBuffer: async () => svgBytes.buffer.slice(svgBytes.byteOffset, svgBytes.byteOffset + svgBytes.byteLength),
  }));
  await h.postEvent({
    source: "x",
    action: "click",
    route: "image_click",
    item: { type: "image", id: null, url: "https://x.com/a/status/8", title: "" },
    images: [{ url: "https://pbs.twimg.com/media/SVG1.svg", download_error: "cors_blocked" }],
  });
  assert.equal(h.posted[0].images[0].data, undefined);
  assert.equal(h.posted[0].images[0].download_error, "fetch_failed");

  const htmlBytes = Buffer.from("<html><body>not a png</body></html>");
  h.setResponder(async () => ({
    ok: true,
    status: 200,
    headers: new Headers({ "content-type": "image/png" }),
    arrayBuffer: async () => htmlBytes.buffer.slice(htmlBytes.byteOffset, htmlBytes.byteOffset + htmlBytes.byteLength),
  }));
  await h.postEvent({
    source: "x",
    action: "click",
    route: "image_click",
    item: { type: "image", id: null, url: "https://x.com/a/status/9", title: "" },
    images: [{ url: "https://pbs.twimg.com/media/FAKEPNG.png", download_error: "cors_blocked" }],
  });
  assert.equal(h.posted[1].images[0].data, undefined);
  assert.equal(h.posted[1].images[0].download_error, "fetch_failed");
}

// 5. Per-minute rate limit (15/min) and UTC daily limit (200/day)
{
  const h = createHarness({ explicitImageFetch: true });
  for (let i = 0; i < 16; i += 1) {
    await h.postEvent({
      source: "x",
      action: "like",
      route: "action",
      item: { type: "post", id: String(100 + i), url: `https://x.com/a/status/${100 + i}`, title: "" },
      images: [{ url: `https://pbs.twimg.com/media/RL${i}?format=jpg`, download_error: "cors_blocked" }],
    });
  }
  assert.equal(h.fetched.length, 15, `per-minute limit must cap at 15, got ${h.fetched.length}`);
  assert.equal(h.posted[15].images[0].download_error, "rate_limit");
  assert.equal(h.storage.imageFetchState.count, 15);
  assert.deepEqual(Object.keys(h.storage.imageFetchState).sort(), ["count", "day"]);

  // Advance past 60s window & pre-seed daily count at 200 -> blocked by daily cap
  now += 65_000;
  h.storage.imageFetchState = { day: new FakeDate().toISOString().slice(0, 10), count: 200 };
  await h.postEvent({
    source: "x",
    action: "like",
    route: "action",
    item: { type: "post", id: "300", url: "https://x.com/a/status/300", title: "" },
    images: [{ url: "https://pbs.twimg.com/media/DAILYCAP?format=jpg", download_error: "cors_blocked" }],
  });
  assert.equal(h.fetched.length, 15, "UTC daily cap 200 must prevent further fetches");
  assert.equal(h.posted.at(-1).images[0].download_error, "rate_limit");

  // Next UTC day resets daily count
  now += 24 * 60 * 60 * 1000;
  await h.postEvent({
    source: "x",
    action: "like",
    route: "action",
    item: { type: "post", id: "301", url: "https://x.com/a/status/301", title: "" },
    images: [{ url: "https://pbs.twimg.com/media/NEXTDAY?format=jpg", download_error: "cors_blocked" }],
  });
  assert.equal(h.fetched.length, 16, "UTC day rollover must reset daily cap");
  assert.equal(h.storage.imageFetchState.count, 1);
}

// --- Part 2: Real Chromium MV3 Service Worker OffscreenCanvas compression + DNR session rule test ---
const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "noah-imgfetch-"));
const extDir = path.resolve(import.meta.dirname, "../../dist/chrome");
const browser = await chromium.launchPersistentContext(tmp, {
  headless: true,
  executablePath: chromiumPath,
  args: ["--no-sandbox", `--disable-extensions-except=${extDir}`, `--load-extension=${extDir}`],
});
try {
  let worker = browser.serviceWorkers()[0];
  if (!worker) worker = await browser.waitForEvent("serviceworker", { timeout: 15000 });

  // Verify default OFF has 0 DNR session rules
  const rulesOff = await worker.evaluate(() => chrome.declarativeNetRequest.getSessionRules());
  assert.equal(rulesOff.length, 0, "dist/chrome default OFF must have 0 DNR session rules");

  // Enable explicitImageFetch -> Pixiv DNR rule registered
  await worker.evaluate(async () => {
    await chrome.storage.local.set({ explicitImageFetch: true });
    await imageFetchDnrSync;
  });
  const rulesOn = await worker.evaluate(() => chrome.declarativeNetRequest.getSessionRules());
  assert.equal(rulesOn.length, 1, "dist/chrome ON must register Pixiv DNR session rule");
  assert.deepEqual(rulesOn[0].condition.tabIds, [-1]);

  // Verify real OffscreenCanvas + createImageBitmap compression of HUGE_PNG (>180KB -> WebP <=180KB)
  const hugeBase64 = HUGE_PNG.toString("base64");
  const compressed = await worker.evaluate(async (b64) => {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
    const res = await encodeFetchedImage(bytes, "image/png");
    return {
      error: res.error,
      contentType: res.contentType,
      decodedBytes: res.data ? Math.floor((res.data.length * 3) / 4) : 0,
    };
  }, hugeBase64);
  assert.equal(compressed.error, null, `expected compression success, got ${JSON.stringify(compressed)}`);
  assert.equal(compressed.contentType, "image/webp");
  assert.ok(compressed.decodedBytes > 0 && compressed.decodedBytes <= 180_000, JSON.stringify(compressed));

  // Turn OFF -> DNR session rule removed
  await worker.evaluate(async () => {
    await chrome.storage.local.set({ explicitImageFetch: false });
    await imageFetchDnrSync;
  });
  const rulesAfterOff = await worker.evaluate(() => chrome.declarativeNetRequest.getSessionRules());
  assert.equal(rulesAfterOff.length, 0, "dist/chrome OFF must remove DNR session rules");

  console.log("explicit image fetch (B-1): VM unit tests + Chromium MV3 DNR & OffscreenCanvas passed");
} finally {
  await browser.close();
  await fs.rm(tmp, { recursive: true, force: true });
}
