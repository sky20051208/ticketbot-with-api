/**
 * LINE 客服 bot — Cloudflare Workers 版，取代原本本機常駐的 LineBot/line_bind.py。
 *
 * 跑在 Cloudflare 邊緣節點，24/7 都在，不依賴本機電腦開機。
 * 對話進度（_pending：問到姓名還是演唱會）存 D1（Workers 是無狀態的，不能像本機版用記憶體字典）。
 *
 * 路由：
 *   GET/HEAD /webhook        LINE 設定 webhook endpoint 時的探測，回 200
 *   POST     /webhook        真正的事件（follow / message），HMAC 簽章驗證
 *   GET      /api/customers        列出客人（webgui 讀取用，X-Admin-Key 驗證）
 *   POST     /api/customers        新增 / 覆寫客人（webgui 手動新增用）
 *   DELETE   /api/customers/:id    刪除客人
 *
 * 環境變數 / secrets（wrangler secret put）：
 *   LINE_CHANNEL_ACCESS_TOKEN  LINE 推播 / 回覆用
 *   LINE_CHANNEL_SECRET        驗 webhook 簽章用
 *   ADMIN_KEY                  webgui 打 /api/customers 要帶的密鑰，跟 config.py 的
 *                              LINE_WORKER_ADMIN_KEY 要一致
 *   OWNER_LINE_USER_ID         你自己的 LINE userId（選填）。有設的話，客人填好搶票
 *                              資料會額外 push 一則訊息通知你（取代本機版的 winsound 響鈴，
 *                              因為 Worker 跑在雲端、沒辦法讓你的電腦發出聲音）。
 *                              第一次部署時還不知道自己的 userId，可以自己傳訊息給
 *                              bot 一次，用 `wrangler tail` 看 console.log 印出的 userId，
 *                              再設回來。
 */

const MENU_TEXT =
  "您好！\n" +
  "請先告知要搶的演唱會\n" +
  "如果需要登記搶票，請輸入「搶票」";

// 客人輸入「搶票」後回這張表，客人複製整段填好再傳回來。
const FORM_TEXT =
  "請幫我輸入資訊~(複製起來填寫)\n" +
  "有任何疑問請先在這則訊息回覆''取消''\n" +
  "\n" +
  "【活動網址】\n" +
  "請貼售票網站上該場演唱會的活動頁網址\n" +
  "例：https://tixcraft.com/activity/detail/26_xxxxx\n" +
  "例：https://ticketplus.com.tw/activity/xxxxxxxx\n" +
  "\n" +
  "【價位/位置填寫方式】\n" +
  "依想要的順序填，中間用分號 ; 隔開，最後一格填可以接受的價位\n" +
  "例：搖滾A;搖滾B;6800\n" +
  "→ 會先搶搖滾A，沒有再搶搖滾B，都沒有就找接近 6800 的位置\n" +
  "\n" +
  "【會員碼】\n" +
  "有會員預購碼 / 序號才需要填，沒有空白即可";
const FORM_TEMPLATE =
  "活動網址:\n" +
  "適用甚麼登入呢?(fb/google/遠大帳號/寬宏帳號):\n" +
  "帳號:\n" +
  "密碼:\n" +
  "會員碼:\n" +
  "價位/位置:\n" +
  "張數:\n" +
  "演唱會日期:\n" +
  "是否同意清票時以全場隨機(是/否):\n" +
  "備註:";

// 用「包含」而非完全比對：容錯打字變化（多打字、簡繁體）。點 Rich Menu 按鈕送出的
// 也是這些字（type=message），跟客人手打完全同一條路徑，不用另外處理 postback。
const TICKET_KEYWORDS = ["搶票", "抢票", "登記", "登记"];
const CANCEL_KEYWORDS = ["取消", "不要了"];

function matchesAny(text, keywords) {
  return keywords.some(k => text.includes(k));
}

async function lineApi(env, method, path, payload) {
  return fetch(`https://api.line.me${path}`, {
    method,
    headers: {
      "Authorization": `Bearer ${env.LINE_CHANNEL_ACCESS_TOKEN}`,
      "Content-Type": "application/json",
    },
    body: payload !== undefined ? JSON.stringify(payload) : undefined,
  });
}

// text 可以是字串或字串陣列（一次回多則，LINE 上限 5 則）
async function reply(env, replyToken, text) {
  if (!replyToken) return;
  const texts = Array.isArray(text) ? text : [text];
  const res = await lineApi(env, "POST", "/v2/bot/message/reply", {
    replyToken,
    messages: texts.map(t => ({ type: "text", text: t })),
  });
  if (res.status !== 200) {
    console.error(`[LINE] reply 失敗 HTTP ${res.status}: ${await res.text()}`);
  }
}

