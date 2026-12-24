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
 *   PUBLIC_URL                 Worker 對外網址（例 https://linebot-ticket.xxx.workers.dev，
 *                              無結尾斜線）。有設才會用網頁表單，沒設退回文字表單。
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
const SHARE_KEYWORDS = ["分享我們", "分享我们", "分享"];

// LINE 官方帳號加好友連結（見 config.py LINE 區塊 / memory project_line_oa）。
// 用純連結回一則文字訊息，而不是 recommendOA 深連結 —— 後者只能叫出 LINE 內建的
// 好友分享面板，不能複製連結、也不能用其他 app（WhatsApp/簡訊/IG）分享。
// 純連結的文字訊息可以直接長按複製，或用 LINE 原生「轉傳」功能送給任何人。
const LINE_OA_BASIC_ID = "@499rnwpv";
const SHARE_TEXT =
  "謝謝你的支持！歡迎把我們分享給朋友 🙌\n" +
  "這是加好友連結（可直接複製或轉傳）：\n" +
  `https://line.me/R/ti/p/${LINE_OA_BASIC_ID}`;

function matchesAny(text, keywords) {
  return keywords.some(k => text.includes(k));
}

// 拓元 TIXUISID 教學影片（見 LineBot/upload_asset.py 上傳 assets 表）。
function tixuisidVideoMessage(env) {
  return {
    type: "video",
    originalContentUrl: `${env.PUBLIC_URL}/assets/tixuisid_tutorial.mp4`,
    previewImageUrl: `${env.PUBLIC_URL}/assets/tixuisid_tutorial_preview.jpg`,
  };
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

async function replyRaw(env, replyToken, messages) {
  if (!replyToken) return;
  const res = await lineApi(env, "POST", "/v2/bot/message/reply", { replyToken, messages });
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
  if (etype === "postback") {
    await handlePostback(env, userId, replyToken, ev.postback && ev.postback.data);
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
    await saveForm(env, userId, parseForm(text));
    await reply(env, replyToken, doneText(platformName(parseForm(text)["活動網址"])));
    return;
  }

  // 分享按鈕/關鍵字：優先權高於搶票（避免「分享」被其他比對截走），且本身跟 pending 表單無關
  if (matchesAny(text, SHARE_KEYWORDS)) {
    await reply(env, replyToken, SHARE_TEXT);
    return;
  }

  if (matchesAny(text, TICKET_KEYWORDS)) {
    await setPending(env, userId, "form", null);
    if (env.PUBLIC_URL) {
      // 網頁表單：按鈕開啟，欄位有說明跟下拉，不用客人複製貼上
      const link = `${env.PUBLIC_URL}/form?t=${await signToken(env, userId)}`;
      const orders = await listOrders(env, userId);
      if (!orders.length) {
        // 第一次登記：順便附拓元 TIXUISID 教學影片（拓元登入態可以只貼這顆值，
        // 不用整串 cookie 也不用給密碼）。素材見 /assets/:name（LineBot/upload_asset.py 上傳）。
        await replyRaw(env, replyToken, [
          tixuisidVideoMessage(env),
          {
            type: "template",
            altText: "請點開連結填寫搶票資料",
            template: {
              type: "buttons",
              text: "請點下方按鈕填寫搶票資料（約 1 分鐘），每一欄都有說明。填完會自動通知我們。",
              actions: [{ type: "uri", label: "填寫搶票資料", uri: link }],
            },
          },
        ].filter(Boolean));
        return;
      }
      // 已有訂單：每筆一張卡（修改 / 刪除），最後一張「新增一場」。LINE 輪播上限 10 張
      const shown = orders.slice(-9);
      const columns = [];
      for (const o of shown) {
        const olink = `${env.PUBLIC_URL}/form?t=${await signToken(env, userId, o.id)}`;
        columns.push({
          text: orderLabel(o.form).slice(0, 110),
          actions: [{ type: "uri", label: "修改訂單", uri: olink },
                    { type: "postback", label: "刪除訂單", data: `del_ask:${o.id}` }],
        });
      }
      columns.push({
        text: `目前有 ${orders.length} 筆搶票訂單。想再登記另一場演唱會，請按「新增一場」。`,
        actions: [{ type: "uri", label: "＋新增一場", uri: link },
                  { type: "postback", label: "先不用", data: "noop" }],
      });
      await replyRaw(env, replyToken, [{
        type: "template", altText: "您的搶票訂單：修改、刪除或新增一場",
        template: { type: "carousel", columns },
      }]);
      return;
    }
    await reply(env, replyToken, [FORM_TEXT, FORM_TEMPLATE]);
    return;
  }
}

// ---------- 訂單（一位客人可以有多筆，例如同時登記寬宏跟拓元） ----------

async function listOrders(env, userId) {
  const { results } = await env.DB.prepare(
    "SELECT id, form FROM orders WHERE user_id = ? ORDER BY id").bind(userId).all();
  return results.map(r => ({ id: r.id, form: safeParse(r.form) || {} }));
}

function safeParse(v) { try { return v ? JSON.parse(v) : null; } catch (_) { return null; } }

// 訂單的一行描述：寬宏｜全場｜P1IDAX7V｜2張
function orderLabel(form) {
  const url = form["活動網址"] || "";
  const m = url.match(/PRODUCT_ID=([A-Za-z0-9]+)/i) || url.match(/\/(?:detail|game|events)\/([^/?#]+)/i);
  return [platformName(url), form["演唱會日期"] || "全場", m && m[1].slice(0, 16),
          form["張數"] && `${form["張數"]}張`].filter(Boolean).join("｜");
}

// customers.form / concert 永遠 = 最新一筆訂單（舊版 GUI 只認這欄，也當「最近登記了什麼」）；沒訂單就清空
async function syncCustomerForm(env, userId) {
  const orders = await listOrders(env, userId);
  const last = orders[orders.length - 1];
  const concert = last ? [last.form["演唱會日期"], last.form["活動網址"]].filter(Boolean).join(" ") : "";
  await env.DB.prepare("UPDATE customers SET form = ?, concert = ? WHERE user_id = ?")
    .bind(last ? JSON.stringify(last.form) : null, concert, userId).run();
}

// 存客人填好的表單（文字貼回 / 網頁表單共用）並通知你。orderId>0 = 修改那筆，否則新增一筆
async function saveForm(env, userId, fields, orderId = 0) {
  const concert = [fields["演唱會日期"], fields["活動網址"]].filter(Boolean).join(" ");
  // 姓名：舊資料有就沿用（之前登記的本名，對帳用），沒有才用 LINE 暱稱
  const existing = await env.DB.prepare("SELECT name FROM customers WHERE user_id = ?")
    .bind(userId).first();
  const name = (existing && existing.name) || await displayName(env, userId);
  const json = JSON.stringify(fields);
  const total = await upsertCustomer(env, userId, name, concert, json);
  let isNew = true;
  if (orderId > 0) {
    const res = await env.DB.prepare("UPDATE orders SET form = ? WHERE id = ? AND user_id = ?")
      .bind(json, orderId, userId).run();
    isNew = res.meta.changes === 0;     // 那筆已被刪掉就當新增
  }
  if (isNew) {
    await env.DB.prepare("INSERT INTO orders (user_id, form, created_at) VALUES (?, ?, ?)")
      .bind(userId, json, Date.now()).run();
  }
  await syncCustomerForm(env, userId);
  console.log(`[BIND] 姓名=${name} ${isNew ? "新增" : "修改"}訂單 ${orderLabel(fields)} userId=${userId} 共 ${total} 位`);
  // 只通知有人填好，推播不帶帳密
  await push(env, env.OWNER_LINE_USER_ID,
    `🔔 ${name} ${isNew ? "新增" : "修改"}了搶票資料：${orderLabel(fields)}，請到聊天室確認`);
}

// ---------- 網頁表單（/form） ----------
// 連結帶簽章 token：userId.到期時間.HMAC（用 LINE_CHANNEL_SECRET 簽，不用多設 secret）。
// 只有 bot 發給客人的連結有效，客人不用登入 LINE Login / LIFF。

const FORM_TOKEN_TTL_MS = 24 * 60 * 60 * 1000;

function b64url(buf) {
  return btoa(String.fromCharCode(...new Uint8Array(buf)))
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function hmac(env, data) {
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(env.LINE_CHANNEL_SECRET),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return b64url(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(data)));
}

// orderId = 0 代表新增一筆；>0 = 修改那筆訂單
async function signToken(env, userId, orderId = 0) {
  const payload = `${userId}.${orderId}.${Date.now() + FORM_TOKEN_TTL_MS}`;
  return `${payload}.${await hmac(env, payload)}`;
}

// 回 {userId, orderId}，無效 / 過期回 null
async function verifyToken(env, token) {
  const parts = (token || "").split(".");
  if (parts.length !== 4) return null;
  const [userId, orderId, exp, sig] = parts;
  if (sig !== await hmac(env, `${userId}.${orderId}.${exp}`)) return null;
  if (Date.now() > Number(exp)) return null;
  return { userId, orderId: Number(orderId) || 0 };
}

const esc = s => String(s ?? "").replace(/[&<>"']/g,
  c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const PAGE_CSS = `
body{font-family:-apple-system,"Noto Sans TC",sans-serif;margin:0;background:#f4f5f7;color:#222}
.w{max-width:520px;margin:0 auto;padding:16px}
h1{font-size:20px;margin:8px 0 12px}
.card{background:#fff;border-radius:12px;padding:14px 16px;margin-bottom:12px;box-shadow:0 1px 3px #0001}
label{display:block;font-weight:600;margin-bottom:4px}
.hint{font-size:13px;color:#666;margin:2px 0 8px;line-height:1.5}
input,select,textarea{width:100%;box-sizing:border-box;font-size:16px;padding:10px;border:1px solid #ccc;border-radius:8px;background:#fff}
button{width:100%;font-size:17px;padding:14px;border:0;border-radius:10px;background:#06c755;color:#fff;font-weight:700}
.req{color:#d33}.warn{background:#fff6e0;border-radius:8px;padding:10px;font-size:13px;line-height:1.6}
`;

function page(title, body) {
  return new Response(
    `<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">` +
    `<meta name="viewport" content="width=device-width,initial-scale=1">` +
    `<title>${esc(title)}</title><style>${PAGE_CSS}</style></head><body><div class="w">${body}</div></body></html>`,
    { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });
}

function field(name, label, hint, input, required = true) {
  return `<div class="card"><label>${label}${required ? ' <span class="req">*</span>' : ""}</label>` +
    (hint ? `<div class="hint">${hint}</div>` : "") + input + `</div>`;
}

function formPage(token, prev, concerts) {
  const v = k => esc(prev[k] || "");
  const opt = (list, cur) => list.map(o => `<option${o === cur ? " selected" : ""}>${o}</option>`).join("");
  const curUrl = prev["活動網址"] || "";
  const concertOptions = concerts.length
    ? `<option value="">請選擇</option>` + concerts.map(c =>
        `<option value="${esc(c.url)}"${c.url === curUrl ? " selected" : ""}>${esc(c.name)}</option>`).join("")
    : `<option value="">（目前還沒有可選的場次，請跟我們說一聲）</option>`;
  const body =
    `<h1>搶票資料</h1>` +
    `<form method="post" action="/form">` +
    `<input type="hidden" name="t" value="${esc(token)}">` +
    field("活動網址", "要搶哪一場", "從我們開放代搶的場次裡選一個",
      `<select name="活動網址" required>${concertOptions}</select>`) +
    field("演唱會日期", "要搶哪一天", "例：12/25，有多場請寫清楚是哪一場；只有一場就寫「全場」",
      `<input name="演唱會日期" required value="${v("演唱會日期")}">`) +
    field("登入方式", "你平常用什麼登入該售票網站？", "我們會用你的帳號幫你搶，請選你註冊時用的方式",
      `<select name="登入方式" id="login-method" required><option value="">請選擇</option>${opt(["拓元-fb", "拓元-google", "拓元-tixuisid", "遠大帳號", "寬宏帳號", "KKTIX 帳號", "ibon 帳號"], prev["登入方式"])}</select>`) +
    field("帳號", "帳號", "拓元請填 fb 或 google 的帳號（email 或手機）；其他平台填該站帳號。<br>若登入方式選「拓元-tixuisid」，這裡改填 TIXUISID 值（看我們傳的教學影片），密碼留空即可",
      `<input name="帳號" id="acc-input" required value="${v("帳號")}" autocomplete="off">`) +
    field("密碼", "密碼", "只用於幫你搶票，搶到後我們會立刻登出，不會改動你的帳號<br><span style=\"color:#d33;font-weight:600\">選「拓元-tixuisid」免填</span>",
      `<input name="密碼" id="pwd-input" required value="${v("密碼")}" autocomplete="off">`) +
    field("價位/位置", "想搶的價位 / 位置（依順序）", "用分號 ; 隔開，最後一格填你可以接受的價位。<br>例：<b>搖滾A;搖滾B;6800</b> → 先搶搖滾A，沒有再搶搖滾B，都沒有就找接近 6800 的位置",
      `<input name="價位/位置" required value="${v("價位/位置")}">`) +
    field("張數", "張數", "", `<select name="張數" required>${opt(["1", "2", "3", "4"], prev["張數"] || "2")}</select>`) +
    field("是否同意清票時以全場隨機", "沒搶到想要的，要不要幫你「清票」？",
      "開賣後常會陸續釋出退票。<br>選「是」：想要的都沒了，就隨機搶任何還有的位置（比較容易搶到，位置不一定好）<br>選「否」：只搶你填的價位 / 位置，沒有就不買",
      `<select name="是否同意清票時以全場隨機" required>${opt(["是", "否"], prev["是否同意清票時以全場隨機"] || "是")}</select>`) +
    field("代搶費", "討論好的代搶費", "填我們事先跟你談好的代搶費金額（數字即可），例：500",
      `<input name="代搶費" required inputmode="numeric" value="${v("代搶費")}" placeholder="例：500">`) +
    field("會員碼", "會員預購碼 / 序號", "有才填，沒有就空白",
      `<input name="會員碼" value="${v("會員碼")}">`, false) +
    field("備註", "備註", "有其他需求寫在這裡",
      `<textarea name="備註" rows="3">${v("備註")}</textarea>`, false) +
    `<div class="warn">⚠️ 搶到票後請等我們通知，<b>不要自己先登入該帳號</b>（同時登入可能被鎖）。` +
    `搶到的票只保留約 10 分鐘，請先完成匯款再結帳。</div><br>` +
    `<button type="submit">送出</button></form>` +
    `<script>(function(){` +
    `var sel=document.getElementById("login-method"),pwd=document.getElementById("pwd-input");` +
    `function sync(){var isTix=sel.value==="拓元-tixuisid";pwd.required=!isTix;pwd.placeholder=isTix?"此登入方式免填":"";}` +
    `sel.addEventListener("change",sync);sync();` +
    `})();</script>`;
  return page("搶票資料", body);
}

async function handleFormPage(env, request, url) {
  if (request.method === "GET") {
    const token = url.searchParams.get("t") || "";
    const t = await verifyToken(env, token);
    if (!t) return page("連結失效", `<h1>連結已失效</h1><p>請回 LINE 重新輸入「搶票」取得新的連結。</p>`);
    let prev = {};
    if (t.orderId > 0) {          // 修改：帶入那一筆；新增：空白表單
      const row = await env.DB.prepare("SELECT form FROM orders WHERE id = ? AND user_id = ?")
        .bind(t.orderId, t.userId).first();
      prev = (row && safeParse(row.form)) || {};
    }
    return formPage(token, prev, await listConcerts(env));
  }
  if (request.method === "POST") {
    const data = await request.formData();
    const t = await verifyToken(env, data.get("t"));
    if (!t) return page("連結失效", `<h1>連結已失效</h1><p>請回 LINE 重新輸入「搶票」。</p>`);
    const userId = t.userId;
    const fields = {};
    for (const k of ["活動網址", "演唱會日期", "登入方式", "帳號", "密碼", "價位/位置", "張數",
                     "是否同意清票時以全場隨機", "代搶費", "會員碼", "備註"]) {
      fields[k] = String(data.get(k) || "").trim().slice(0, 500);
    }
    if (!/^https?:\/\//i.test(fields["活動網址"])) {
      return page("網址不對", `<h1>活動網址要以 https:// 開頭</h1><p>請按上一頁修正後再送出。</p>`);
    }
    await clearPending(env, userId);
    await saveForm(env, userId, fields, t.orderId);
    await push(env, userId, doneText(platformName(fields["活動網址"])));
    return page("完成", `<h1>✅ 已收到</h1><p>詳細說明已傳到 LINE，請回 LINE 查看。<br>搶到票我們會第一時間通知你。</p>`);
  }
  return new Response("method not allowed", { status: 405 });
}

// 刪除訂單（data = del_ask:<訂單id> → 確認 → del_yes:<訂單id>）：只刪那一筆，客人姓名保留（對帳用）
async function handlePostback(env, userId, replyToken, data) {
  const [act, idStr] = (data || "").split(":");
  const orderId = Number(idStr) || 0;
  if (act === "del_ask") {
    const row = await env.DB.prepare("SELECT form FROM orders WHERE id = ? AND user_id = ?")
      .bind(orderId, userId).first();
    if (!row) { await reply(env, replyToken, "找不到這筆訂單（可能已經刪除了）。"); return; }
    await replyRaw(env, replyToken, [{
      type: "template",
      altText: "確定要刪除這筆訂單嗎？",
      template: {
        type: "confirm",
        text: `確定要刪除「${orderLabel(safeParse(row.form) || {})}」嗎？刪除後我們就不會幫您搶這場囉。`.slice(0, 240),
        actions: [
          { type: "postback", label: "確定刪除", data: `del_yes:${orderId}` },
          { type: "postback", label: "不刪除", data: "del_no" },
        ],
      },
    }]);
  } else if (act === "del_yes") {
    const row = await env.DB.prepare("SELECT form FROM orders WHERE id = ? AND user_id = ?")
      .bind(orderId, userId).first();
    if (!row) { await reply(env, replyToken, "這筆訂單已經不在了。"); return; }
    await env.DB.prepare("DELETE FROM orders WHERE id = ? AND user_id = ?").bind(orderId, userId).run();
    await syncCustomerForm(env, userId);
    await clearPending(env, userId);
    const c = await env.DB.prepare("SELECT name FROM customers WHERE user_id = ?").bind(userId).first();
    await push(env, env.OWNER_LINE_USER_ID,
      `🗑 ${(c && c.name) || "客人"} 刪除了搶票訂單：${orderLabel(safeParse(row.form) || {})}，若已開搶請停掉`);
    await reply(env, replyToken, "已刪除這筆搶票訂單。之後想搶再輸入「搶票」即可。");
  } else if (act === "del_no") {
    await reply(env, replyToken, "好的，訂單保留，不刪除。");
  }
  // noop：「先不用」，不回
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
    await env.DB.prepare("DELETE FROM orders WHERE user_id = ?").bind(userId).run();
    const res = await env.DB.prepare("DELETE FROM customers WHERE user_id = ?")
      .bind(userId).run();
    if (res.meta.changes === 0) return new Response("not found", { status: 404 });
    return Response.json({ ok: true });
  }

  if (url.pathname === "/api/customers" && request.method === "GET") {
    const { results } = await env.DB.prepare(
      "SELECT user_id, name, concert, form, profiles FROM customers ORDER BY name"
    ).all();
    const { results: all } = await env.DB.prepare("SELECT id, user_id, form FROM orders ORDER BY id").all();
    const byUser = {};
    for (const o of all) (byUser[o.user_id] ||= []).push({ id: o.id, form: safeParse(o.form) || {} });
    // form = 最新一筆（舊版 GUI 相容）；orders = 全部訂單
    return Response.json(results.map(r => ({
      user_id: r.user_id, name: r.name, concert: r.concert || "",
      form: safeParse(r.form), orders: byUser[r.user_id] || [], profiles: safeParse(r.profiles) || {},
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

// ---------- /api/concerts（webgui「場次管理」用；客人表單的下拉也讀同一份） ----------

async function listConcerts(env) {
  const { results } = await env.DB.prepare(
    "SELECT id, name, url FROM concerts ORDER BY id DESC").all();
  return results;
}

async function handleConcertsApi(env, request, url) {
  if (!checkAdminKey(env, request)) {
    return new Response("unauthorized", { status: 401 });
  }

  const delMatch = url.pathname.match(/^\/api\/concerts\/(\d+)$/);
  if (delMatch && request.method === "DELETE") {
    const res = await env.DB.prepare("DELETE FROM concerts WHERE id = ?")
      .bind(Number(delMatch[1])).run();
    if (res.meta.changes === 0) return new Response("not found", { status: 404 });
    return Response.json({ ok: true });
  }

  if (url.pathname === "/api/concerts" && request.method === "GET") {
    return Response.json(await listConcerts(env));
  }

  if (url.pathname === "/api/concerts" && request.method === "POST") {
    const body = await request.json();
    const name = (body.name || "").trim();
    const curl = (body.url || "").trim();
    if (!name || !curl) return new Response("name/url required", { status: 400 });
    if (!/^https?:\/\//i.test(curl)) return new Response("url 要以 https:// 開頭", { status: 400 });
    await env.DB.prepare("INSERT INTO concerts (name, url, created_at) VALUES (?, ?, ?)")
      .bind(name, curl, Date.now()).run();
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

// ---------- 常駐素材（教學影片/縮圖）：一次上傳，長期提供；跟 screenshots 的差別是沒有 TTL ----------

async function handleUploadAsset(env, request, name) {
  if (!checkAdminKey(env, request)) {
    return new Response("unauthorized", { status: 401 });
  }
  const bytes = await request.arrayBuffer();
  if (bytes.byteLength === 0) {
    return new Response("empty body", { status: 400 });
  }
  const contentType = request.headers.get("Content-Type") || "application/octet-stream";
  await env.DB.prepare(
    "INSERT INTO assets (name, data, content_type, updated_at) VALUES (?, ?, ?, ?) " +
    "ON CONFLICT(name) DO UPDATE SET data = excluded.data, content_type = excluded.content_type, " +
    "updated_at = excluded.updated_at"
  ).bind(name, bytes, contentType, Date.now()).run();
  return Response.json({ ok: true, name, bytes: bytes.byteLength });
}

async function handleGetAsset(env, name, request) {
  const row = await env.DB.prepare("SELECT data, content_type FROM assets WHERE name = ?")
    .bind(name).first();
  if (!row) return new Response("not found", { status: 404 });
  const data = new Uint8Array(row.data);
  const baseHeaders = {
    "Content-Type": row.content_type,
    "Cache-Control": "public, max-age=86400",
    "Accept-Ranges": "bytes",
  };

  // LINE 的影片訊息播放器是標準 HTML5 video，一定會先送 Range 探測（哪怕只要 bytes=0-1）
  // 來決定能不能串流；伺服器只會回整包 200 的話，它就卡在轉圈圈等不到 206，永遠讀不到內容。
  const range = request && request.headers.get("Range");
  if (range) {
    const m = range.match(/bytes=(\d*)-(\d*)/);
    if (m) {
      const total = data.byteLength;
      const start = m[1] ? parseInt(m[1], 10) : 0;
      const end = m[2] ? parseInt(m[2], 10) : total - 1;
      const slice = data.subarray(start, Math.min(end, total - 1) + 1);
      return new Response(slice, {
        status: 206,
        headers: {
          ...baseHeaders,
          "Content-Range": `bytes ${start}-${start + slice.byteLength - 1}/${total}`,
          "Content-Length": String(slice.byteLength),
        },
      });
    }
  }
  return new Response(data, { headers: baseHeaders });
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

    if (url.pathname === "/form") {
      return handleFormPage(env, request, url);
    }

    if (url.pathname.startsWith("/api/customers")) {
      return handleCustomersApi(env, request, url);
    }

    if (url.pathname.startsWith("/api/concerts")) {
      return handleConcertsApi(env, request, url);
    }

    if (url.pathname === "/api/screenshot" && request.method === "POST") {
      return handleUploadScreenshot(env, request);
    }

    const imgMatch = url.pathname.match(/^\/img\/([0-9a-f-]+)$/);
    if (imgMatch && request.method === "GET") {
      return handleGetImage(env, imgMatch[1]);
    }

    const assetMatch = url.pathname.match(/^\/assets\/([\w.-]+)$/);
    if (assetMatch) {
      // LINE 抓 originalContentUrl 前可能先送 HEAD/Range 探測，跟 GET 一樣處理但丟掉 body
      if (request.method === "GET" || request.method === "HEAD") {
        const res = await handleGetAsset(env, assetMatch[1], request);
        return request.method === "HEAD" ? new Response(null, { status: res.status, headers: res.headers }) : res;
      }
      if (request.method === "PUT") return handleUploadAsset(env, request, assetMatch[1]);
    }

    return new Response("not found", { status: 404 });
  },
};
