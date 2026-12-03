/**
 * 開賣看板 — 自己人用，Cloudflare Workers。跟客人的 LineBotWorker 完全分開。
 *
 * 資料流：本機 `python -m scanner.publish`（排程每 30 分鐘）掃四平台 → POST 上來存 KV →
 * 手機開看板頁讀出來。**掃描不在這裡做**：拓元開賣時間要真瀏覽器過 eps 挑戰，Workers 跑不了。
 *
 * 路由：
 *   GET  /             看板頁（HTML 本身不含資料，誰都拿得到沒關係）
 *   GET  /api/board    最新一份掃描結果，要 VIEW_KEY（?k= 或 X-View-Key）
 *   POST /api/board    上傳掃描結果，要 UPLOAD_KEY（X-Upload-Key）—— 只有本機知道
 *
 * 兩把鑰匙分開：VIEW_KEY 會分享給自己人（看板網址 /?k=...），被轉出去頂多被看；
 * UPLOAD_KEY 只在本機 config.py，外流才會被塞假資料。
 *
 * 部署（一次性，在 ScannerWorker/ 底下）：
 *   npm install
 *   npx wrangler login
 *   npx wrangler kv namespace create BOARD      → 印出的 id 貼進 wrangler.toml
 *   npx wrangler secret put UPLOAD_KEY          → 貼 config.py 的 SCANNER_UPLOAD_KEY
 *   npx wrangler secret put VIEW_KEY            → 貼 config.py 的 SCANNER_VIEW_KEY
 *   npx wrangler deploy                         → 印出的網址填進 config.py 的 SCANNER_WORKER_URL
 * 根目錄的 scanner_worker_setup.bat 把上面整串包好了。
 *
 * 本機測試：.dev.vars 寫 UPLOAD_KEY=... / VIEW_KEY=...，`npx wrangler dev`，
 * 再 `python -m scanner.publish --url http://127.0.0.1:8787`。
 */
import BOARD_HTML from "./board.html";

const MAX_BODY = 5 * 1024 * 1024;   // 實際約 200KB，留餘裕；KV 單值上限 25MB

function keyOk(expected, given) {
  if (!expected || !given || expected.length !== given.length) return false;
  let diff = 0;                       // 定時比較，不讓逐字回應時間洩漏鑰匙
  for (let i = 0; i < expected.length; i++) diff |= expected.charCodeAt(i) ^ given.charCodeAt(i);
  return diff === 0;
}

async function getBoard(env, request, url) {
  const given = url.searchParams.get("k") || request.headers.get("X-View-Key") || "";
  if (!keyOk(env.VIEW_KEY, given)) return new Response("unauthorized", { status: 401 });
  const data = await env.BOARD.get("latest");
  if (!data) return new Response("no data yet", { status: 404 });
  return new Response(data, {
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });
}

async function putBoard(env, request) {
  if (!keyOk(env.UPLOAD_KEY, request.headers.get("X-Upload-Key") || "")) {
    return new Response("unauthorized", { status: 401 });
  }
  const text = await request.text();
  if (!text || text.length > MAX_BODY) return new Response("bad size", { status: 400 });
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch {
    return new Response("bad json", { status: 400 });
  }
  if (!parsed.generated_at || !Array.isArray(parsed.upcoming)) {
    return new Response("unexpected shape", { status: 400 });
  }
  parsed.uploaded_at = new Date().toISOString();
  await env.BOARD.put("latest", JSON.stringify(parsed));
  return Response.json({ ok: true });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === "/" && request.method === "GET") {
      return new Response(BOARD_HTML, {
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-cache" },
      });
    }
    if (url.pathname === "/api/board") {
      if (request.method === "GET") return getBoard(env, request, url);
      if (request.method === "POST") return putBoard(env, request);
    }
    return new Response("not found", { status: 404 });
  },
};