async function push(env, userId, text) {
  if (!userId) {
    console.log("[LINE] push 略過：OWNER_LINE_USER_ID 沒設定");
    return;
  }
  const res = await lineApi(env, "POST", "/v2/bot/message/push", {
    to: userId,
    messages: [{ type: "text", text }],
  });
  if (res.status !== 200) {
    console.error(`[LINE] push 失敗 HTTP ${res.status}: ${await res.text()}`);
  } else {
    console.log(`[LINE] push 成功 -> ${userId}`);
  }
}

async function displayName(env, userId) {
  const res = await lineApi(env, "GET", `/v2/bot/profile/${userId}`);
  if (res.status === 200) {
    const data = await res.json();
    return data.displayName || "?";
  }
  return "?";
}

async function verifySignature(secret, body, signatureB64) {
  if (!signatureB64) return false;
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]
  );
  const sigBuf = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(body));
  const computed = btoa(String.fromCharCode(...new Uint8Array(sigBuf)));
  return computed === signatureB64;
}

// ---------- D1 helpers ----------

async function getPending(env, userId) {
  return env.DB.prepare("SELECT stage, name FROM pending WHERE user_id = ?")
    .bind(userId).first();
}

async function setPending(env, userId, stage, name) {
  await env.DB.prepare(
    "INSERT INTO pending (user_id, stage, name) VALUES (?, ?, ?) " +
    "ON CONFLICT(user_id) DO UPDATE SET stage = excluded.stage, name = excluded.name"
  ).bind(userId, stage, name ?? null).run();
}

async function clearPending(env, userId) {
  await env.DB.prepare("DELETE FROM pending WHERE user_id = ?").bind(userId).run();
}

// form：客人填的表單（JSON 字串，含帳密）給 GUI 一鍵帶入卡片、「建立 Profile」分頁的登入卡片。
// 傳 null（GUI 手動新增客人）時保留舊的，不要把客人填過的資料洗掉。
async function upsertCustomer(env, userId, name, concert, form = null) {
  await env.DB.prepare(
    "INSERT INTO customers (user_id, name, concert, form) VALUES (?, ?, ?, ?) " +
    "ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, concert = excluded.concert, " +
    "form = COALESCE(excluded.form, customers.form)"
  ).bind(userId, name, concert, form).run();
  const row = await env.DB.prepare("SELECT COUNT(*) AS n FROM customers").first();
  return row.n;
}

// ---------- webhook 對話邏輯 ----------

async function handleEvent(env, ev) {
  const userId = ev.source && ev.source.userId;
  if (!userId) return;
  const replyToken = ev.replyToken;
  const etype = ev.type;

  if (etype === "follow") {
    console.log(`[EVENT] follow userId=${userId}`);
    await reply(env, replyToken, MENU_TEXT);
    return;
  }
  if (etype !== "message") return;

  // 沒有真人專員模式了：bot 只處理「搶票 → 填表」，其餘訊息（客人說要搶哪場、問問題、
  // 貼圖）一律不回，留給你在 LINE 官方帳號手動回 —— 不然每句話都被選單洗版。
  if (etype !== "message" || !ev.message || ev.message.type !== "text") return;

  const text = (ev.message.text || "").trim();
  console.log(`[EVENT] message userId=${userId} text=${text}`);
  if (!text) return;

  const pending = await getPending(env, userId);

  // 取消：優先權最高，填表到一半也能跳出，之後的訊息就留給真人回。
  if (matchesAny(text, CANCEL_KEYWORDS)) {
    await clearPending(env, userId);
    await reply(env, replyToken, "已取消，有任何疑問直接留言，我們會盡快回覆您！");
    return;
  }

  // 填好的表單（貼回來的整段帶「帳號」「密碼」）。要先於搶票關鍵字判斷，
  // 因為客人可能在備註裡寫到「搶票」。
  if (pending && pending.stage === "form" && text.includes("帳號") && text.includes("密碼")) {
    await clearPending(env, userId);
    const fields = parseForm(text);
    // customers.concert 存「日期 網址」：GUI 客人下拉看得到日期，網址之後拿來 parse 平台 / 活動代碼
    const concert = [fields["演唱會日期"], fields["活動網址"]].filter(Boolean).join(" ");
    // 姓名：舊資料有就沿用（之前登記的本名，對帳用），沒有才用 LINE 暱稱
    const existing = await env.DB.prepare("SELECT name FROM customers WHERE user_id = ?")
      .bind(userId).first();
    const name = (existing && existing.name) || await displayName(env, userId);
    // 帳密也存（webgui「建立 Profile」分頁要顯示）；/api/customers 有 ADMIN_KEY 擋
    const total = await upsertCustomer(env, userId, name, concert, JSON.stringify(fields));
    console.log(`[BIND] 姓名=${name} 演唱會日期=${concert} userId=${userId} 共 ${total} 位`);
    // 只通知有人填好，推播不帶帳密
    await push(env, env.OWNER_LINE_USER_ID, `🔔 ${name} 填好搶票資料了，請到聊天室確認`);
    await reply(env, replyToken, doneText(platformName(fields["活動網址"])));
    return;
  }

  if (matchesAny(text, TICKET_KEYWORDS)) {
    await setPending(env, userId, "form", null);
    await reply(env, replyToken, [FORM_TEXT, FORM_TEMPLATE]);
    return;
  }
}

