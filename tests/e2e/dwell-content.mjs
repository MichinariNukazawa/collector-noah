import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import vm from "node:vm";
import zlib from "node:zlib";
import { chromium } from "playwright-core";

const chromiumPath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE ||
  path.join(os.userInfo().homedir, ".cache/ms-playwright/chromium-1248/chrome-linux64/chrome");
const contentSource = await fs.readFile(new URL("../../src/content.js", import.meta.url), "utf8");
const backgroundSource = await fs.readFile(new URL("../../src/background.js", import.meta.url), "utf8");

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

function makePng(width, height) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8;
  ihdr[9] = 2;
  const raw = Buffer.alloc(height * (1 + width * 3), 0);
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    pngChunk("IHDR", ihdr),
    pngChunk("IDAT", zlib.deflateSync(raw)),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
}

const PNG_400 = makePng(400, 400);
const PNG_100 = makePng(100, 100);

const SITE_CONFIG = {
  label: "X",
  hosts: ["x.com", "pbs.twimg.com"],
  matches: ["*://x.com/*"],
  imageUrlPattern: "/media/",
  actions: [],
};

const browser = await chromium.launch({
  executablePath: chromiumPath,
  headless: true,
  args: ["--no-sandbox"],
});

try {
  const page = await browser.newPage();
  await page.clock.install();
  let markup = "";

  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    if (url.hostname === "x.com" && route.request().resourceType() === "document") {
      return route.fulfill({ body: markup, contentType: "text/html; charset=utf-8" });
    }
    if (url.hostname === "pbs.twimg.com" && route.request().resourceType() === "image") {
      const body = url.pathname.includes("SMALL") ? PNG_100 : PNG_400;
      return route.fulfill({ body, contentType: "image/png" });
    }
    return route.abort();
  });

  async function mount(html, options = {}) {
    markup = html;
    await page.goto("https://x.com/home");
    await page.waitForFunction(() => [...document.images].every((img) => img.complete));
    await page.evaluate(({ config, enabled, sampling, siteEnabled, visibilityState }) => {
      globalThis.ATELIER_SITES = { x: config };
      globalThis.ATELIER_SOURCE_BY_HOST = { "x.com": "x", "pbs.twimg.com": "x" };
      globalThis.sampleMessages = [];
      globalThis.onSettingsChange = null;
      globalThis.ioInstances = [];

      class FakeIntersectionObserver {
        constructor(cb, opts) {
          this.cb = cb;
          this.opts = opts;
          this.observed = new Set();
          globalThis.ioInstances.push(this);
        }
        observe(target) {
          this.observed.add(target);
        }
        unobserve(target) {
          this.observed.delete(target);
        }
        disconnect() {
          this.observed.clear();
        }
      }
      globalThis.IntersectionObserver = FakeIntersectionObserver;
      globalThis.emitIntersection = (selectorOrEl, ratio, isIntersecting = ratio > 0) => {
        const el = typeof selectorOrEl === "string"
          ? document.querySelector(selectorOrEl)
          : selectorOrEl;
        const io = globalThis.ioInstances.at(-1);
        if (!io || !el || !io.observed.has(el)) return;
        io.cb([{ target: el, intersectionRatio: ratio, isIntersecting }], io);
      };

      let visState = visibilityState || "visible";
      Object.defineProperty(document, "visibilityState", {
        get: () => visState,
        configurable: true,
      });
      globalThis.setVisibility = (next) => {
        visState = next;
        document.dispatchEvent(new Event("visibilitychange"));
      };

      globalThis.browser = {
        runtime: {
          sendMessage: async (message) => {
            if (message?.type === "sample-candidate") {
              globalThis.sampleMessages.push(message);
            }
            return { ok: true };
          },
          onMessage: { addListener() {} },
        },
        storage: {
          local: {
            get: async () => ({
              enabled,
              sampling,
              inventory: false,
              sites: { x: siteEnabled },
            }),
          },
          onChanged: {
            addListener(listener) {
              globalThis.onSettingsChange = listener;
            },
          },
        },
      };
    }, {
      config: SITE_CONFIG,
      enabled: options.enabled ?? true,
      sampling: options.sampling ?? true,
      siteEnabled: options.siteEnabled ?? true,
      visibilityState: options.visibilityState ?? "visible",
    });
    await page.addScriptTag({ content: contentSource });
    // Flush storage.local.get promise microtask
    await page.evaluate(() => Promise.resolve());
  }

  const takeMessages = () => page.evaluate(() => globalThis.sampleMessages.splice(0));

  const SINGLE_IMG_HTML = `<!doctype html><meta charset="utf-8">
    <img id="img1" src="https://pbs.twimg.com/media/A1.png" width="400" height="400">
    <img id="small" src="https://pbs.twimg.com/media/SMALL1.png" width="100" height="100">
    <img id="avatar" src="https://pbs.twimg.com/profile_images/AV1.png" width="400" height="400">`;

  // 1. Sampling OFF (default) sends nothing
  await mount(SINGLE_IMG_HTML, { sampling: false });
  await page.evaluate(() => emitIntersection("#img1", 1.0));
  await page.clock.runFor(3500);
  await page.evaluate(() => emitIntersection("#img1", 0));
  assert.deepEqual(await takeMessages(), [], "sampling OFF must emit nothing");

  // 2. Under 1.0s visible (0.6s) is not sent; two separate 0.6s glimpses do NOT accumulate
  await mount(SINGLE_IMG_HTML);
  await page.evaluate(() => emitIntersection("#img1", 0.75));
  await page.clock.runFor(600);
  await page.evaluate(() => emitIntersection("#img1", 0.25));
  assert.deepEqual(await takeMessages(), [], "<1s glimpse must not emit");
  await page.clock.runFor(500);
  await page.evaluate(() => emitIntersection("#img1", 0.75));
  await page.clock.runFor(600);
  await page.evaluate(() => emitIntersection("#img1", 0));
  assert.deepEqual(await takeMessages(), [], "two <1s glimpses must not accumulate to >=1s");

  // 3. After short <1s glimpse, a >=1s continuous view emits only the second interval (~2.2s)
  await page.evaluate(() => emitIntersection("#img1", 0.8));
  await page.clock.runFor(2200);
  await page.evaluate(() => emitIntersection("#img1", 0));
  let msgs = await takeMessages();
  assert.equal(msgs.length, 1, "qualified view after short glimpse emits once");
  assert.ok(msgs[0].dwell_seconds >= 2.1 && msgs[0].dwell_seconds <= 2.3, `got ${msgs[0].dwell_seconds}`);

  // 4. 3.5s visible -> stays silent while still visible -> emits ~3.5s on scroll out; re-display does NOT double-report
  await mount(SINGLE_IMG_HTML);
  await page.evaluate(() => emitIntersection("#img1", 0.5));
  await page.clock.runFor(1500);
  assert.deepEqual(await takeMessages(), [], "must not emit at 1.0s while still visible");
  await page.clock.runFor(2000);
  assert.deepEqual(await takeMessages(), [], "must not emit at 3.5s while still visible");
  await page.evaluate(() => emitIntersection("#img1", 0.49));
  msgs = await takeMessages();
  assert.equal(msgs.length, 1, "must emit when leaving viewport");
  assert.equal(msgs[0].url, "https://pbs.twimg.com/media/A1.png");
  assert.ok(msgs[0].dwell_seconds >= 3.4 && msgs[0].dwell_seconds <= 3.6, `got ${msgs[0].dwell_seconds}`);

  // Re-display (scroll back in for 2.5s and out again) -> must NOT double-report
  await page.evaluate(() => emitIntersection("#img1", 1.0));
  await page.clock.runFor(2500);
  await page.evaluate(() => emitIntersection("#img1", 0));
  assert.deepEqual(await takeMessages(), [], "re-display after finalization must not double-report");

  // Non-qualifying images (<300px or non-matching imageUrlPattern) never emit
  await page.evaluate(() => {
    emitIntersection("#small", 1.0);
    emitIntersection("#avatar", 1.0);
  });
  await page.clock.runFor(2000);
  await page.evaluate(() => {
    emitIntersection("#small", 0);
    emitIntersection("#avatar", 0);
  });
  assert.deepEqual(await takeMessages(), [], "non-qualifying images must not emit");

  // 5. visibilitychange -> hidden after 2.8s emits ~2.8s; hidden time is not counted & returning does not double-emit
  await mount(SINGLE_IMG_HTML);
  await page.evaluate(() => emitIntersection("#img1", 1.0));
  await page.clock.runFor(2800);
  await page.evaluate(() => setVisibility("hidden"));
  msgs = await takeMessages();
  assert.equal(msgs.length, 1, "visibilitychange(hidden) must finalize >=1s dwell");
  assert.ok(msgs[0].dwell_seconds >= 2.7 && msgs[0].dwell_seconds <= 2.9, `got ${msgs[0].dwell_seconds}`);
  await page.clock.runFor(10000);
  await page.evaluate(() => setVisibility("visible"));
  await page.clock.runFor(3000);
  await page.evaluate(() => emitIntersection("#img1", 0));
  assert.deepEqual(await takeMessages(), [], "already finalized on hide must not emit again on return/exit");

  // 6. visibilitychange -> hidden after 0.4s (<1s) pauses without emitting; returning starts fresh interval (excludes hidden time & prior 0.4s)
  await mount(SINGLE_IMG_HTML);
  await page.evaluate(() => emitIntersection("#img1", 1.0));
  await page.clock.runFor(400);
  await page.evaluate(() => setVisibility("hidden"));
  assert.deepEqual(await takeMessages(), [], "<1s before hide must not emit");
  await page.clock.runFor(10000);
  await page.evaluate(() => setVisibility("visible"));
  await page.clock.runFor(2100);
  await page.evaluate(() => emitIntersection("#img1", 0));
  msgs = await takeMessages();
  assert.equal(msgs.length, 1, "fresh >=1s view after tab return must emit");
  assert.ok(msgs[0].dwell_seconds >= 2.0 && msgs[0].dwell_seconds <= 2.2, `got ${msgs[0].dwell_seconds}`);

  // 7. Page opened in background tab (visibilityState === "hidden") does not count hidden time
  await mount(SINGLE_IMG_HTML, { visibilityState: "hidden" });
  await page.evaluate(() => emitIntersection("#img1", 1.0));
  await page.clock.runFor(5000);
  await page.evaluate(() => setVisibility("visible"));
  assert.deepEqual(await takeMessages(), [], "hidden time before becoming visible must not count");
  await page.clock.runFor(2300);
  await page.evaluate(() => emitIntersection("#img1", 0));
  msgs = await takeMessages();
  assert.equal(msgs.length, 1);
  assert.ok(msgs[0].dwell_seconds >= 2.2 && msgs[0].dwell_seconds <= 2.4, `got ${msgs[0].dwell_seconds}`);

  // 8. pagehide finalizes active dwell (~4.2s), and subsequent pagehide/visibilitychange does not double-emit
  await mount(SINGLE_IMG_HTML);
  await page.evaluate(() => emitIntersection("#img1", 0.9));
  await page.clock.runFor(4200);
  await page.evaluate(() => window.dispatchEvent(new Event("pagehide")));
  msgs = await takeMessages();
  assert.equal(msgs.length, 1, "pagehide must finalize active >=1s dwell");
  assert.ok(msgs[0].dwell_seconds >= 4.1 && msgs[0].dwell_seconds <= 4.3, `got ${msgs[0].dwell_seconds}`);
  await page.evaluate(() => {
    setVisibility("hidden");
    window.dispatchEvent(new Event("pagehide"));
  });
  assert.deepEqual(await takeMessages(), [], "subsequent hide/pagehide must not double-emit");

  // 9. Upper clamp at 300s
  await mount(SINGLE_IMG_HTML);
  await page.evaluate(() => emitIntersection("#img1", 1.0));
  await page.clock.runFor(450_000);
  await page.evaluate(() => emitIntersection("#img1", 0));
  msgs = await takeMessages();
  assert.equal(msgs.length, 1);
  assert.equal(msgs[0].dwell_seconds, 300, `expected 300s clamp, got ${msgs[0].dwell_seconds}`);

  // 10. Turning sampling / enabled / site OFF mid-view discards in-progress dwell (FR-10)
  for (const change of [
    { sampling: { newValue: false } },
    { enabled: { newValue: false } },
    { sites: { newValue: { x: false } } },
  ]) {
    await mount(SINGLE_IMG_HTML);
    await page.evaluate(() => emitIntersection("#img1", 1.0));
    await page.clock.runFor(3000);
    await page.evaluate((c) => onSettingsChange(c), change);
    await page.evaluate(() => {
      emitIntersection("#img1", 0);
      setVisibility("hidden");
      window.dispatchEvent(new Event("pagehide"));
    });
    assert.deepEqual(await takeMessages(), [], `turning OFF (${JSON.stringify(change)}) must not emit`);
  }

  // 11. Active tracking bound (SAMPLE_MAX_ACTIVE = 200) evicts oldest cleanly without leaking
  const MANY_HTML = `<!doctype html><meta charset="utf-8">${Array.from(
    { length: 205 },
    (_, i) => `<img id="m${i}" src="https://pbs.twimg.com/media/M${i}.png" width="400" height="400">`,
  ).join("")}`;
  await mount(MANY_HTML);
  await page.evaluate(() => {
    for (let i = 0; i < 200; i += 1) emitIntersection(`#m${i}`, 1.0);
  });
  await page.clock.runFor(1500);
  await page.evaluate(() => {
    for (let i = 200; i < 205; i += 1) emitIntersection(`#m${i}`, 1.0);
  });
  msgs = await takeMessages();
  assert.equal(msgs.length, 5, `evicting oldest 5 >=1s entries should emit 5, got ${msgs.length}`);
  assert.equal(msgs[0].url, "https://pbs.twimg.com/media/M0.png");
  assert.ok(msgs[0].dwell_seconds >= 1.4 && msgs[0].dwell_seconds <= 1.6);

  // 12. background.js: concurrent burst serialization + 300s clamp + source preservation
  const storage = { enabled: true, sampling: true, token: "tok", sites: { x: true, pixiv: true } };
  const posted = [];
  const noop = { addListener() {} };
  const bgBrowser = {
    action: { setBadgeText() {} },
    alarms: { create() {}, onAlarm: noop },
    contextMenus: { onClicked: noop },
    tabs: { onUpdated: noop },
    runtime: { getManifest: () => ({ version: "0.1.6" }), onMessage: noop, onInstalled: noop },
    storage: {
      onChanged: noop,
      local: {
        async get(keys) {
          // Small async delay to expose any concurrent read-modify-write race
          await Promise.resolve();
          if (typeof keys === "string") return structuredClone({ [keys]: storage[keys] });
          return structuredClone({ ...keys, ...storage });
        },
        async set(values) {
          await Promise.resolve();
          Object.assign(storage, structuredClone(values));
        },
      },
    },
  };
  const bgCtx = vm.createContext({
    browser: bgBrowser,
    self: { addEventListener() {} },
    Date,
    URL,
    AbortController,
    TextEncoder,
    crypto,
    setTimeout,
    clearTimeout,
    ATELIER_SITES: { x: SITE_CONFIG, pixiv: { ...SITE_CONFIG, label: "Pixiv", hosts: ["pixiv.net"] } },
    ATELIER_SOURCE_BY_HOST: { "x.com": "x", "pbs.twimg.com": "x", "pixiv.net": "pixiv" },
    async fetch(url, options) {
      if (url === "http://127.0.0.1:8765/api/collect") {
        posted.push(JSON.parse(options.body));
      }
      return { ok: true, status: 201 };
    },
  });
  vm.runInContext(backgroundSource, bgCtx);
  const promises = [];
  for (let i = 0; i < 10; i += 1) {
    promises.push(
      vm.runInContext(
        `enqueueSampleCandidate(${JSON.stringify({
          type: "sample-candidate",
          source: "x",
          url: `https://pbs.twimg.com/media/BURST${i}.png`,
          width: 400,
          height: 400,
          dwell_seconds: 999.9,
        })})`,
        bgCtx,
      ),
    );
  }
  await Promise.all(promises);
  assert.equal(storage.samplingState.candidates, 10, `expected 10 serialized candidates, got ${storage.samplingState.candidates}`);
  assert.equal(storage.samplingState.selected, 1, `expected 1 selected, got ${storage.samplingState.selected}`);
  assert.equal(posted.length, 1, `expected 1 posted sample event, got ${posted.length}`);
  assert.equal(posted[0].dwell_seconds, 300, `background must clamp dwell_seconds to 300, got ${posted[0].dwell_seconds}`);

  console.log("dwell content & background: all 12 regression scenarios passed");
} finally {
  await browser.close();
}
