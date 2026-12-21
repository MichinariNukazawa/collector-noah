import path from "node:path";
import os from "node:os";
import fs from "node:fs";
import http from "node:http";
import zlib from "node:zlib";
import { chromium } from "playwright-core";

const root = path.resolve(import.meta.dirname, "../..");
const extDir = path.join(root, "dist/chrome");
const realHome = os.userInfo().homedir;
const chromiumPath =
  process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE ||
  path.join(realHome, ".cache/ms-playwright/chromium-1248/chrome-linux64/chrome");

// --- minimal PNG encoder（300px 以上のサンプル判定用） ---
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

function chunk(type, data) {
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
  for (let y = 0; y < height; y++) {
    const rowStart = y * (1 + width * 3);
    for (let x = 0; x < width; x++) {
      const off = rowStart + 1 + x * 3;
      raw[off] = (x * 7) & 0xff;
      raw[off + 1] = (y * 5) & 0xff;
      raw[off + 2] = 0x80;
    }
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", ihdr),
    chunk("IDAT", zlib.deflateSync(raw)),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

const PNG = makePng(400, 400);
const LARGE_PNG = makePng(1200, 1200);
const PNG_PIXEL = makePng(1, 1);

const X_HTML = `<!doctype html>
<meta charset="utf-8">
<article data-testid="tweet" id="post1" title="ROOT_SECRET">
  <a class="author-link" href="https://x.com/someone"><span class="author-name">SECRETNAME</span></a>
  <span>@SECRETHANDLE</span>
  <a href="https://x.com/someone/status/111"><time>1分</time></a>
  <button data-testid="like" id="like1" aria-label="いいね" aria-pressed="false">5</button>
  <button data-testid="bookmark" id="save1" aria-label="ブックマーク" aria-pressed="false"></button>
  <a class="tag" href="https://x.com/hashtag/foo">#foo</a>
  <a class="tag" href="https://x.com/hashtag/bar">#bar</a>
  <img id="avatar" src="https://pbs.twimg.com/profile_images/1/avatar.jpg" alt="ALT_SECRET">
  <img id="media" crossorigin="anonymous" src="https://pbs.twimg.com/media/AAA?format=jpg" alt="画像" width="400" height="400">
  <img id="media2" src="https://pbs.twimg.com/media/BBB?format=jpg" alt="画像" width="400" height="400">
  <p>SECRETBODYTEXT</p>
  <button data-testid="tweetButton" id="replyBtn">Reply</button>
  <div class="own-comment" id="ownComment" style="display:none"><span class="comment-body">CONFIRMED_COMMENT_BODY</span></div>
  <div class="foreign-comment"><span class="comment-body">FOREIGN_COMMENT_BODY</span></div>
  <template><span title="TPL_SECRET">TEMPLATE_SECRET</span></template>
  <!--COMMENT_SECRET-->
</article>
<article data-testid="tweet" id="post2">
  <a href="https://x.com/someone/status/222"><time>2分</time></a>
  <img src="https://pbs.twimg.com/media/CCC?format=jpg" alt="画像">
  <button data-testid="like" id="like2" aria-label="いいね">7</button>
</article>
<article data-testid="tweet" id="post3">
  <a href="https://x.com/someone/status/333"><time>3分</time></a>
  <button data-testid="like" id="like3" aria-label="いいね">9</button>
  <img src="https://pbs.twimg.com/media/EEE?format=jpg" alt="画像" width="400" height="400">
  <p>${"あ".repeat(2100)}</p>
  <a class="tag" href="https://x.com/hashtag/longtag">${"あ".repeat(60)}</a>
  ${Array.from({ length: 32 }, (_, i) => `<a class="tag" href="https://x.com/hashtag/t${i}">#t${i}</a>`).join("\n  ")}
</article>
<script>
  const like1 = document.getElementById('like1');
  like1.addEventListener('click', () => {
    const pressed = like1.getAttribute('aria-pressed') === 'true';
    like1.setAttribute('aria-pressed', String(!pressed));
    like1.dataset.testid = pressed ? 'like' : 'unlike';
  });
  const save1 = document.getElementById('save1');
  save1.addEventListener('click', () => {
    const pressed = save1.getAttribute('aria-pressed') === 'true';
    save1.setAttribute('aria-pressed', String(!pressed));
    save1.dataset.testid = pressed ? 'bookmark' : 'removeBookmark';
  });
  document.getElementById('replyBtn').addEventListener('click', () => {
    setTimeout(() => { document.getElementById('ownComment').style.display = 'block'; }, 200);
  });
</script>`;

const SAMPLE_HTML = `<!doctype html>
<meta charset="utf-8">
<article data-testid="tweet" id="samplePost">
  <a href="https://x.com/someone/status/999"><time>1分</time></a>
  ${Array.from(
    { length: 10 },
    (_, i) =>
      `<img class="sample" src="https://pbs.twimg.com/media/SAMPLE${i}?format=jpg" alt="画像" width="240" height="240">`,
  ).join("\n  ")}
</article>
<div style="height:2400px"></div>`;

const X_HEALTH_OK = `<!doctype html>
<meta charset="utf-8">
<article data-testid="tweet">
  <a href="https://x.com/someone/status/222"><time>1分</time></a>
  <img src="https://pbs.twimg.com/media/DDD?format=jpg" alt="画像" width="400" height="400">
  <button data-testid="like" aria-label="いいね">1</button>
</article>`;

const X_HEALTH_BROKEN = `<!doctype html>
<meta charset="utf-8">
<article data-testid="tweet">
  <a href="https://x.com/someone/status/222"><time>1分</time></a>
  <img src="https://pbs.twimg.com/media/DDD?format=jpg" alt="画像" width="400" height="400">
</article>`;

const PIXIV_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <a class="author-name" href="https://www.pixiv.net/users/12345">AUTHOR_NAME</a>
  <p class="caption">CAPTION_SECRET</p>
  <a class="tag">tagA</a>
  <a class="tag">tagB</a>
  <img id="image" crossorigin="anonymous" src="https://i.pximg.net/img/dom-fallback.jpg" alt="作品" width="400" height="400">
  <button title="ブックマーク" id="save" aria-pressed="false"></button>
</main>`;

const MELON_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <a href="https://www.melonbooks.co.jp/detail/detail.php?product_id=999">
    <img id="cover" src="https://melonbooks.akamaized.net/item/999.jpg" alt="商品">
  </a>
  <a href="https://www.melonbooks.co.jp/detail/detail.php?product_id=999"
     class="fav-button fav-button--favorite" id="fav" onclick="return false">お気に入り</a>
  <a href="https://www.melonbooks.co.jp/detail/detail.php?product_id=999"
     class="fav-button fav-button--wishlist" id="wish" onclick="return false">ほしいもの</a>
</main>`;

const DLSITE_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <a href="https://www.dlsite.com/maniax/work/=/product_id/RJ123.html">
    <img src="https://img.dlsite.jp/modpub/images2/work/doujin/RJ123.jpg" alt="作品">
  </a>
  <a href="https://www.dlsite.com/maniax/work/=/product_id/RJ123.html"
     class="btn_favorite" id="dlfav" onclick="return false">お気に入り</a>
  <a href="https://www.dlsite.com/maniax/work/=/product_id/RJ123.html"
     class="btn_follow" id="dlfollow" onclick="return false">フォロー</a>
</main>`;

const DMM_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <img src="https://pics.dmm.co.jp/digital/doujin/d_123/d_123ps.jpg" alt="作品">
  <a href="https://www.dmm.co.jp/dc/doujin/-/detail/=/cid=d_123/"
     class="addToFavorite__btn fn-addToBookmark" id="dmmfav" onclick="return false">お気に入り</a>
</main>`;

const MELON_LIST_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <a href="https://www.melonbooks.co.jp/detail/detail.php?product_id=999" onclick="return false">
    <img id="linked" src="https://melonbooks.akamaized.net/item/999.jpg" alt="商品" width="400" height="400">
  </a>
  <img id="unlinked" src="https://melonbooks.akamaized.net/item/888.jpg" alt="商品" width="400" height="400">
  <a id="titlelink" href="https://www.melonbooks.co.jp/detail/detail.php?product_id=999" onclick="return false">商品名</a>
</main>`;

const X_SEARCH_HTML = `<!doctype html>
<meta charset="utf-8">
<form>
  <input id="xSearchInput" type="search" name="q" value="FORM_SECRET_X">
  <textarea id="xSearchNotes">TEXTAREA_SECRET_X</textarea>
</form>
<article id="searchImgCard">
  <img id="xSearchImg" crossorigin="anonymous" src="https://pbs.twimg.com/media/SEARCHX1?format=jpg&token=IMG_SECRET_X#IMG_FRAG_X" alt="検索画像" width="400" height="400">
</article>
<article data-testid="tweet" id="searchPost">
  <a href="https://alice:pw123@x.com/someone/status/444?s=20&token=LINK_SECRET_X#LINK_FRAG_X"><time>1分</time></a>
  <img id="xSearchPostImg" crossorigin="anonymous" src="https://pbs.twimg.com/media/SEARCHX2?format=jpg&token=IMG_SECRET_X2#IMG_FRAG_X2" alt="投稿画像" width="400" height="400">
  <button data-testid="like" id="xSearchLike" aria-label="いいね" aria-pressed="false">1</button>
</article>`;

const X_AUTHOR_REGRESSION_HTML = `<!doctype html>
<meta charset="utf-8">
<nav>
  <a data-testid="AppTabBar_Profile_Link" href="/logged_in_self">プロフィール</a>
</nav>
<article data-testid="tweet" id="relPost">
  <div data-testid="socialContext"><a href="/reposter_user">reposted</a></div>
  <div data-testid="User-Name">
    <a href="/real_artist"><span>Real Artist</span></a>
    <a href="/real_artist/status/555"><time>1分</time></a>
  </div>
  <div data-testid="tweetText"><a href="/hashtag/art">#art</a> <a href="/mentioned_user">@mentioned_user</a></div>
  <img id="relImg" crossorigin="anonymous" src="https://pbs.twimg.com/media/REL555?format=jpg" alt="画像" width="400" height="400">
  <button data-testid="like" id="relLike" aria-label="いいね" aria-pressed="false">1</button>
</article>
<article data-testid="tweet" id="statusOnlyPost">
  <a href="/status_only_author/status/556"><time>2分</time></a>
  <img id="statusOnlyImg" crossorigin="anonymous" src="https://pbs.twimg.com/media/REL556?format=jpg" alt="画像" width="400" height="400">
  <button data-testid="like" id="statusOnlyLike" aria-label="いいね" aria-pressed="false">2</button>
</article>
<article data-testid="tweet" id="reservedLinkPost">
  <a href="/i/web/status/666"><time>3分</time></a>
  <a href="/hashtag/foo">#foo</a>
  <img id="reservedLinkImg" crossorigin="anonymous" src="https://pbs.twimg.com/media/RES666?format=jpg" alt="画像" width="400" height="400">
  <button data-testid="like" id="reservedLinkLike" aria-label="いいね" aria-pressed="false">3</button>
</article>
<article data-testid="tweet" id="noLinkPost">
  <img id="noLinkImg" crossorigin="anonymous" src="https://pbs.twimg.com/media/NOLINK667?format=jpg" alt="画像" width="400" height="400">
  <button data-testid="like" id="noLinkLike" aria-label="いいね" aria-pressed="false">4</button>
</article>
<img id="outsideArticleImg" crossorigin="anonymous" src="https://pbs.twimg.com/media/OUTSIDE668?format=jpg" alt="画像" width="400" height="400">`;

const PIXIV_SEARCH_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <form>
    <input id="pixivSearchInput" type="search" name="word" value="FORM_SECRET_PIXIV">
  </form>
  <img id="pixivSearchImg" crossorigin="anonymous" src="https://i.pximg.net/img/search-pixiv.jpg?token=PIMG_SECRET#PIMG_FRAG" alt="検索結果" width="400" height="400">
</main>`;

const DANBOORU_SEARCH_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <form>
    <input id="danbooruSearchInput" type="text" name="tags" value="FORM_SECRET_DANBOORU">
  </form>
  <img id="danbooruSearchImg" crossorigin="anonymous" src="https://cdn.donmai.us/sample/search-db.jpg?token=DBIMG_SECRET#DBIMG_FRAG" alt="検索結果" width="400" height="400">
</main>`;

const DANBOORU_DETAIL_HTML = `<!doctype html>
<meta charset="utf-8">
<main id="post-view">
  <img id="image" crossorigin="anonymous" src="https://cdn.donmai.us/sample/detail-db.jpg?token=DBDETAIL_IMG_SECRET" alt="投稿" width="400" height="400">
  <button id="fav-button" type="button">Favorite</button>
</main>`;

const DMM_SEARCH_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <form>
    <input id="dmmSearchInput" type="search" name="searchstr" value="FORM_SECRET_DMM">
    <textarea id="dmmSearchNotes">TEXTAREA_SECRET_DMM</textarea>
  </form>
  <img id="dmmSearchImg" crossorigin="anonymous" src="https://pics.dmm.co.jp/digital/doujin/d_search/d_searchps.jpg?token=DMMIMG_SECRET#DMMIMG_FRAG" alt="検索結果" width="400" height="400">
</main>`;

const DLSITE_SEARCH_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <form>
    <input id="dlsiteSearchInput" type="search" name="keyword" value="FORM_SECRET_DLSITE">
    <textarea id="dlsiteSearchNotes">TEXTAREA_SECRET_DLSITE</textarea>
  </form>
  <img id="dlsiteSearchImg" crossorigin="anonymous" src="https://img.dlsite.jp/modpub/images2/work/doujin/RJSEARCH.jpg?token=DLIMG_SECRET#DLIMG_FRAG" alt="検索結果" width="400" height="400">
</main>`;

const MELON_SEARCH_HTML = `<!doctype html>
<meta charset="utf-8">
<main>
  <form>
    <input id="melonSearchInput" type="search" name="name" value="FORM_SECRET_MELON">
    <textarea id="melonSearchNotes">TEXTAREA_SECRET_MELON</textarea>
  </form>
  <img id="melonSearchImg" crossorigin="anonymous" src="https://melonbooks.akamaized.net/item/search-mb.jpg?token=MBIMG_SECRET#MBIMG_FRAG" alt="検索結果" width="400" height="400">
</main>`;

// --- モック受信アプリ（127.0.0.1:8765） ---
const received = [];
const inventories = [];
let receiverEnabled = true;
let redirectMode = false;
let diagnosticsPayload = {
  ok: true,
  version: "test-collector",
  uptime_sec: 1,
  events_count: 0,
  download: false,
  recent: [],
};

const server = http.createServer((req, res) => {
  const origin = req.headers.origin || "";
  if (origin.startsWith("chrome-extension://")) {
    res.setHeader("Access-Control-Allow-Origin", origin);
    res.setHeader("Access-Control-Allow-Headers", "Content-Type, X-Atelier-Token");
    res.setHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
  }
  if (req.method === "OPTIONS") {
    res.writeHead(204);
    res.end();
    return;
  }
  const url = req.url || "";
  const send = (code, obj) => {
    res.writeHead(code, { "Content-Type": "application/json" });
    res.end(JSON.stringify(obj));
  };
  if (req.method === "GET" && url === "/api/health") {
    return send(200, { ok: true, version: "test-collector" });
  }
  if (req.method === "GET" && url.startsWith("/api/diagnostics")) {
    return send(200, diagnosticsPayload);
  }
  if (req.method === "GET" && url.startsWith("/api/events")) {
    return send(200, { ok: true, events: [] });
  }
  if (req.method === "POST" && url === "/api/collect") {
    if (redirectMode) {
      res.writeHead(302, { Location: "http://127.0.0.2:8765/api/collect-redirected" });
      res.end();
      return;
    }
    if (!receiverEnabled) {
      res.writeHead(503);
      res.end();
      return;
    }
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      try {
        const event = JSON.parse(body);
        received.push(event);
        send(201, { ok: true, event });
      } catch {
        send(400, { ok: false });
      }
    });
    return;
  }
  if (req.method === "POST" && url === "/api/inventory") {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      try {
        inventories.push(JSON.parse(body));
      } catch {
        /* ignore */
      }
      send(201, { ok: true });
    });
    return;
  }
  res.writeHead(404);
  res.end();
});