// 填完表單的回覆。「拓元帳號」那兩處依活動網址換成對應平台
function doneText(plat) {
  return (
    "成功搶到票後，我們會第一時間透過 LINE 通知您，通知內容會包含：\n" +
    "\n" +
    "* 搶到的 座位資訊\n" +
    "* 票券價格\n" +
    "* 我們的 匯款帳號\n" +
    "\n" +
    "⚠️ 請務必留意！\n" +
    "由於搶到票後系統通常只會保留約 10 分鐘的結帳時間，因此收到通知後，請先完成代搶服務費的匯款，並跟我們確認。\n" +
    "\n" +
    `確認完成後，我們會立即登出您的${plat}帳號，您即可登入自己的帳號完成票款結帳。\n` +
    "\n" +
    "請勿在我們尚未登出前自行登入帳號！\n" +
    `因為同一個${plat}帳號若同時在不同裝置／地點登入，有可能觸發系統保護機制，導致帳號被鎖定，進而影響結帳流程。\n` +
    "\n" +
    "另外，由於熱門場次競爭非常激烈，我們可能無法搶到您最理想的座位。不過請放心，後續我們也會持續協助清票。\n" +
    "\n" +
    "若後續清到的座位不符合您的需求，再透過 Threads 聯絡我們即可，我們會協助您處理。\n" +
    "\n" +
    "感謝您的信任與支持，祝您順利搶到理想的票！🙌"
  );
}

function platformName(url) {
  const u = url || "";
  if (/tixcraft\.com/i.test(u)) return "拓元";
  if (/kktix\.(com|cc)/i.test(u)) return "KKTIX";
  if (/ticketplus\.com\.tw/i.test(u)) return "遠大";
  if (/kham\.com\.tw/i.test(u)) return "寬宏";
  if (/ibon\.com\.tw/i.test(u)) return "ibon";
  return "售票";
}