const failures = [];
function check(name, ok, detail = "") {
  if (!ok) failures.push(`${name}${detail ? `: ${detail}` : ""}`);
  console.log(`${ok ? "ok  " : "FAIL"} ${name}${detail && !ok ? ` (${detail})` : ""}`);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const waitForReceived = async (count = 1, timeoutMs = 3000) => {
  const deadline = Date.now() + timeoutMs;
  while (received.length < count && Date.now() < deadline) {
    await sleep(50);
  }
};

await new Promise((resolve) => server.listen(8765, "127.0.0.2", resolve));

const profile = fs.mkdtempSync(path.join(os.tmpdir(), "atelier-e2e-"));
let context = await chromium.launchPersistentContext(profile, {
  headless: true,
  executablePath: chromiumPath,
  viewport: { width: 1280, height: 1200 },
  args: [`--disable-extensions-except=${extDir}`, `--load-extension=${extDir}`],
});

const clearReceived = () => {
  received.length = 0;
  inventories.length = 0;
};

const pending = () =>
  worker.evaluate(async () => {
    const { pending = [] } = await chrome.storage.local.get({ pending: [] });
    return pending.map((e) => ({
      schema: e.schema,
      source: e.source,
      action: e.action,
      item: e.item,
      images: (e.images || []).map((image) => image.url),
      via: e.metadata?.via || null,
    }));
  });

const setStorage = (values) =>
  worker.evaluate((v) => chrome.storage.local.set(v), values);

const badge = () => worker.evaluate(() => chrome.action.getBadgeText({}));

let worker;
let xHtml = X_HTML;

try {
  worker = context.serviceWorkers()[0];
  if (!worker) worker = await context.waitForEvent("serviceworker", { timeout: 15000 });
  const initialExtId = new URL(worker.url()).host;

  await context.route("https://x.com/**", (route) => {
    const pathname = new URL(route.request().url()).pathname;
    const body = /^\/search(?:\/|$)/.test(pathname) ? X_SEARCH_HTML : xHtml;
    return route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body });
  });
  await context.route("https://www.pixiv.net/**", (route) => {
    const pathname = new URL(route.request().url()).pathname;
    const body = pathname === "/search.php" ? PIXIV_SEARCH_HTML : PIXIV_HTML;
    return route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body });
  });
  await context.route("https://danbooru.donmai.us/**", (route) => {
    const pathname = new URL(route.request().url()).pathname;
    const body = /^\/posts\/\d+/.test(pathname) ? DANBOORU_DETAIL_HTML : DANBOORU_SEARCH_HTML;
    return route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body });
  });
  await context.route("https://cdn.donmai.us/**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "image/png",
      headers: { "Access-Control-Allow-Origin": "*" },
      body: PNG,
    }),
  );
  await context.route("https://pbs.twimg.com/**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "image/png",
      headers: { "Access-Control-Allow-Origin": "*" },
      body: PNG,
    }),
  );
  await context.route("https://i.pximg.net/**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "image/png",
      headers: { "Access-Control-Allow-Origin": "*" },
      body: LARGE_PNG,
    }),
  );
  await context.route("https://www.melonbooks.co.jp/**", (route) => {
    const pathname = new URL(route.request().url()).pathname;
    let body = MELON_HTML;
    if (pathname.includes("/book/list.php")) body = MELON_LIST_HTML;
    else if (pathname === "/search/search.php") body = MELON_SEARCH_HTML;
    return route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body });
  });
  await context.route("https://melonbooks.akamaized.net/**", (route) =>
    route.fulfill({ status: 200, contentType: "image/png", body: PNG }),
  );
  await context.route("https://www.dlsite.com/**", (route) => {
    const pathname = new URL(route.request().url()).pathname;
    const body = /^\/[^/]+\/fsr(?:\/|$)/.test(pathname) ? DLSITE_SEARCH_HTML : DLSITE_HTML;
    return route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body });
  });
  await context.route("https://img.dlsite.jp/**", (route) =>
    route.fulfill({ status: 200, contentType: "image/png", body: PNG }),
  );
  await context.route("https://www.dmm.co.jp/**", (route) => {
    const pathname = new URL(route.request().url()).pathname;
    const body = /^\/search(?:\/|$)|\/-\/search(?:\/|$)/.test(pathname) ? DMM_SEARCH_HTML : DMM_HTML;
    return route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body });
  });
  await context.route("https://book.dmm.co.jp/**", (route) => {
    const pathname = new URL(route.request().url()).pathname;
    const body = /^\/search(?:\/|$)/.test(pathname) ? DMM_SEARCH_HTML : DMM_HTML;
    return route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body });
  });
  await context.route("https://pics.dmm.co.jp/**", (route) =>
    route.fulfill({ status: 200, contentType: "image/png", body: PNG }),
  );

  // --- 新規プロファイル初期状態（既定ON・Token未設定の間はローカルキュー保持） ---
  const initStatus = await worker.evaluate(() => getStatus());
  check("初期状態: enabled は既定 true", initStatus.enabled === true, JSON.stringify(initStatus));
  check("初期状態: tokenSet は false", initStatus.tokenSet === false, JSON.stringify(initStatus));
  check("初期状態: sampling は既定 false", initStatus.sampling === false, JSON.stringify(initStatus));
  check("初期状態: explicitImageFetch は既定 false", initStatus.explicitImageFetch === false, JSON.stringify(initStatus));
  const initSettings = await worker.evaluate(() => getSettings());
  check("初期状態: inventory は既定 false", initSettings.inventory === false, JSON.stringify(initSettings));
  check("初期状態: Token未設定バッジは !", (await badge()) === "!", await badge());

  const initOptions = await context.newPage();
  await initOptions.goto(`chrome-extension://${initialExtId}/options.html`);
  await initOptions.waitForSelector("#enabled", { timeout: 10000 });
  check("初期設定画面: 収集を有効にする が既定チェック済み", await initOptions.isChecked("#enabled"));
  check("初期設定画面: 閲覧サンプルは既定OFF", !(await initOptions.isChecked("#sampling")));
  check("初期設定画面: 棚卸しは既定OFF", !(await initOptions.isChecked("#inventory")));
  check("初期設定画面: 明示操作の画像取得は既定OFF", !(await initOptions.isChecked("#explicitImageFetch")));
  await initOptions.fill("#endpoint", "http://127.0.0.2:8765");
  await initOptions.click("#save");
  await sleep(300);
  const saveWithoutTokenMsg = String(await initOptions.textContent("#status")).trim();
  check(
    "初期設定画面: Token未設定でも有効のまま保存できる",
    saveWithoutTokenMsg.startsWith("保存しました。"),
    saveWithoutTokenMsg,
  );
  await initOptions.close();

  const initPopup = await context.newPage();
  await initPopup.goto(`chrome-extension://${initialExtId}/popup.html`);
  await initPopup.waitForSelector("#state", { timeout: 10000 });
  check("初期ポップアップ: 状態は Token未設定", String(await initPopup.textContent("#state")).trim() === "Token未設定", String(await initPopup.textContent("#state")));
  check("初期ポップアップ: ボタンは 一時停止", String(await initPopup.textContent("#pause")).trim() === "一時停止", String(await initPopup.textContent("#pause")));
  await initPopup.close();

  clearReceived();
  const freshX = await context.newPage();
  await freshX.goto("https://x.com/home?fresh=1");
  await freshX.waitForSelector("#like1", { timeout: 10000 });
  await sleep(300);
  await freshX.click("#like1");
  await sleep(600);
  check("Token未設定: 送信しない", received.length === 0, JSON.stringify(received));
  const queuedBeforeToken = await pending();
  check(
    "Token未設定: ローカルキューに保持する",
    queuedBeforeToken.length === 1 && queuedBeforeToken[0].action === "like",
    JSON.stringify(queuedBeforeToken),
  );

  // 手動の一時停止は Token 未設定の初期状態からでも機能し、Token 設定で自動解除されない
  const pausePopup = await context.newPage();
  await pausePopup.goto(`chrome-extension://${initialExtId}/popup.html`);
  await pausePopup.waitForSelector("#pause", { timeout: 10000 });
  await pausePopup.click("#pause");
  await sleep(300);
  check("初期状態からの一時停止: 状態は 停止中", String(await pausePopup.textContent("#state")).trim() === "停止中", String(await pausePopup.textContent("#state")));
  check("初期状態からの一時停止: バッジは –", (await badge()) === "–", await badge());
  await pausePopup.close();

  await freshX.click("#like2");
  await sleep(400);
  check("一時停止中: 新規イベントをキューに入れない", (await pending()).length === 1, JSON.stringify(await pending()));

  await setStorage({ token: "test-token" });
  await sleep(600);
  check("一時停止中: Token設定しても自動再送しない", received.length === 0 && (await pending()).length === 1, JSON.stringify({ received: received.length, pending: (await pending()).length }));
  check("一時停止中: Token設定しても停止を維持", (await worker.evaluate(() => getStatus())).enabled === false);

  // サイトOFFは Token 設定と再開後も維持され、該当サイトのキューは送られない
  await setStorage({ enabled: true, sites: { x: false, pixiv: true, danbooru: true, dmm: true, dlsite: true, melonbooks: true } });
  await sleep(600);
  check("サイトOFF: 再開してもOFFサイトの未送信は送らない", received.length === 0 && (await pending()).length === 1, JSON.stringify({ received: received.length, pending: await pending() }));

  // Token未設定でキューに溜めた後、設定画面でTokenを保存すると自動再送される
  await setStorage({
    enabled: true,
    token: "",
    endpoint: "http://127.0.0.2:8765",
    pending: [],
    queueFull: false,
    sites: { x: true, pixiv: true, danbooru: true, dmm: true, dlsite: true, melonbooks: true },
  });
  await sleep(300);
  clearReceived();
  await freshX.click("#save1");
  await sleep(600);
  check("Token未設定(再確認): 送信せずキュー保持", received.length === 0 && (await pending()).length === 1, JSON.stringify({ received: received.length, pending: await pending() }));

  const tokenOptions = await context.newPage();
  await tokenOptions.goto(`chrome-extension://${initialExtId}/options.html`);
  await tokenOptions.waitForSelector("#token", { timeout: 10000 });
  await tokenOptions.fill("#token", "test-token");
  await tokenOptions.click("#save");
  await sleep(800);
  await tokenOptions.close();
  check("Token設定後: キュー保持分が自動再送される", received.length === 1 && received[0].action === "save", JSON.stringify(received));
  check("Token設定後: 自動再送で未送信が空になる", (await pending()).length === 0, JSON.stringify(await pending()));
  await freshX.close();

  // 通常テスト用にストレージを初期化
  clearReceived();
  await worker.evaluate(() => chrome.storage.local.clear());
  await setStorage({
    enabled: true,
    token: "test-token",
    endpoint: "http://127.0.0.2:8765",
    inventory: false,
    sampling: false,
    sites: { x: true, pixiv: true, danbooru: true, dmm: true, dlsite: true, melonbooks: true },
  });

  // --- ポップアップ: 未受信の区別 ---
  const earlyPopup = await context.newPage();
  await earlyPopup.goto(`chrome-extension://${new URL(worker.url()).host}/popup.html`);
  await earlyPopup.waitForSelector("#lastReceived", { timeout: 10000 });
  const earlyReceivedText = await earlyPopup.textContent("#lastReceived");
  check(
    "ポップアップ: 未受信は区別表示",
    String(earlyReceivedText).trim() === "受信した記録はまだありません",
    String(earlyReceivedText),
  );
  await earlyPopup.close();

  // --- X: 通常の送信 ---
  const page = await context.newPage();
  await page.goto("https://x.com/home?secret=1");
  await page.waitForSelector("#like1", { timeout: 10000 });

  await page.evaluate(() => document.getElementById("like2").click());
  await sleep(300);
  check("合成クリックは記録しない", received.length === 0, JSON.stringify(received));

  clearReceived();
  await page.click("#like1");
  await page.click("#save1");
  await sleep(700);

  const popupAfterLike = await context.newPage();
  await popupAfterLike.goto(`chrome-extension://${new URL(worker.url()).host}/popup.html`);
  await popupAfterLike.waitForSelector("#today", { timeout: 10000 });
  const todayAfterLike = await popupAfterLike.textContent("#today");
  check("ポップアップ: 操作後に今日の件数が増える", String(todayAfterLike).trim() === "2", String(todayAfterLike));
  await popupAfterLike.close();

  check("X: like と save を受信", received.length === 2, JSON.stringify(received));
  check(
    "X: like と save を検出",
    received.some((e) => e.action === "like") && received.some((e) => e.action === "save"),
    JSON.stringify(received.map((e) => e.action)),
  );
  check(
    "X: 画像は media のみ（アイコン除外）",
    received.every((e) => e.images.every((image) => String(image.url).includes("/media/"))),
    JSON.stringify(received.map((e) => e.images)),
  );
  const likeEvent = received.find((e) => e.action === "like");
  check("X: schema は 3", likeEvent?.schema === 3, String(likeEvent?.schema));
  check("X: route は action", likeEvent?.route === "action", String(likeEvent?.route));
  check("X: status は pressed", likeEvent?.status === "pressed", String(likeEvent?.status));
  check("X: collector がある", likeEvent?.collector?.schema_version === 3, JSON.stringify(likeEvent?.collector));
  check("X: surface は timeline", likeEvent?.surface === "timeline", String(likeEvent?.surface));
  check("X: tags を取得", JSON.stringify(likeEvent?.item?.tags) === JSON.stringify(["#foo", "#bar"]), JSON.stringify(likeEvent?.item?.tags));
  check("X: body を取得", likeEvent?.item?.body === "SECRETBODYTEXT", String(likeEvent?.item?.body));
  check("X: author を取得", likeEvent?.item?.author?.name === "SECRETNAME" && likeEvent?.item?.author?.id === "someone", JSON.stringify(likeEvent?.item?.author));
  check("X: variant は displayed", (likeEvent?.images || []).every((i) => i.variant === "displayed"), JSON.stringify(likeEvent?.images?.map((i) => i.variant)));
  check("X: targeted は false（複数画像）", (likeEvent?.images || []).every((i) => i.targeted === false), JSON.stringify(likeEvent?.images?.map((i) => i.targeted)));
  check("X: item は post", likeEvent?.item?.type === "post", JSON.stringify(likeEvent?.item));
  check("X: item.id は status ID", likeEvent?.item?.id === "111", String(likeEvent?.item?.id));
  check("X: 複数枚を1件にまとめる", likeEvent?.images?.length === 2, JSON.stringify(likeEvent?.images));
  check(
    "X: CORS画像はbase64を含む",
    likeEvent?.images?.some((image) => typeof image.data === "string" && image.data.length > 10),
    JSON.stringify(likeEvent?.images?.map((image) => ({ data: image.data?.slice(0, 12), download_error: image.download_error }))),
  );
  check(
    "X: 非CORS画像は理由を記録",
    likeEvent?.images?.some((image) => typeof image.download_error === "string" && image.download_error.length > 0),
    JSON.stringify(likeEvent?.images?.map((image) => image.download_error)),
  );

  // --- X: 切り詰め（上限の明示） ---
  clearReceived();
  await page.click("#like3");
  await sleep(900);
  const truncEvent = received.find((e) => e.item?.id === "333");
  check(
    "X: 切り詰め: body は 2000 字 + フラグ",
    truncEvent?.item?.body?.length === 2000 && truncEvent?.item?.body_truncated === true,
    JSON.stringify({ len: truncEvent?.item?.body?.length, truncated: truncEvent?.item?.body_truncated }),
  );
  check(
    "X: 切り詰め: タグは 30 個 + フラグ",
    Array.isArray(truncEvent?.item?.tags) &&
      truncEvent?.item?.tags.length === 30 &&
      truncEvent?.item?.tags_truncated === true,
    JSON.stringify({ n: truncEvent?.item?.tags?.length, truncated: truncEvent?.item?.tags_truncated }),
  );
  check(
    "X: 切り詰め: 長いタグは 50 字",
    truncEvent?.item?.tags?.[0]?.length === 50,
    String(truncEvent?.item?.tags?.[0]?.length),
  );

  // --- X: author.id 回帰（タイムライン相対hrefの抽出・予約パス誤抽出防止） ---
  const prevXHtml = xHtml;
  xHtml = X_AUTHOR_REGRESSION_HTML;
  const authorPage = await context.newPage();
  await authorPage.goto("https://x.com/home");
  await authorPage.waitForSelector("#relLike", { timeout: 10000 });
  await sleep(300);

  clearReceived();
  await authorPage.click("#relLike");
  await sleep(500);
  check(
    "X author回帰: 相対hrefのUser-Nameから投稿者ハンドルを抽出しリポスト者を拾わない",
    received.length === 1 && received[0]?.item?.author?.id === "real_artist",
    JSON.stringify(received[0]?.item),
  );

  clearReceived();
  await authorPage.click("#statusOnlyLike");
  await sleep(500);
  check(
    "X author回帰: 相対statusリンクから投稿者ハンドルを抽出",
    received.length === 1 && received[0]?.item?.author?.id === "status_only_author",
    JSON.stringify(received[0]?.item),
  );

  clearReceived();
  await authorPage.click("#reservedLinkLike");
  await sleep(500);
  check(
    "X author回帰: /i/web/status や /hashtag しかない投稿で予約パスや home を記録しない",
    received.length === 1 && received[0]?.item?.author === undefined,
    JSON.stringify(received[0]?.item),
  );

  clearReceived();
  await authorPage.click("#noLinkLike");
  await sleep(500);
  check(
    "X author回帰: /home 上のリンクなし投稿で home を author.id に記録しない",
    received.length === 1 && received[0]?.item?.author === undefined,
    JSON.stringify(received[0]?.item),
  );

  clearReceived();
  await authorPage.click("#outsideArticleImg");
  await sleep(500);
  check(
    "X author回帰: article外の画像クリックでサイドバーのプロフィールや home を誤抽出しない",
    received.length === 1 && received[0]?.item?.author === undefined,
    JSON.stringify(received[0]?.item),
  );

  for (const reservedPath of ["/explore", "/notifications", "/messages", "/bookmarks", "/compose/post", "/settings"]) {
    clearReceived();
    await authorPage.goto(`https://x.com${reservedPath}`);
    await authorPage.waitForSelector("#noLinkLike", { timeout: 10000 });
    await sleep(250);
    await authorPage.click("#noLinkLike");
    await sleep(450);
    check(
      `X author回帰: ${reservedPath} で予約パスを author.id に記録しない`,
      received.length === 1 && received[0]?.item?.author === undefined,
      JSON.stringify(received[0]?.item),
    );
  }

  await authorPage.close();
  xHtml = prevXHtml;

  // --- X: 本人コメント（FR-11） ---
  clearReceived();
  await page.click("#replyBtn");
  await sleep(500);
  const commentEvent = received.find((e) => e.action === "comment");
  check("X: コメントを受信", Boolean(commentEvent), JSON.stringify(received));
  check("X: コメント status は confirmed", commentEvent?.status === "confirmed", String(commentEvent?.status));
  check("X: コメント本文は表示DOMから", commentEvent?.comment?.body === "CONFIRMED_COMMENT_BODY", JSON.stringify(commentEvent?.comment));
  check("X: コメント route は action", commentEvent?.route === "action", String(commentEvent?.route));
  check(
    "X: 他人のコメントは記録しない",
    received.filter((e) => e.action === "comment").length === 1 &&
      !String(JSON.stringify(received)).includes("FOREIGN_COMMENT_BODY"),
    JSON.stringify(received.filter((e) => e.action === "comment")),
  );

  const receivedPopup = await context.newPage();
  await receivedPopup.goto(`chrome-extension://${new URL(worker.url()).host}/popup.html`);
  await receivedPopup.waitForSelector("#lastReceived", { timeout: 10000 });
  const receivedText = await receivedPopup.textContent("#lastReceived");
  check(
    "ポップアップ: 受信時刻を表示",
    String(receivedText).includes("最後の受信:"),
    String(receivedText),
  );
  await receivedPopup.close();

  const diag = await worker.evaluate(async () => {
    const tabs = await chrome.tabs.query({});
    const tab = tabs.find((t) => String(t.url || "").startsWith("https://x.com/"));
    if (!tab) return null;
    return chrome.tabs.sendMessage(tab.id, { type: "diagnose" });
  });
  check("X: 診断を取得", Boolean(diag));
  if (diag) {
    const last = diag.lastSuccess?.["x:like"];
    check("X: 成功例はクリック前の like", JSON.stringify(last?.data || []).includes('"like"'), JSON.stringify(last?.data));
    check("X: 一致セレクタを記録", last?.matched === '[data-testid="like"]', String(last?.matched));
    check(
      "X: DOMに本文/名前が無い",
      !String(diag.html).includes("SECRETNAME") &&
        !String(diag.html).includes("SECRETHANDLE") &&
        !String(diag.html).includes("SECRETBODYTEXT"),
    );
    check(
      "X: DOMに属性の秘密が無い",
      !/ROOT_SECRET|ALT_SECRET|TPL_SECRET|TEMPLATE_SECRET|COMMENT_SECRET/.test(String(diag.html)),
      String(diag.html).slice(0, 200),
    );
    check("X: DOMに属性は残る", String(diag.html).includes("data-testid"));
    check("X: DOMは4000字以内", String(diag.html).length <= 4000, String(diag.html).length);
    check("X: 画像候補にSVGが無い", (diag.images || []).every((i) => !/\.svg(?:[?#]|$)/i.test(i.src)));
  }

  // --- X: 解除（aria-pressed 変化） ---
  clearReceived();
  await page.evaluate(() => {
    const b = document.getElementById("like1");
    b.setAttribute("aria-pressed", "true");
    b.dataset.testid = "like";
  });
  await page.click("#like1");
  await sleep(900);
  const removedEvent = received.find((e) => e.action === "like" && e.removed === true);
  check("X: 解除で removed: true", Boolean(removedEvent), JSON.stringify(received));
  check("X: 解除イベントに removed: false はない", received.filter((e) => e.action === "like").every((e) => e.removed !== false), JSON.stringify(received));

  // --- 停止 ---
  await setStorage({ enabled: false });
  await sleep(300);
  check("停止: バッジは –", (await badge()) === "–", await badge());
  clearReceived();
  await page.click("#like2");
  await sleep(400);
  check("停止: クリックしても送らない", received.length === 0, JSON.stringify(received));

  await setStorage({ enabled: true });
  await sleep(300);
  check("再開: バッジは – に戻らない", (await badge()) !== "–", await badge());

  // --- サイト OFF ---
  await setStorage({ sites: { x: false } });
  await sleep(300);
  clearReceived();
  await page.click("#like2");
  await sleep(400);
  check("サイトOFF: 送らない", received.length === 0, JSON.stringify(received));
  await setStorage({
    sites: { x: true, pixiv: true, danbooru: true, dmm: true, dlsite: true, melonbooks: true },
  });

  // --- 画像クリックと別タブのまとめ ---
  clearReceived();
  await page.click("#media");
  await sleep(400);
  check("クリック: 画像クリックを記録", received.length === 1, JSON.stringify(received));
  check(
    "クリック: CORS画像はbase64を含む",
    received[0]?.images?.[0]?.data?.length > 10,
    JSON.stringify(received[0]?.images?.[0]?.data?.slice(0, 12)),
  );
  const sameImageTab = await context.newPage();
  await sameImageTab.goto("https://pbs.twimg.com/media/AAA?format=jpg");
  await sleep(700);
  check(
    "クリック直後の別タブ: 1件にまとめる",
    received.length === 1 && received[0]?.action === "click",
    JSON.stringify(received),
  );
  await sameImageTab.close();

  // --- 直接開いた画像タブ ---
  clearReceived();
  const queryImageTab = await context.newPage();
  await queryImageTab.goto("https://pbs.twimg.com/media/DDD?format=jpg&name=large");
  await sleep(700);
  check(
    "別タブ: ?format= の画像を拾う",
    received.length === 1 && received[0]?.action === "open",
    JSON.stringify(received),
  );
  check(
    "別タブ: ?format= の画像URL",
    String(received[0]?.images?.[0]?.url || "").includes("DDD"),
    JSON.stringify(received),
  );
  await queryImageTab.close();

  // --- Pixiv: DOM 限定（API を呼ばない） ---
  clearReceived();
  const pixiv = await context.newPage();
  await pixiv.goto("https://www.pixiv.net/artworks/12345");
  await pixiv.waitForSelector("#save", { timeout: 10000 });
  await sleep(300);
  await pixiv.click("#save");
  await waitForReceived(1, 3000);

  check("Pixiv: 1件", received.length === 1, JSON.stringify(received));
  check("Pixiv: save を検出", received[0]?.action === "save", String(received[0]?.action));
  check("Pixiv: source は pixiv", received[0]?.source === "pixiv", String(received[0]?.source));
  check("Pixiv: item は artwork", received[0]?.item?.type === "artwork", JSON.stringify(received[0]?.item));
  check("Pixiv: item.id は illust ID", received[0]?.item?.id === "12345", String(received[0]?.item?.id));
  check(
    "Pixiv: DOM の画像だけを使う",
    received[0]?.images?.length === 1 &&
      String(received[0].images[0].url).includes("dom-fallback"),
    JSON.stringify(received[0]?.images),
  );
  check(
    "Pixiv: CORS画像はbase64を含む",
    received[0]?.images?.[0]?.data?.length > 10,
    JSON.stringify(received[0]?.images?.[0]?.data?.slice(0, 12)),
  );
  check("Pixiv: page_count は不明", received[0]?.item?.page_count == null, String(received[0]?.item?.page_count));
  check("Pixiv: schema は 3", received[0]?.schema === 3, String(received[0]?.schema));
  check("Pixiv: surface は detail", received[0]?.surface === "detail", String(received[0]?.surface));
  check("Pixiv: tags を取得", JSON.stringify(received[0]?.item?.tags) === JSON.stringify(["tagA", "tagB"]), JSON.stringify(received[0]?.item?.tags));
  check("Pixiv: body を取得", received[0]?.item?.body === "CAPTION_SECRET", String(received[0]?.item?.body));
  check("Pixiv: author を取得", received[0]?.item?.author?.name === "AUTHOR_NAME" && received[0]?.item?.author?.id === "12345", JSON.stringify(received[0]?.item?.author));
  const pixivImage = received[0]?.images?.[0];
  check("Pixiv: 大きい合成画像を圧縮して送信",
    ["image/png", "image/webp"].includes(pixivImage?.content_type) &&
    pixivImage.width === 1200 && Buffer.from(pixivImage.data, "base64").length <= 180_000,
    JSON.stringify({ type: pixivImage?.content_type, width: pixivImage?.width, encoded: pixivImage?.data?.length }));

  clearReceived();
  await pixiv.reload();
  await pixiv.locator("img").evaluateAll((images) => images.forEach((image) => image.remove()));
  await pixiv.click("#save");
  await sleep(700);
  check("Pixiv: 画像が無いときも作品保存の押下を記録", received[0]?.action === "save" &&
    received[0]?.item?.id === "12345" && received[0]?.images?.length === 0, JSON.stringify(received));

  // Pixiv サイト OFF では API も事件も出ない
  await setStorage({ sites: { pixiv: false } });
  await sleep(300);
  clearReceived();
  await pixiv.reload();
  await pixiv.waitForSelector("#save", { timeout: 10000 });
  await pixiv.click("#save");
  await sleep(700);
  check("Pixiv OFF: 送らない", received.length === 0, JSON.stringify(received));
  await setStorage({
    sites: { x: true, pixiv: true, danbooru: true, dmm: true, dlsite: true, melonbooks: true },
  });

  // --- Melonbooks ---
  clearReceived();
  const melonPage = await context.newPage();
  await melonPage.goto("https://www.melonbooks.co.jp/detail/detail.php?product_id=999");
  await melonPage.waitForSelector("#wish", { timeout: 10000 });
  await melonPage.click("#wish");
  await melonPage.click("#fav");
  await sleep(700);

  check("Melonbooks: 2件", received.length === 2, JSON.stringify(received));
  check(
    "Melonbooks: save と follow",
    received.some((e) => e.action === "save") && received.some((e) => e.action === "follow"),
    JSON.stringify(received.map((e) => e.action)),
  );
  const melonSave = received.find((e) => e.action === "save");
  check("Melonbooks: item は product", melonSave?.item?.type === "product", JSON.stringify(melonSave?.item));
  check("Melonbooks: item.id は product_id", melonSave?.item?.id === "999", String(melonSave?.item?.id));
  check(
    "Melonbooks: 画像は商品画像",
    String(melonSave?.images?.[0]?.url || "").includes("akamaized.net"),
    String(melonSave?.images?.[0]?.url),
  );
  await melonPage.close();

  // --- Melonbooks 一覧 ---
  clearReceived();
  const listPage = await context.newPage();
  await listPage.goto("https://www.melonbooks.co.jp/book/list.php?category_id=9");
  await listPage.waitForSelector("#linked", { timeout: 10000 });
  await sleep(400);

  await listPage.click("#linked");
  await sleep(400);
  check(
    "一覧: リンク内の画像は item 付き",
    received.length === 1 && received[0]?.item?.id === "999",
    JSON.stringify(received),
  );

  await listPage.click("#unlinked");
  await sleep(400);
  check(
    "一覧: 非リンク画像も image として記録",
    received.some((e) => e.item?.type === "image"),
    JSON.stringify(received),
  );

  await listPage.click("#titlelink");
  await sleep(400);
  check(
    "一覧: itemリンクは open で記録",
    received.some((e) => e.action === "open" && e.item?.id === "999"),
    JSON.stringify(received),
  );
  check("一覧: 合計3件", received.length === 3, JSON.stringify(received));
  await listPage.close();

  // --- DLsite ---
  clearReceived();
  const dlPage = await context.newPage();
  await dlPage.goto("https://www.dlsite.com/maniax/work/=/product_id/RJ123.html");
  await dlPage.waitForSelector("#dlfav", { timeout: 10000 });
  await dlPage.click("#dlfav");
  await dlPage.click("#dlfollow");
  await sleep(700);

  check("DLsite: 2件", received.length === 2, JSON.stringify(received));
  check(
    "DLsite: save と follow",
    received.some((e) => e.action === "save") && received.some((e) => e.action === "follow"),
    JSON.stringify(received.map((e) => e.action)),
  );
  const dlSave = received.find((e) => e.action === "save");
  check("DLsite: item.id", dlSave?.item?.id === "RJ123", String(dlSave?.item?.id));
  check(
    "DLsite: 画像は img.dlsite.jp",
    String(dlSave?.images?.[0]?.url || "").includes("img.dlsite.jp"),
    String(dlSave?.images?.[0]?.url),
  );
  await dlPage.close();

  // --- DMM / FANZA ---
  clearReceived();
  const dmmPage = await context.newPage();
  await dmmPage.goto("https://www.dmm.co.jp/dc/doujin/-/detail/=/cid=d_123/");
  await dmmPage.waitForSelector("#dmmfav", { timeout: 10000 });
  await dmmPage.click("#dmmfav");
  await sleep(700);

  check("DMM: 1件", received.length === 1, JSON.stringify(received));
  check("DMM: save", received[0]?.action === "save", String(received[0]?.action));
  check("DMM: item.id は cid", received[0]?.item?.id === "d_123", String(received[0]?.item?.id));
  await dmmPage.close();

  // --- FR-24 第1段: 検索結果ページ（X / Pixiv / Danbooru）とプライバシー回帰 ---
  clearReceived();
  const xSearchPage = await context.newPage();
  await xSearchPage.goto("https://x.com/search?q=blue+sky&src=typed_query&token=X_QUERY_SECRET#X_FRAG_SECRET");
  await xSearchPage.waitForSelector("#xSearchImg", { timeout: 10000 });
  await xSearchPage.fill("#xSearchInput", "FORM_TYPED_SECRET_X");
  await xSearchPage.fill("#xSearchNotes", "TEXTAREA_TYPED_SECRET_X");
  await xSearchPage.click("#xSearchImg");
  await sleep(600);
  check("X検索: 画像クリックを受信", received.length === 1, JSON.stringify(received));
  check(
    "X検索: 予約パス search を author.id に記録しない",
    received[0]?.item?.author === undefined,
    JSON.stringify(received[0]?.item?.author),
  );
  check("X検索: search_term を取得", received[0]?.search_term === "blue sky", String(received[0]?.search_term));
  check("X検索: surface は search", received[0]?.surface === "search", String(received[0]?.surface));
  check(
    "X検索: item.url は q パラメータのみ保持",
    received[0]?.item?.url === "https://x.com/search?q=blue+sky",
    String(received[0]?.item?.url),
  );
  check(
    "X検索: 画像URLのクエリ・フラグメントを除去",
    received[0]?.images?.[0]?.url === "https://pbs.twimg.com/media/SEARCHX1",
    String(received[0]?.images?.[0]?.url),
  );
  const xSearchImgDump = JSON.stringify(received);
  check(
    "プライバシー回帰(X検索): 非検索クエリ・フラグメント・フォーム入力値を送らない",
    ![
      "typed_query",
      "X_QUERY_SECRET",
      "X_FRAG_SECRET",
      "IMG_SECRET_X",
      "IMG_FRAG_X",
      "FORM_SECRET_X",
      "FORM_TYPED_SECRET_X",
      "TEXTAREA_SECRET_X",
      "TEXTAREA_TYPED_SECRET_X",
    ].some((secret) => xSearchImgDump.includes(secret)),
    xSearchImgDump,
  );

  clearReceived();
  await xSearchPage.click("#xSearchLike");
  await sleep(600);
  check("X検索: 投稿いいねでも search_term を付与", received[0]?.search_term === "blue sky", JSON.stringify(received));
  check(
    "プライバシー回帰(X検索): リンクURLの資格情報・非検索クエリ・フラグメントを除去",
    received[0]?.item?.url === "https://x.com/someone/status/444",
    String(received[0]?.item?.url),
  );
  const xSearchLikeDump = JSON.stringify(received);
  check(
    "プライバシー回帰(X検索): 投稿操作で資格情報・秘密クエリ・フォーム値を送らない",
    ![
      "alice",
      "pw123",
      "LINK_SECRET_X",
      "LINK_FRAG_X",
      "IMG_SECRET_X2",
      "IMG_FRAG_X2",
      "FORM_TYPED_SECRET_X",
      "TEXTAREA_TYPED_SECRET_X",
    ].some((secret) => xSearchLikeDump.includes(secret)),
    xSearchLikeDump,
  );

  // X検索ページの診断と棚卸しには検索語・フォーム値を出さない
  const xSearchDiag = await worker.evaluate(async () => {
    const tabs = await chrome.tabs.query({});
    const tab = tabs.find((t) => String(t.url || "").includes("x.com/search"));
    if (!tab) return null;
    return chrome.tabs.sendMessage(tab.id, { type: "diagnose" });
  });
  const xSearchDiagDump = JSON.stringify(xSearchDiag || {});
  check(
    "プライバシー回帰(X検索): 診断に検索語・非検索クエリ・フォーム値を出さない",
    Boolean(xSearchDiag) &&
      xSearchDiag.page?.url === "https://x.com/search" &&
      !["blue sky", "blue+sky", "X_QUERY_SECRET", "FORM_SECRET_X", "FORM_TYPED_SECRET_X", "TEXTAREA_TYPED_SECRET_X"]
        .some((secret) => xSearchDiagDump.includes(secret)),
    xSearchDiagDump.slice(0, 400),
  );

  // 200字上限・空白正規化
  clearReceived();
  const longQuery = encodeURIComponent(`  ${"あ".repeat(120)}   ${"い".repeat(120)}  `);
  await xSearchPage.goto(`https://x.com/search?q=${longQuery}&token=LONG_Q_SECRET`);
  await xSearchPage.waitForSelector("#xSearchImg", { timeout: 10000 });
  await xSearchPage.click("#xSearchImg");
  await sleep(600);
  const expectedLongTerm = `${"あ".repeat(120)} ${"い".repeat(79)}`;
  check(
    "X検索: 200字上限と空白正規化",
    received[0]?.search_term === expectedLongTerm && received[0]?.search_term?.length === 200,
    JSON.stringify({ len: received[0]?.search_term?.length, eq: received[0]?.search_term === expectedLongTerm }),
  );
  check(
    "X検索: 長文検索URLでも非検索クエリを除去し q を200字に正規化",
    !JSON.stringify(received).includes("LONG_Q_SECRET") &&
      new URL(received[0]?.item?.url || "https://invalid").searchParams.get("q") === expectedLongTerm,
    String(received[0]?.item?.url),
  );
  await xSearchPage.close();

  // Pixiv 検索結果ページ（/search.php?word=...）
  clearReceived();
  const pixivSearchPage = await context.newPage();
  await pixivSearchPage.goto("https://www.pixiv.net/search.php?word=%E9%A2%A8%E6%99%AF+%E7%A9%BA&s_mode=s_tag&token=PIXIV_Q_SECRET#PIXIV_FRAG");
  await pixivSearchPage.waitForSelector("#pixivSearchImg", { timeout: 10000 });
  await sleep(300);
  await pixivSearchPage.fill("#pixivSearchInput", "FORM_TYPED_PIXIV");
  await pixivSearchPage.click("#pixivSearchImg");
  await waitForReceived(1, 3000);
  check("Pixiv検索: search_term を取得", received[0]?.search_term === "風景 空", JSON.stringify(received));
  check(
    "Pixiv検索: item.url は word パラメータのみ保持",
    received[0]?.item?.url === "https://www.pixiv.net/search.php?word=%E9%A2%A8%E6%99%AF+%E7%A9%BA",
    String(received[0]?.item?.url),
  );
  const pixivSearchDump = JSON.stringify(received);
  check(
    "プライバシー回帰(Pixiv検索): 非検索クエリ・フラグメント・フォーム値を送らない",
    !["s_mode", "PIXIV_Q_SECRET", "PIXIV_FRAG", "PIMG_SECRET", "PIMG_FRAG", "FORM_SECRET_PIXIV", "FORM_TYPED_PIXIV"]
      .some((secret) => pixivSearchDump.includes(secret)),
    pixivSearchDump,
  );
  await pixivSearchPage.close();

  // Danbooru 検索結果ページ（/posts?tags=...）と詳細ページ（/posts/12345?tags=...）
  clearReceived();
  const dbSearchPage = await context.newPage();
  await dbSearchPage.goto("https://danbooru.donmai.us/posts?tags=1girl+blue_sky&page=2&api_key=DB_KEY_SECRET#DB_FRAG");
  await dbSearchPage.waitForSelector("#danbooruSearchImg", { timeout: 10000 });
  await dbSearchPage.fill("#danbooruSearchInput", "FORM_TYPED_DANBOORU");
  await dbSearchPage.click("#danbooruSearchImg");
  await sleep(600);
  check("Danbooru検索: search_term を取得", received[0]?.search_term === "1girl blue_sky", JSON.stringify(received));
  check(
    "Danbooru検索: item.url は tags パラメータのみ保持",
    received[0]?.item?.url === "https://danbooru.donmai.us/posts?tags=1girl+blue_sky",
    String(received[0]?.item?.url),
  );
  const dbSearchDump = JSON.stringify(received);
  check(
    "プライバシー回帰(Danbooru検索): 非検索クエリ・フラグメント・フォーム値を送らない",
    !["page=2", "api_key", "DB_KEY_SECRET", "DB_FRAG", "DBIMG_SECRET", "DBIMG_FRAG", "FORM_SECRET_DANBOORU", "FORM_TYPED_DANBOORU"]
      .some((secret) => dbSearchDump.includes(secret)),
    dbSearchDump,
  );

  // Danbooru 詳細ページでは tags パラメータを収集・保持しない
  clearReceived();
  await dbSearchPage.goto("https://danbooru.donmai.us/posts/12345?tags=NOT_SEARCH_DETAIL&api_key=DB_DETAIL_SECRET");
  await dbSearchPage.waitForSelector("#image", { timeout: 10000 });
  await dbSearchPage.click("#image");
  await sleep(600);
  check(
    "プライバシー回帰(Danbooru詳細): 非検索パスでは search_term を送らずクエリも除去",
    received.length === 1 &&
      received[0]?.search_term === undefined &&
      received[0]?.item?.url === "https://danbooru.donmai.us/posts/12345" &&
      !JSON.stringify(received).includes("NOT_SEARCH_DETAIL") &&
      !JSON.stringify(received).includes("DB_DETAIL_SECRET"),
    JSON.stringify(received),
  );
  await dbSearchPage.close();

  // 非検索ページ（X /home?q=...）および第2段対象外（DMM /search/?searchstr=...）では収集・保持しない
  clearReceived();
  const nonSearchX = await context.newPage();
  await nonSearchX.goto("https://x.com/home?q=HOME_NOT_SEARCH&token=HOME_Q_SECRET#HOME_FRAG");
  await nonSearchX.waitForSelector("#like1", { timeout: 10000 });
  await nonSearchX.click("#like1");
  await sleep(600);
  check(
    "プライバシー回帰(非検索ページ): X /home の q・非検索クエリを送らない",
    received.length === 1 &&
      received[0]?.search_term === undefined &&
      !["HOME_NOT_SEARCH", "HOME_Q_SECRET", "HOME_FRAG"].some((s) => JSON.stringify(received).includes(s)),
    JSON.stringify(received),
  );
  await nonSearchX.close();

  // --- FR-24 第2段（DMM / DLsite / Melonbooks 検索結果ページ URL からの検索語収集・赤化・プライバシー回帰） ---
  // 1) DMM クエリ形式（book.dmm.co.jp/search/?searchstr=...）
  clearReceived();
  const dmmQueryPage = await context.newPage();
  await dmmQueryPage.goto(
    "https://book.dmm.co.jp/search/?searchstr=%E9%A2%A8%E6%99%AF+%E7%A9%BA&service=ebook&n1=DMM_Q_SECRET#DMM_Q_FRAG",
  );
  await dmmQueryPage.waitForSelector("#dmmSearchImg", { timeout: 10000 });
  await dmmQueryPage.fill("#dmmSearchInput", "FORM_TYPED_DMM");
  await dmmQueryPage.fill("#dmmSearchNotes", "TEXTAREA_TYPED_DMM");
  await dmmQueryPage.click("#dmmSearchImg");
  await sleep(600);
  check("DMM検索(クエリ): search_term を取得", received[0]?.search_term === "風景 空", JSON.stringify(received));
  check(
    "DMM検索(クエリ): item.url は searchstr パラメータのみ保持",
    received[0]?.item?.url === "https://book.dmm.co.jp/search/?searchstr=%E9%A2%A8%E6%99%AF+%E7%A9%BA",
    String(received[0]?.item?.url),
  );
  const dmmQueryDump = JSON.stringify(received);
  check(
    "プライバシー回帰(DMMクエリ検索): 非検索クエリ・フラグメント・フォーム値を送らない",
    !["service=ebook", "n1=", "DMM_Q_SECRET", "DMM_Q_FRAG", "DMMIMG_SECRET", "DMMIMG_FRAG", "FORM_SECRET_DMM", "FORM_TYPED_DMM", "TEXTAREA_SECRET_DMM", "TEXTAREA_TYPED_DMM"]
      .some((secret) => dmmQueryDump.includes(secret)),
    dmmQueryDump,
  );
  await dmmQueryPage.close();

  // 2) DMM パス形式（www.dmm.co.jp/dc/doujin/-/search/=/searchstr=.../）
  clearReceived();
  const dmmPathPage = await context.newPage();
  await dmmPathPage.goto(
    "https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr=%E5%90%8C%E4%BA%BA%20CG/sort=ranking/?utm_source=DMM_PATH_Q_SECRET#DMM_PATH_FRAG",
  );
  await dmmPathPage.waitForSelector("#dmmSearchImg", { timeout: 10000 });
  await dmmPathPage.fill("#dmmSearchInput", "FORM_TYPED_DMM_PATH");
  await dmmPathPage.click("#dmmSearchImg");
  await sleep(600);
  check("DMM検索(パス): search_term を取得", received[0]?.search_term === "同人 CG", JSON.stringify(received));
  check(
    "DMM検索(パス): item.url はクエリ・フラグメントを除去してパスを保持",
    received[0]?.item?.url === "https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr=%E5%90%8C%E4%BA%BA%20CG/sort=ranking/",
    String(received[0]?.item?.url),
  );
  const dmmPathDump = JSON.stringify(received);
  check(
    "プライバシー回帰(DMMパス検索): 非検索クエリ・フラグメント・フォーム値を送らない",
    !["utm_source", "DMM_PATH_Q_SECRET", "DMM_PATH_FRAG", "DMMIMG_SECRET", "FORM_SECRET_DMM", "FORM_TYPED_DMM_PATH"]
      .some((secret) => dmmPathDump.includes(secret)),
    dmmPathDump,
  );
  // DMM 非検索ページ（詳細ページ）では searchstr を収集・保持しない
  clearReceived();
  await dmmPathPage.goto("https://www.dmm.co.jp/dc/doujin/-/detail/=/cid=d_123/?searchstr=DMM_DETAIL_NOT_SEARCH&token=DMM_DETAIL_SECRET#FRAG");
  await dmmPathPage.waitForSelector("#dmmfav", { timeout: 10000 });
  await dmmPathPage.click("#dmmfav");
  await sleep(600);
  check(
    "プライバシー回帰(DMM詳細): 非検索パスでは search_term を送らずクエリも除去",
    received.length === 1 &&
      received[0]?.search_term === undefined &&
      !["DMM_DETAIL_NOT_SEARCH", "DMM_DETAIL_SECRET"].some((s) => JSON.stringify(received).includes(s)),
    JSON.stringify(received),
  );
  await dmmPathPage.close();

  // 3) DLsite パス形式（www.dlsite.com/maniax/fsr/=/.../keyword/.../）
  clearReceived();
  const dlsiteSearchPage = await context.newPage();
  await dlsiteSearchPage.goto(
    "https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/%E9%A2%A8%E6%99%AF%20%E7%A9%BA/order/trend/from/fs.header?utm_source=DL_Q_SECRET#DL_FRAG",
  );
  await dlsiteSearchPage.waitForSelector("#dlsiteSearchImg", { timeout: 10000 });
  await dlsiteSearchPage.fill("#dlsiteSearchInput", "FORM_TYPED_DLSITE");
  await dlsiteSearchPage.fill("#dlsiteSearchNotes", "TEXTAREA_TYPED_DLSITE");
  await dlsiteSearchPage.click("#dlsiteSearchImg");
  await sleep(600);
  check("DLsite検索: search_term を取得", received[0]?.search_term === "風景 空", JSON.stringify(received));
  check(
    "DLsite検索: item.url はクエリ・フラグメントを除去してパスを保持",
    received[0]?.item?.url === "https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/%E9%A2%A8%E6%99%AF%20%E7%A9%BA/order/trend/from/fs.header",
    String(received[0]?.item?.url),
  );
  const dlsiteSearchDump = JSON.stringify(received);
  check(
    "プライバシー回帰(DLsite検索): 非検索クエリ・フラグメント・フォーム値を送らない",
    !["utm_source", "DL_Q_SECRET", "DL_FRAG", "DLIMG_SECRET", "DLIMG_FRAG", "FORM_SECRET_DLSITE", "FORM_TYPED_DLSITE", "TEXTAREA_SECRET_DLSITE", "TEXTAREA_TYPED_DLSITE"]
      .some((secret) => dlsiteSearchDump.includes(secret)),
    dlsiteSearchDump,
  );
  // DLsite 未確定のクエリ形式（?keyword=）および非検索詳細ページでは収集・保持しない
  clearReceived();
  await dlsiteSearchPage.goto("https://www.dlsite.com/home/fsr/?keyword=DL_QUERY_UNVERIFIED&token=DL_Q_SECRET2");
  await dlsiteSearchPage.waitForSelector("#dlsiteSearchImg", { timeout: 10000 });
  await dlsiteSearchPage.click("#dlsiteSearchImg");
  await sleep(600);
  check(
    "プライバシー回帰(DLsite未確定クエリ): ?keyword= は収集せずクエリ除去",
    received.length === 1 &&
      received[0]?.search_term === undefined &&
      received[0]?.item?.url === "https://www.dlsite.com/home/fsr/" &&
      !["DL_QUERY_UNVERIFIED", "DL_Q_SECRET2"].some((s) => JSON.stringify(received).includes(s)),
    JSON.stringify(received),
  );
  clearReceived();
  await dlsiteSearchPage.goto("https://www.dlsite.com/maniax/work/=/product_id/RJ123.html?keyword=DL_DETAIL_NOT_SEARCH&token=DL_DETAIL_SECRET");
  await dlsiteSearchPage.waitForSelector("#dlfav", { timeout: 10000 });
  await dlsiteSearchPage.click("#dlfav");
  await sleep(600);
  check(
    "プライバシー回帰(DLsite詳細): 非検索パスでは search_term を送らずクエリも除去",
    received.length === 1 &&
      received[0]?.search_term === undefined &&
      !["DL_DETAIL_NOT_SEARCH", "DL_DETAIL_SECRET"].some((s) => JSON.stringify(received).includes(s)),
    JSON.stringify(received),
  );
  await dlsiteSearchPage.close();

  // 4) Melonbooks クエリ形式（www.melonbooks.co.jp/search/search.php?mode=search&name=...）
  clearReceived();
  const melonSearchPage = await context.newPage();
  await melonSearchPage.goto(
    "https://www.melonbooks.co.jp/search/search.php?mode=search&name=%E9%A2%A8%E6%99%AF+%E7%A9%BA&text_type=all&category_id=0&token=MB_Q_SECRET#MB_FRAG",
  );
  await melonSearchPage.waitForSelector("#melonSearchImg", { timeout: 10000 });
  await melonSearchPage.fill("#melonSearchInput", "FORM_TYPED_MELON");
  await melonSearchPage.fill("#melonSearchNotes", "TEXTAREA_TYPED_MELON");
  await melonSearchPage.click("#melonSearchImg");
  await sleep(600);
  check("Melonbooks検索: search_term を取得", received[0]?.search_term === "風景 空", JSON.stringify(received));
  check(
    "Melonbooks検索: item.url は name パラメータのみ保持",
    received[0]?.item?.url === "https://www.melonbooks.co.jp/search/search.php?name=%E9%A2%A8%E6%99%AF+%E7%A9%BA",
    String(received[0]?.item?.url),
  );
  const melonSearchDump = JSON.stringify(received);
  check(
    "プライバシー回帰(Melonbooks検索): 非検索クエリ・フラグメント・フォーム値を送らない",
    !["mode=search", "text_type", "category_id", "MB_Q_SECRET", "MB_FRAG", "MBIMG_SECRET", "MBIMG_FRAG", "FORM_SECRET_MELON", "FORM_TYPED_MELON", "TEXTAREA_SECRET_MELON", "TEXTAREA_TYPED_MELON"]
      .some((secret) => melonSearchDump.includes(secret)),
    melonSearchDump,
  );
  // Melonbooks 旧推定パス（/search_list.php）では収集・保持しない
  clearReceived();
  await melonSearchPage.goto("https://www.melonbooks.co.jp/search_list.php?search_list[search_word]=MB_OLD_ESTIMATE&token=MB_OLD_SECRET");
  await melonSearchPage.waitForSelector("#fav", { timeout: 10000 });
  await melonSearchPage.click("#fav");
  await sleep(600);
  check(
    "プライバシー回帰(Melonbooks旧推定パス): /search_list.php では収集せずクエリ除去",
    received.length === 1 &&
      received[0]?.search_term === undefined &&
      !["MB_OLD_ESTIMATE", "MB_OLD_SECRET"].some((s) => JSON.stringify(received).includes(s)),
    JSON.stringify(received),
  );
  await melonSearchPage.close();

  // background 直接経路での資格情報・非検索クエリ・フラグメント除去回帰（第1段 + 第2段3サイト）
  clearReceived();
  await worker.evaluate(async () => {
    const longTerm = "あ".repeat(220);
    await postEvent({
      action: "click",
      source: "x",
      item: {
        type: "image",
        id: null,
        url: "https://userA:secretPw@x.com/search?q=cat&auth=CRED_Q_SECRET#CRED_FRAG",
        title: "",
      },
      images: [
        {
          url: "https://userB:imgPw@pbs.twimg.com/media/CREDIMG?format=jpg&token=CRED_IMG_SECRET#CRED_IMG_FRAG",
        },
      ],
      metadata: { via: "context_menu" },
    });
    await postEvent({
      action: "click",
      source: "dmm",
      item: {
        type: "image",
        id: null,
        url: `https://uDmm:pDmm@www.dmm.co.jp/search/=/searchstr=${encodeURIComponent(longTerm)}/sort=ranking/?auth=DMM_CRED_Q#DMM_CRED_F`,
        title: "",
      },
      images: [{ url: "https://uDmm2:pDmm2@pics.dmm.co.jp/a.jpg?token=DMM_IMG_CRED#F" }],
      metadata: { via: "context_menu" },
    });
    await postEvent({
      action: "click",
      source: "dlsite",
      item: {
        type: "image",
        id: null,
        url: `https://uDl:pDl@www.dlsite.com/maniax/fsr/=/keyword/${encodeURIComponent(longTerm)}/order/trend/?auth=DL_CRED_Q#DL_CRED_F`,
        title: "",
      },
      images: [{ url: "https://uDl2:pDl2@img.dlsite.jp/a.jpg?token=DL_IMG_CRED#F" }],
      metadata: { via: "context_menu" },
    });
    await postEvent({
      action: "click",
      source: "melonbooks",
      item: {
        type: "image",
        id: null,
        url: `https://uMb:pMb@www.melonbooks.co.jp/search/search.php?mode=search&name=${encodeURIComponent(longTerm)}&auth=MB_CRED_Q#MB_CRED_F`,
        title: "",
      },
      images: [{ url: "https://uMb2:pMb2@melonbooks.akamaized.net/a.jpg?token=MB_IMG_CRED#F" }],
      metadata: { via: "context_menu" },
    });
  });
  await sleep(700);
  const credDump = JSON.stringify(received);
  const expected200 = "あ".repeat(200);
  const credX = received.find((e) => e.source === "x");
  const credDmm = received.find((e) => e.source === "dmm");
  const credDl = received.find((e) => e.source === "dlsite");
  const credMb = received.find((e) => e.source === "melonbooks");
  check(
    "プライバシー回帰(資格情報・上限200字): background が第1段・第2段全サイトで資格情報・非検索クエリ・フラグメントを除去し200字上限を適用",
    received.length === 4 &&
      credX?.search_term === "cat" &&
      credX?.item?.url === "https://x.com/search?q=cat" &&
      credX?.images?.[0]?.url === "https://pbs.twimg.com/media/CREDIMG" &&
      credDmm?.search_term === expected200 &&
      credDmm?.item?.url === `https://www.dmm.co.jp/search/=/searchstr=${encodeURIComponent(expected200)}/sort=ranking/` &&
      credDmm?.images?.[0]?.url === "https://pics.dmm.co.jp/a.jpg" &&
      credDl?.search_term === expected200 &&
      credDl?.item?.url === `https://www.dlsite.com/maniax/fsr/=/keyword/${encodeURIComponent(expected200)}/order/trend/` &&
      credDl?.images?.[0]?.url === "https://img.dlsite.jp/a.jpg" &&
      credMb?.search_term === expected200 &&
      credMb?.item?.url === `https://www.melonbooks.co.jp/search/search.php?name=${encodeURIComponent(expected200)}` &&
      credMb?.images?.[0]?.url === "https://melonbooks.akamaized.net/a.jpg" &&
      !["userA", "secretPw", "userB", "imgPw", "uDmm", "pDmm", "uDl", "pDl", "uMb", "pMb", "CRED_Q_SECRET", "CRED_FRAG", "CRED_IMG_SECRET", "DMM_CRED_Q", "DMM_CRED_F", "DMM_IMG_CRED", "DL_CRED_Q", "DL_CRED_F", "DL_IMG_CRED", "MB_CRED_Q", "MB_CRED_F", "MB_IMG_CRED"]
        .some((secret) => credDump.includes(secret)),
    credDump,
  );

  // --- 棚卸し（本文を送らない） ---
  await setStorage({ inventory: true });
  await page.reload();
  await page.waitForSelector("#like1", { timeout: 10000 });
  await sleep(2200);
  const xInventories = inventories.filter((i) => i.source === "x");
  const inv = xInventories[xInventories.length - 1] || null;
  check("棚卸し: 受信できる", Boolean(inv), JSON.stringify(inventories).slice(0, 120));
  check("棚卸し: クエリを送らない", String(inv?.url || "").endsWith("/home"), String(inv?.url));
  const invText = JSON.stringify(inv || {});
  check("棚卸し: like を検出", invText.includes("testid=like"), invText.slice(0, 200));
  check("棚卸し: bookmark を検出", invText.includes("testid=bookmark"), invText.slice(0, 200));
  check("棚卸し: 本文を含まない", !invText.includes("SECRETNAME") && !invText.includes("SECRETBODYTEXT"));

  const sensitivePage = await context.newPage();
  await sensitivePage.goto("https://x.com/i/history");
  await sleep(2400);
  const afterSensitive = inventories.filter((i) => i.source === "x");
  check(
    "棚卸し: 履歴ページを送らない",
    !afterSensitive.some((i) => String(i.url).includes("/i/history")),
    JSON.stringify(afterSensitive.map((i) => i.url)),
  );
  await sensitivePage.close();
  await setStorage({ inventory: false });

  // --- health: inventory 非依存 ---
  xHtml = X_HEALTH_OK;
  const healthPage = await context.newPage();
  await healthPage.goto("https://x.com/someone/status/222");
  await sleep(2500);
  let health = await worker.evaluate(async () => (await chrome.storage.local.get({ health: {} })).health);
  check(
    "検出: inventory OFF でも基準を記録",
    Object.values(health.baseline || {}).some((value) => value > 0),
    JSON.stringify(health.baseline),
  );

  xHtml = X_HEALTH_BROKEN;
  await healthPage.reload();
  await sleep(2400);
  health = await worker.evaluate(async () => (await chrome.storage.local.get({ health: {} })).health);
  check("検出: 1回では疑わない", Object.keys(health.suspects || {}).length === 0, JSON.stringify(health.suspects));

  await healthPage.reload();
  await sleep(2400);
  await healthPage.reload();
  await sleep(2400);
  health = await worker.evaluate(async () => (await chrome.storage.local.get({ health: {} })).health);
  check(
    "検出: 3回0件で疑い",
    Object.values(health.suspects || {}).some((item) => item.action === "like"),
    JSON.stringify(health.suspects),
  );

  xHtml = X_HEALTH_OK;
  for (const id of ["331", "332", "333"]) {
    await healthPage.goto(`https://x.com/someone/status/${id}`);
    await sleep(2400);
  }
  health = await worker.evaluate(async () => (await chrome.storage.local.get({ health: {} })).health);
  check(
    "検出: 新セレクタの初回0件を疑う",
    Object.values(health.suspects || {}).some(
      (item) => String(item.selector).includes("bookmark") && item.reason === "never_matched",
    ),
    JSON.stringify(health.suspects),
  );
  await healthPage.close();

  // --- ページ一括（右クリックメニューが送るメッセージ） ---
  xHtml = X_HTML;
  clearReceived();
  const collectPage = await context.newPage();
  await collectPage.goto("https://x.com/home");
  await collectPage.waitForSelector("#media", { timeout: 10000 });
  await worker.evaluate(async () => {
    const tabs = await chrome.tabs.query({});
    const tab = tabs.find((t) => String(t.url || "").startsWith("https://x.com/"));
    if (tab) await chrome.tabs.sendMessage(tab.id, { type: "atelier-collect-page" });
  });
  await sleep(700);
  const pageCollect = received.filter((e) => e.action === "seen" && e.metadata?.via === "page_collect");
  check("ページ一括: seen を記録", pageCollect.length >= 1, JSON.stringify(received));
  check(
    "ページ一括: 複数画像をまとめる",
    pageCollect.some((e) => e.images.length >= 2),
    JSON.stringify(pageCollect),
  );
  await collectPage.close();

  // --- 閲覧サンプル ---
  await setStorage({ sampling: true });
  clearReceived();
  xHtml = SAMPLE_HTML;
  const samplePage = await context.newPage();
  await samplePage.goto("https://x.com/home");
  await samplePage.waitForSelector(".sample", { timeout: 10000 });
  await samplePage.waitForFunction(() => [...document.images].every((img) => img.complete));
  await sleep(2200);
  check(
    "サンプル: 可視継続中は1秒経過だけで送信しない",
    received.filter((e) => e.metadata?.via === "sample").length === 0,
    JSON.stringify(received).slice(0, 300),
  );
  await samplePage.evaluate(() => window.scrollTo(0, 2400));
  await sleep(800);
  const samples = received.filter((e) => e.metadata?.via === "sample");
  check("サンプル: ON で画面外離脱後に1件選ばれる", samples.length >= 1, JSON.stringify(received).slice(0, 300));
  if (samples.length) {
    check(
      "サンプル: メタデータに範囲と上限がある",
      samples[0].metadata?.sample?.conditions?.includes("10%") &&
        typeof samples[0].metadata?.sample?.selected === "number",
      JSON.stringify(samples[0].metadata),
    );
    check(
      "サンプル: dwell_seconds が実測値（1.5秒以上）になる",
      typeof samples[0].dwell_seconds === "number" && samples[0].dwell_seconds >= 1.5 && samples[0].dwell_seconds <= 300,
      String(samples[0].dwell_seconds),
    );
    check("サンプル: sampling 集計が昇格", samples[0].sampling?.selected >= 1, JSON.stringify(samples[0].sampling));
  }
  await samplePage.close();
  await setStorage({ sampling: false });

  // --- 送信先の検証（content の重複排除を避けて background から直接送る） ---
  const sendDirect = (tag) =>
    worker.evaluate(
      async (name) => {
        await postEvent({
          action: "click",
          source: "x",
          item: { type: "image", id: null, url: `https://x.com/validation-${name}`, title: "" },
          images: [{ url: `https://pbs.twimg.com/media/VALID-${name}?format=jpg` }],
        });
      },
      tag,
    );

  clearReceived();
  await setStorage({ endpoint: "http://127.0.0.1:8799", pending: [] });
  await sendDirect("port");
  await sleep(400);
  check("送信先: 別ポートは送らない", received.length === 0, JSON.stringify(received));
  check("送信先: 別ポートはキューにも入れない", (await pending()).length === 0, JSON.stringify(await pending()));

  await setStorage({ endpoint: "http://example.com:8765", pending: [] });
  await sendDirect("external");
  await sleep(400);
  check("送信先: 外部ホストは送らない", received.length === 0, JSON.stringify(received));
  check("送信先: 外部ホストはキューにも入れない", (await pending()).length === 0, JSON.stringify(await pending()));

  await setStorage({ endpoint: "http://user:pass@127.0.0.1:8765", pending: [] });
  await sendDirect("userinfo");
  await sleep(400);
  check("送信先: 資格情報付きは送らない", received.length === 0, JSON.stringify(received));

  await setStorage({ endpoint: "http://127.0.0.2:8765/nope", pending: [] });
  await sendDirect("path");
  await sleep(400);
  check("送信先: パス付きは送らない", received.length === 0, JSON.stringify(received));

  // リダイレクトは追従しない（失敗としてキューに残る）
  await setStorage({ endpoint: "http://127.0.0.2:8765", pending: [] });
  redirectMode = true;
  await sendDirect("redirect");
  await sleep(600);
  check("送信先: リダイレクトは追従しない", received.length === 0, JSON.stringify(received));
  check("送信先: リダイレクトはキューに残る", (await pending()).length === 1, JSON.stringify(await pending()));
  redirectMode = false;

  // --- flush: 停止中のサイトは送らない ---
  await setStorage({
    enabled: true,
    endpoint: "http://127.0.0.2:8765",
    sites: { x: true, pixiv: false },
    pending: [
      {
        schema: 2,
        action: "click",
        source: "x",
        item: { type: "image", id: null, url: "https://x.com/flush-x", title: "" },
        images: [{ url: "https://pbs.twimg.com/media/FLUSHX?format=jpg", order: 0 }],
        metadata: {},
      },
      {
        schema: 2,
        action: "click",
        source: "pixiv",
        item: { type: "artwork", id: "1", url: "https://www.pixiv.net/artworks/1", title: "" },
        images: [{ url: "https://i.pximg.net/img/flush-p.jpg", order: 0 }],
        metadata: {},
      },
    ],
    queueFull: false,
  });
  clearReceived();
  await worker.evaluate(async () => {
    await flush();
  });
  await sleep(800);
  const flushedSources = received.map((e) => e.source);
  check(
    "flush: 有効サイトだけ送る",
    flushedSources.includes("x") && !flushedSources.includes("pixiv"),
    JSON.stringify(flushedSources),
  );
  const remaining = await pending();
  check(
    "flush: 停止サイトは残る",
    remaining.length === 1 && remaining[0].source === "pixiv",
    JSON.stringify(remaining),
  );
  await setStorage({
    sites: { x: true, pixiv: true, danbooru: true, dmm: true, dlsite: true, melonbooks: true },
    pending: [],
  });

  // --- キュー満杯（受信を止める） ---
  receiverEnabled = false;
  await worker.evaluate(async () => {
    const pending = Array.from({ length: 200 }, (_, index) => ({
      schema: 2,
      action: "click",
      source: "x",
      item: { type: "image", id: null, url: `https://x.com/${index}`, title: "" },
      images: [],
      metadata: {},
    }));
    await chrome.storage.local.set({ pending, queueFull: false, enabled: true });
  });
  await page.bringToFront();
  await sleep(3500);
  await page.click("#like2");
  await sleep(500);

  let queue = await worker.evaluate(async () => {
    const { pending = [], queueFull = false } = await chrome.storage.local.get({
      pending: [],
      queueFull: false,
    });
    const badge = await chrome.action.getBadgeText({});
    return { count: pending.length, queueFull, badge };
  });
  check("キュー満杯: 収集を一時停止", queue.queueFull === true, JSON.stringify(queue));
  check("キュー満杯: 件数は増えない", queue.count === 200, String(queue.count));
  check("キュー満杯: バッジは !", queue.badge === "!", queue.badge);

  const extensionId = new URL(worker.url()).host;
  const popupPage = await context.newPage();
  await popupPage.goto(`chrome-extension://${extensionId}/popup.html`);
  popupPage.on("dialog", (dialog) => dialog.accept());
  await popupPage.waitForSelector("#clear", { timeout: 10000 });
  await popupPage.click("#clear");
  await sleep(600);
  await popupPage.close();
  queue = await worker.evaluate(async () => {
    const { pending = [], queueFull = false } = await chrome.storage.local.get({
      pending: [],
      queueFull: false,
    });
    return { count: pending.length, queueFull };
  });
  check("クリアで再開", queue.count === 0 && queue.queueFull === false, JSON.stringify(queue));

  // --- バッジ: 成功時は空 ---
  const today = new Date().toISOString().slice(0, 10);
  receiverEnabled = true;
  await setStorage({
    counts: { [today]: 120 },
    pending: [],
    queueFull: false,
    enabled: true,
    health: {},
  });
  await sleep(400);
  check("バッジ: 成功時は空", (await badge()) === "", await badge());

  const countPopup = await context.newPage();
  await countPopup.goto(`chrome-extension://${extensionId}/popup.html`);
  await countPopup.waitForSelector("#today", { timeout: 10000 });
  const todayCountText = await countPopup.textContent("#today");
  check("ポップアップ: 今日の件数を実データから表示", String(todayCountText).trim() === "120", String(todayCountText));
  const pendingCountText = await countPopup.textContent("#pending");
  check("ポップアップ: 未送信なしは —", String(pendingCountText).trim() === "—", String(pendingCountText));
  await countPopup.close();

  // --- 診断レポート ---
  diagnosticsPayload = {
    ok: true,
    version: "test",
    uptime_sec: 1,
    events_count: 1,
    download: false,
    recent: [
      {
        schema: 2,
        id: "e1",
        created_at: "2026-11-08T00:00:00+00:00",
        source: "x",
        action: "like",
        item: {
          type: "post",
          id: "111",
          url: "https://x.com/someone/status/111?secret=1",
          title: "",
        },
        images: [
          {
            url: "https://pbs.twimg.com/media/AAA?format=jpg",
            download_error: "404 https://x.com/error?secret=1",
          },
        ],
        metadata: {},
      },
    ],
  };
  await setStorage({
    endpoint: "http://127.0.0.2:8765",
    token: "test-token",
    enabled: true,
    pending: [],
  });
  const reportPage = await context.newPage();
  await reportPage.addInitScript(() => {
    globalThis.__copiedReport = "";
    try {
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: {
          writeText: async (text) => {
            globalThis.__copiedReport = text;
          },
        },
      });
    } catch {
      /* fallback copy is not asserted */
    }
  });
  await reportPage.goto(`chrome-extension://${extensionId}/popup.html`);
  await reportPage.waitForSelector("#report", { timeout: 10000 });
  await reportPage.click("#report");
  await reportPage.waitForFunction(
    () => !document.getElementById("download").hidden,
    null,
    { timeout: 10000 },
  );
  const report = await reportPage.evaluate(() => globalThis.__copiedReport || "");
  check("診断: 安全版を既定にする", report.includes("安全版"), report.slice(0, 300));
  check(
    "診断: 安全版にURL・画像・イベントを載せない",
    !report.includes("x.com") &&
      !report.includes("pbs.twimg.com") &&
      !report.includes("someone") &&
      !report.includes("secret=1") &&
      !report.includes("404"),
    report.slice(-600),
  );
  check(
    "診断: 安全版に行動名を載せない",
    !/like|save|bookmark|follow/.test(report),
    report.slice(0, 600),
  );
  check(
    "診断: 安全版にブラウザ/OSを載せない",
    !report.includes("Chrome") && !report.includes("Firefox") && !report.includes("Linux"),
    report.slice(0, 600),
  );

  await reportPage.check("#full-report");
  await reportPage.click("#report");
  await reportPage.waitForTimeout(600);
  const full = await reportPage.evaluate(() => globalThis.__copiedReport || "");
  check(
    "診断: 完全版はクリップボードに書かない",
    full === "" || full === report,
    `copied=${full.length} chars`,
  );
  const diagRedactedUrls = await reportPage.evaluate(() => ({
    dlsite: redactUrl("https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/SECRET_DL_DIAG/order/trend/?utm=1#f"),
    dmmPath: redactUrl("https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr=SECRET_DMM_DIAG/sort=ranking/?utm=1"),
    dmmQuery: redactUrl("https://book.dmm.co.jp/search/?searchstr=SECRET_DMM_Q_DIAG"),
    melon: redactUrl("https://www.melonbooks.co.jp/search/search.php?mode=search&name=SECRET_MB_DIAG"),
  }));
  check(
    "診断(プライバシー回帰): popup redactUrl が第2段のパス・クエリ検索語をすべて赤化",
    diagRedactedUrls.dlsite === "https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/{search_term}/order/trend/" &&
      diagRedactedUrls.dmmPath === "https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr={search_term}/sort=ranking/" &&
      diagRedactedUrls.dmmQuery === "https://book.dmm.co.jp/search/" &&
      diagRedactedUrls.melon === "https://www.melonbooks.co.jp/search/search.php" &&
      !JSON.stringify(diagRedactedUrls).includes("SECRET_"),
    JSON.stringify(diagRedactedUrls),
  );
  await reportPage.close();

  // --- 再起動後も手動停止・サイトOFFを維持する ---
  await setStorage({
    enabled: false,
    sites: { x: false, pixiv: true, danbooru: true, dmm: true, dlsite: true, melonbooks: true },
  });
  await sleep(300);
  await context.close();
  context = await chromium.launchPersistentContext(profile, {
    headless: true,
    executablePath: chromiumPath,
    viewport: { width: 1280, height: 1200 },
    args: [`--disable-extensions-except=${extDir}`, `--load-extension=${extDir}`],
  });
  worker = context.serviceWorkers()[0];
  if (!worker) worker = await context.waitForEvent("serviceworker", { timeout: 15000 });
  const afterRestart = await worker.evaluate(() => getStatus());
  check("再起動後: 手動停止を維持", afterRestart.enabled === false, JSON.stringify(afterRestart));
  check("再起動後: サイトOFFを維持", afterRestart.sites?.x === false, JSON.stringify(afterRestart.sites));
  check("再起動後: 停止バッジ – を維持", (await badge()) === "–", await badge());
} finally {
  await context.close();
  fs.rmSync(profile, { recursive: true, force: true });
  server.close();
}

console.log(`\n${failures.length ? `FAILED: ${failures.length}` : "all passed"}`);
process.exit(failures.length ? 1 : 0);