// 「欄位:值」逐行拆開（半形 / 全形冒號都吃）。欄位名取括號前那段，
// 例如「張數:」→ 張數、「是否同意清票時以全場隨機(是/否):」→ 是否同意清票時以全場隨機。
function parseForm(text) {
  const out = {};
  for (const line of text.split(/\r?\n/)) {
    const m = line.match(/^(.*?)[:：]\s*(.*)$/);
    if (!m) continue;
    let key = m[1].replace(/[(（].*$/, "").trim();
    if (key.includes("登入")) key = "登入方式";   // 「適用甚麼登入呢?」問句當 key 太醜
    if (key) out[key] = m[2].trim();
  }
  return out;
}

// ---------- /api/customers（webgui 用） ----------

function checkAdminKey(env, request) {
  const key = request.headers.get("X-Admin-Key") || "";
  return !!env.ADMIN_KEY && key === env.ADMIN_KEY;
}

async function handleCustomersApi(env, request, url) {
  if (!checkAdminKey(env, request)) {
    return new Response("unauthorized", { status: 401 });
  }

  // 建立 Profile 完成標記（你跟朋友共用這份 D1，兩邊都看得到誰建好了哪個平台）
  // body: {platform, by}，存成 profiles = {platform: {by, at}}
  const profMatch = url.pathname.match(/^\/api\/customers\/(.+)\/profile$/);
  if (profMatch && request.method === "POST") {
    const userId = decodeURIComponent(profMatch[1]);
    const body = await request.json();
    const platform = (body.platform || "").trim();
    if (!platform) return new Response("platform required", { status: 400 });
    const row = await env.DB.prepare("SELECT profiles FROM customers WHERE user_id = ?")
      .bind(userId).first();
    if (!row) return new Response("not found", { status: 404 });
    let profiles = {};
    try { profiles = row.profiles ? JSON.parse(row.profiles) : {}; } catch (_) {}
    profiles[platform] = { by: (body.by || "").trim() || "?", at: Date.now() };
    await env.DB.prepare("UPDATE customers SET profiles = ? WHERE user_id = ?")
      .bind(JSON.stringify(profiles), userId).run();
    return Response.json({ ok: true, profiles });
  }

  const delMatch = url.pathname.match(/^\/api\/customers\/(.+)$/);
  if (delMatch && request.method === "DELETE") {
    const userId = decodeURIComponent(delMatch[1]);
    const res = await env.DB.prepare("DELETE FROM customers WHERE user_id = ?")
      .bind(userId).run();
    if (res.meta.changes === 0) return new Response("not found", { status: 404 });
    return Response.json({ ok: true });
  }

  if (url.pathname === "/api/customers" && request.method === "GET") {
    const { results } = await env.DB.prepare(
      "SELECT user_id, name, concert, form, profiles FROM customers ORDER BY name"
    ).all();
    const parse = v => { try { return v ? JSON.parse(v) : null; } catch (_) { return null; } };
    return Response.json(results.map(r => ({
      user_id: r.user_id, name: r.name, concert: r.concert || "",
      form: parse(r.form), profiles: parse(r.profiles) || {},
    })));
  }

  if (url.pathname === "/api/customers" && request.method === "POST") {
    const body = await request.json();
    const userId = (body.user_id || "").trim();
    if (!userId) return new Response("user_id required", { status: 400 });
    await upsertCustomer(env, userId,
      (body.name || "").trim() || "(未命名)", (body.concert || "").trim());
    return Response.json({ ok: true });
  }

  return new Response("not found", { status: 404 });
}

// ---------- 結帳頁截圖（Selenium 截圖只含瀏覽器內容，不含桌面/工具列） ----------
// LINE 圖片訊息要求公開 HTTPS 網址讓 LINE 主動抓圖，本機 Python 沒有公開網址，
// 借這裡暫存 + 服務：POST 上傳、GET /img/:id 公開讀取（id 是 UUID，無法猜測）。

const SCREENSHOT_TTL_MS = 60 * 60 * 1000; // 1 小時：夠 LINE 抓圖 + 重試，過期即失效降低外流風險

async function handleUploadScreenshot(env, request) {
  if (!checkAdminKey(env, request)) {
    return new Response("unauthorized", { status: 401 });
  }
  const bytes = await request.arrayBuffer();
  if (bytes.byteLength === 0) {
    return new Response("empty body", { status: 400 });
  }
  const id = crypto.randomUUID();
  const now = Date.now();
  await env.DB.prepare("INSERT INTO screenshots (id, data, created_at) VALUES (?, ?, ?)")
    .bind(id, bytes, now).run();
  // 順手清掉過期的舊截圖（沒有另外排 cron，量體小，搭上傳時機清就夠）
  await env.DB.prepare("DELETE FROM screenshots WHERE created_at < ?")
    .bind(now - SCREENSHOT_TTL_MS).run();
  const url = `${new URL(request.url).origin}/img/${id}`;
  return Response.json({ id, url });
}

async function handleGetImage(env, id) {
  const row = await env.DB.prepare("SELECT data, created_at FROM screenshots WHERE id = ?")
    .bind(id).first();
  if (!row) return new Response("not found", { status: 404 });
  if (Date.now() - row.created_at > SCREENSHOT_TTL_MS) {
    await env.DB.prepare("DELETE FROM screenshots WHERE id = ?").bind(id).run();
    return new Response("expired", { status: 404 });
  }
  // D1 撈回的 BLOB 直接塞給 Response 會被當成數字陣列字串化（逗號分隔），
  // 明確包成 Uint8Array 才會正確輸出成 binary。
  const data = new Uint8Array(row.data);
  // 依實際位元組判 content-type：大截圖 Python 端會壓成 JPEG（FF D8），小的維持 PNG。
  // content-type 要跟實際格式一致，否則 LINE 抓圖可能拒絕。
  const isJpeg = data[0] === 0xff && data[1] === 0xd8;
  return new Response(data, {
    headers: {
      "Content-Type": isJpeg ? "image/jpeg" : "image/png",
      "Cache-Control": "private, max-age=3600",
    },
  });
}

// ---------- entry ----------

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (url.pathname === "/webhook") {
      if (request.method === "GET" || request.method === "HEAD") {
        return new Response(null, { status: 200 });
      }
      if (request.method === "POST") {
        const body = await request.text();
        const sig = request.headers.get("X-Line-Signature") || "";
        if (!(await verifySignature(env.LINE_CHANNEL_SECRET, body, sig))) {
          return new Response("bad signature", { status: 403 });
        }
        const events = JSON.parse(body).events || [];
        await Promise.all(events.map(ev =>
          handleEvent(env, ev).catch(e => console.error("[ERROR]", e))
        ));
        return new Response("OK", { status: 200 });
      }
    }

    if (url.pathname.startsWith("/api/customers")) {
      return handleCustomersApi(env, request, url);
    }

    if (url.pathname === "/api/screenshot" && request.method === "POST") {
      return handleUploadScreenshot(env, request);
    }

    const imgMatch = url.pathname.match(/^\/img\/([0-9a-f-]+)$/);
    if (imgMatch && request.method === "GET") {
      return handleGetImage(env, imgMatch[1]);
    }

    return new Response("not found", { status: 404 });
  },
};
