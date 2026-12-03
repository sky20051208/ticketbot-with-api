"""遠大 TicketPlus **JS 點擊模式**（nodriver）：在真瀏覽器的購票頁（Order1）裡按按鈕，
送單完全交給官網自己的前端。開關是 `config.TP_JS_CLICK`。

跟 API 模式的差別
─────────────────
API 模式是我們自己用 curl_cffi 打 enqueue / reserve；這裡是**點官網的按鈕**，那兩支 API
由官網前端自己呼叫（headers / cookie / 連線指紋全是真瀏覽器）。**送出去的請求是同一組**，
所以「排隊 10 秒」「121 已售完或超過張數上限」兩種模式都一樣會遇到，點擊不會比較好搶。
點擊的代價是偵測比較慢：官網刷票況的請求吃 CloudFront 快取（TTL ~1.5s，API 模式靠打亂 id
順序繞過，見 catalog._fresh_params），加上 refresh 本身固定等 500ms 才更新畫面。

購票頁結構（2026-12-02 讀官網 bundle `chunk-9fc6d3a4`）
──────────────────────────────────────────────────────
- 路由 `/order/<加密 eventId>/<加密 sessionId>`，**要登入**（沒登入會被導回活動頁 + 登入框）
- 三種選票元件，由 `session.ticketArea` / `session.groupBy` 決定：
    NonSeat   無劃位：每個票種一列，名稱在第一欄
    SeatArea  有劃位：`.seats-area` 底下每個票區一個 `.v-expansion-panel`，標題是票區名稱，
              **點開才 render 裡面的票種列**；選了某區後其他區會變 `is-disabled`（一單只能一區）
    GroupSeat 分組：外層 `.price-group` 每個價位一個面板，裡面再包一層 `.seats-area`
- 開賣中且有剩才會出現 `.count-button`（裡面兩顆 button：[0]=減、[1]=加），否則是文字
  （「尚未開賣」「已售完」…）。加號 click → 官方 `addCount(r)`，一次加 `unit` 張
- 下一步 `.nextBtn` → `beforeNext` → `enquene()`。有序號欄位（`.exclusive-code`）沒填會被擋
- `enquene()` 自己處理 137 + waitSecond（setTimeout 重排）和 localCheck，排到就
  `nextStep` 打 reserve，拿到 orderId 就 `$router.push` 到 `/confirm` 或 `/confirmSeat`
- 失敗走 `errorHandler` 跳 `.v-dialog--active` 對話框（121 = 「購票失敗：已售完或本活動有
  限制購票總張數」，按鈕會 `location.reload()`）
- 右下 `.float-btn` = 官方「重新整理票況」（`isRefresh=true` → 子元件 `productInit(true)`）；
  排隊中（isPending）會被藏起來
"""
import asyncio
import json
import random
import time

import config
from tixcraftapi import alerts
from timeWatcher import TimeWatcher
from ticketplus_api import parsing
from ticketplus_api import browser_session as tp_browser

CLEAR_COOLDOWN = 5.0       # 失敗後等多久再試（跟 API 模式清票同節奏）
REFRESH_GAP = 0.3          # 開賣後頭 BURST_WINDOW 秒：兩次「重新整理票況」至少隔多久（官方 refresh 本身就要 ~0.5s + RTT）
BURST_WINDOW = 60.0
SUBMIT_FAIL_COOLDOWN = 20.0   # 送單被打回（121）的票種，這麼久內不再挑它（有別區有剩就先上別區）
PICK_FAIL_COOLDOWN = 3.0      # 資料說有剩、畫面卻按不了加號的票種，短暫跳過        # 過了這段就改成 CLEAR_COOLDOWN 一輪 —— 清票期跟 API 模式一樣 5s，別對官網狂刷
STEP_GAP = 0.08            # 點完一下等 Vue 更新畫面
SUBMIT_TIMEOUT = 180.0     # 按下一步後最多等多久（官方排隊 10s 一輪，熱門場可能排好幾輪）
CDP_TIMEOUT = 5.0

# ── 頁面裡跑的 JS ──────────────────────────────────────────────────────────────
# 一次只做「一步」就回報狀態，由 Python 決定要不要等一下再呼叫：展開面板後內容是 lazy render，
# 加號點了 Vue 也要一拍才更新數字。這樣每一步都看得到、卡在哪一步 log 一清二楚。
_PICK_JS = r"""
((targets, amount, areaNames, productNames) => {
  const norm = s => (s || '').replace(/\s+/g, '');
  // 名稱一律「最長前綴」比對：同一區常有「全票」跟「全票+加購福利」兩個票種，用 includes / startsWith
  // 要買「全票」會先撞到「全票+加購福利」那列（買錯票種）。這列的名字 = 開頭對得上的最長那個名字
  const nameOf = (text, names) => { const t = norm(text); let best = null;
    for (const n of names) { const k = norm(n); if (t.startsWith(k) && (!best || k.length > norm(best).length)) best = n; }
    return best; };
  const vis = el => !!el && el.getClientRects().length > 0;
  const dlg = [...document.querySelectorAll('.v-dialog--active')].find(vis);
  if (dlg) return {state: 'dialog', text: norm(dlg.innerText).slice(0, 160)};
  if (!document.querySelector('.nextBtn')) return {state: 'loading'};
  // 票種列表 / 刷票況中會有轉圈（浮動鈕自己的轉圈不算）—— 這時候畫面上沒有加號不代表沒票
  const busy = [...document.querySelectorAll('.v-progress-circular')].some(el => vis(el) && !el.closest('.float-btn'));
  if (busy) return {state: 'loading'};

  const header = p => p.querySelector(':scope > .v-expansion-panel-header');
  const isOpen = p => p.classList.contains('v-expansion-panel--active');
  const areaPanels = [...document.querySelectorAll('.seats-area > .v-expansion-panel')];

  for (const t of targets) {
    let scope = document;
    if (t.area) {
      // 標題文字是「票區名稱 + 剩餘 N + NT.價格」，用開頭比對，避免「A區」誤中「AA區」
      const panel = areaPanels.find(p => header(p) && nameOf(header(p).innerText, areaNames) === t.area);
      if (!panel) continue;                                  // 這區畫面上沒有（藏起來 / 名稱對不上）
      if (panel.classList.contains('is-disabled')) continue;  // 已選了別區，這區不能選
      const group = panel.parentElement.closest('.price-group > .v-expansion-panel');
      if (group && !isOpen(group)) { header(group).click(); return {state: 'expanding', label: t.label}; }
      if (!isOpen(panel)) { header(panel).click(); return {state: 'expanding', label: t.label}; }
      scope = panel.querySelector('.v-expansion-panel-content');
      if (!scope) return {state: 'expanding', label: t.label};
    }
    for (const cb of scope.querySelectorAll('.count-button')) {
      const row = cb.closest('.row');
      if (!row || nameOf(row.innerText, productNames) !== t.product) continue;
      const btns = cb.querySelectorAll('button');
      const count = parseInt(norm(cb.innerText).replace(/[^0-9]/g, '') || '0', 10);
      if (count >= amount) return {state: 'ready', label: t.label, count};
      const plus = btns[btns.length - 1];
      if (!plus || plus.disabled) {
        if (count > 0) return {state: 'ready', label: t.label, count, partial: true};
        break;                                               // 這個票種加不了（沒開賣 / 沒剩），換下一個
      }
      plus.click();
      return {state: 'clicked', label: t.label, count};
    }
  }
  return {state: 'none'};
})
"""

# 全場「現在買得到」的票種：讀官網選票元件（SeatArea / GroupSeat / NonSeat，特徵是有 tickets
# 陣列 + addCount 方法）的資料，條件照抄它模板裡加號的 disabled 判斷。回 [{pid, pos, remain}]，
# pos = 頁面上由上到下的位置（有劃位 = 票區順序 × 1000 + 票種順序）。
_SCAN_JS = r"""
(() => {
  const vis = el => !!el && el.getClientRects().length > 0;
  if ([...document.querySelectorAll('.v-dialog--active')].some(vis)) return {state: 'dialog'};
  const root = document.querySelector('#app') && document.querySelector('#app').__vue__;
  let comp = null;
  (function walk(vm) {
    if (comp) return;
    if (Array.isArray(vm.tickets) && typeof vm.addCount === 'function') { comp = vm; return; }
    for (const c of vm.$children || []) walk(c);
  })(root || {$children: []});
  if (!comp || comp.loadingData) return {state: 'loading'};
  const areas = (comp.seatAreas || []).filter(a => !a.hidden);
  const areaPos = {}; areas.forEach((a, i) => { areaPos[a.ticketAreaId] = {i, a}; });
  const out = [];
  comp.tickets.forEach((t, j) => {
    if (t.hidden || t.status !== 'onsale') return;
    if (t.productLimit && (!t.remain || t.remain - (t.unit || 1) < 0)) return;
    let pos = j;
    if (t.ticketAreaId && areas.length) {
      const hit = areaPos[t.ticketAreaId];
      if (!hit) return;
      const a = hit.a;
      if (a.status !== 'onsale' || (a.ticketAreaLimit && !(a.count > 0))) return;
      pos = hit.i * 1000 + j;
    }
    out.push({pid: t.productId, pos, remain: t.productLimit ? t.remain : null});
  });
  return {state: 'ok', avail: out};
})()
"""

# 畫面上有沒有任何票種的張數 > 0（count-button 中間那個數字）
_HAS_SELECTION_JS = r"""
(() => [...document.querySelectorAll('.count-button')]
         .some(cb => parseInt((cb.innerText || '').replace(/[^0-9]/g, '') || '0', 10) > 0))()
"""

_SERIAL_JS = r"""
((code) => {
  const box = document.querySelector('.exclusive-code input');
  if (!box) return 'none';
  if (box.value === code) return 'same';
  // Vue 的 v-model 聽 input 事件，直接改 value 不會進 model
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  setter.call(box, code);
  box.dispatchEvent(new Event('input', {bubbles: true}));
  return 'filled';
})
"""

_NEXT_JS = r"""
(() => {
  const btn = [...document.querySelectorAll('.nextBtn')].find(b => b.getClientRects().length > 0);
  if (!btn) return 'missing';
  if (btn.disabled) return 'disabled';
  btn.click();
  return 'clicked';
})()
"""

_REFRESH_JS = r"""
(() => {
  const b = document.querySelector('.float-btn');
  if (!b || !b.getClientRects().length) return 'missing';
  if (b.querySelector('.v-progress-circular')) return 'busy';   // 上一次還在刷
  b.click();
  return 'clicked';
})()
"""

_STATE_JS = r"""
(() => {
  const vis = el => !!el && el.getClientRects().length > 0;
  const dlg = [...document.querySelectorAll('.v-dialog--active')].find(vis);
  return {path: location.pathname,
          dialog: dlg ? dlg.innerText.replace(/\s+/g, ' ').trim().slice(0, 200) : '',
          overlay: !!document.querySelector('.v-overlay--active .v-progress-circular')};
})()
"""

# 購票頁就緒 = 有下一步鈕、而且票種列表載完（轉圈消失）。下一步鈕 3s 就出來，列表實測要到 ~8s
_READY_JS = r"""
(() => !!document.querySelector('.nextBtn') &&
       ![...document.querySelectorAll('.v-progress-circular')]
          .some(el => el.getClientRects().length > 0 && !el.closest('.float-btn')))()
"""

_CLOSE_DIALOG_JS = r"""
(() => {
  const vis = el => !!el && el.getClientRects().length > 0;
  const dlg = [...document.querySelectorAll('.v-dialog--active')].find(vis);
  if (!dlg) return 'none';
  const btns = [...dlg.querySelectorAll('button')].filter(vis);
  if (!btns.length) return 'nobutton';
  btns[btns.length - 1].click();          // 官方對話框的確認鈕在最後（「我知道了」/「確認」）
  return 'clicked';
})()
"""


async def _eval(tab, code: str):
    """evaluate + 超時，**一律走 JSON 字串**：nodriver 對物件 / falsy 值的回傳不可靠
    （物件會變成 CDP 的 key-value 陣列、false/0/'' 會變成原始 RemoteObject），
    所以頁面端先 JSON.stringify，這裡再 json.loads。"""
    try:
        raw = await asyncio.wait_for(
            tab.evaluate(f"JSON.stringify({code})", return_by_value=True), timeout=CDP_TIMEOUT)
    except asyncio.TimeoutError:
        print(f"[JS] ⚠ CDP evaluate 逾時 {CDP_TIMEOUT:.0f}s")
        return None
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _js_targets(plan: dict) -> list[dict]:
    """plan 的 (票區, 票種) → 頁面 JS 吃的 [{area, product, label}]（名稱直接取自官方目錄，
    跟畫面上的字一致）。"""
    return [{"area": (area or {}).get("name") or None,
             "product": str(product.get("name", "")),
             "pid": product.get("productId"),
             "label": parsing.target_label(area, product)}
            for area, product in plan["targets"]]


def _choose(avail: list[dict], strategy: str) -> dict:
    """從「現在有剩票」的候選裡挑一個。avail 已照 plan 志願順序排、每筆帶頁面位置 pos。
      隨機     → 有剩的裡面隨機一個（每輪重抽，不是開場洗一次牌）
      由上而下 → 頁面上最上面那個有剩的
      由下而上 → 頁面上最下面那個有剩的
      其他（關鍵字優先 / 嚴格清票）→ 照使用者排的志願，第一個有剩的"""
    if strategy == "隨機":
        return random.choice(avail)
    if strategy == "由上而下":
        return min(avail, key=lambda t: t["pos"])
    if strategy == "由下而上":
        return max(avail, key=lambda t: t["pos"])
    return avail[0]


class _Page:
    """瀏覽器 + 目前在用的分頁。CDP 卡死時會換成新分頁，所以後面每一步都要從這裡拿 tab。"""

    def __init__(self, browser, tab):
        self.browser, self.tab = browser, tab

    async def new_tab(self, url: str) -> bool:
        """舊分頁的 CDP 連線卡死時開一個新分頁接手（新分頁 = 新的 websocket）。"""
        print("[JS] ⚠ 分頁沒有回應（CDP 卡住），開新分頁接手")
        try:
            self.tab = await asyncio.wait_for(self.browser.get(url, new_tab=True), timeout=15)
            return True
        except Exception as e:
            print(f"[JS] ⚠ 開新分頁也失敗：{type(e).__name__}: {e}")
            return False


async def _goto_order(page: _Page, event_id: str, session_id: str,
                      login_wait: float = 600.0) -> bool:
    """開購票頁並等它 render（票種列表載完）。

    **不用 nodriver 的 `tab.get()`**：它等的是 CDP 的導航事件，連線卡住時永遠不回 ——
    2026-12-02 實測：頁面其實已經跳過去了，程式卻停在 tab.get 一動不動。改成在頁面裡
    `location.assign` 再自己輪詢（每一步都有 CDP_TIMEOUT），連續沒回應就換新分頁。

    被導回活動頁 = 沒登入（或官網前端換 token 失敗把人登出）→ 等使用者在視窗右上角登入，
    登入完自動重開購票頁，不直接放棄。"""
    url = tp_browser.order_url(event_id, session_id)
    deadline = time.monotonic() + login_wait
    while time.monotonic() < deadline:
        nav = await _eval(page.tab, f"(location.assign({json.dumps(url)}), 1)")
        if nav is None and not await page.new_tab(url):
            return False
        render_by = time.monotonic() + 25
        silent = 0
        while time.monotonic() < render_by:
            await asyncio.sleep(0.5)
            st = await _eval(page.tab, _STATE_JS)
            if st is None:
                silent += 1
                if silent >= 3:            # ~15s 沒回應 → 這個分頁的 CDP 死了
                    if not await page.new_tab(url):
                        return False
                    silent = 0
                continue
            silent = 0
            path = st.get("path") or ""
            if "/activity/" in path:
                break                      # 被踢回活動頁 → 下面等登入
            if path.startswith("/order/") and await _eval(page.tab, _READY_JS):
                return True
        else:
            print(f"[JS] ⚠ 購票頁 25s 內沒 render 出來，重開一次：{url}")
            continue

        print("[JS] ⚠ 購票頁被導回活動頁 —— 沒有登入（或官網換 token 失敗被登出）。"
              "請在視窗右上角登入，登入完會自動繼續")
        while time.monotonic() < deadline:
            await asyncio.sleep(2.0)
            if await _eval(page.tab, "document.cookie.split('; ').some(c => c.startsWith('user='))"):
                print("[JS] 偵測到已登入，重開購票頁")
                break
    print(f"[JS] ⚠ {login_wait:.0f}s 內沒等到可用的購票頁")
    return False


async def _pick(tab, targets: list[dict], amount: int, timeout: float = 4.0,
                names: tuple[list[str], list[str]] = ([], [])) -> dict:
    """依志願順序展開票區、按加號到 amount 張。回最後一次頁面回報的狀態。
    names = (全場票區名, 全場票種名)，給頁面做「最長前綴」比對用（見 _PICK_JS 的 nameOf）。"""
    area_names = sorted({n for n in names[0] if n} | {t["area"] for t in targets if t["area"]})
    product_names = sorted(set(names[1]) | {t["product"] for t in targets})
    code = (f"({_PICK_JS})({json.dumps(targets, ensure_ascii=False)}, {int(amount)}, "
            f"{json.dumps(area_names, ensure_ascii=False)}, {json.dumps(product_names, ensure_ascii=False)})")
    deadline = time.monotonic() + timeout
    last = {"state": "loading"}
    while time.monotonic() < deadline:
        last = await _eval(tab, code) or {"state": "loading"}
        if last["state"] in ("ready", "none", "dialog"):
            return last
        await asyncio.sleep(STEP_GAP if last["state"] == "clicked" else 0.15)
    return last


async def _wait_result(tab, started: float) -> dict:
    """按下一步之後：等跳結帳頁（成功）或對話框（失敗）。官方自己排隊，這裡只看結果。"""
    deadline = time.monotonic() + SUBMIT_TIMEOUT
    noted_queue = False
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        st = await _eval(tab, _STATE_JS) or {}
        path = st.get("path") or ""
        if "/confirm" in path:
            return {"ok": True, "path": path, "spent": time.monotonic() - started}
        if st.get("dialog"):
            return {"ok": False, "dialog": st["dialog"], "spent": time.monotonic() - started}
        if not noted_queue and time.monotonic() - started > 2:
            noted_queue = True
            print("[JS] ⏳ 官網排隊中（官方要求的 10s 由前端自己等，這裡只等結果）")
    return {"ok": False, "dialog": f"按下一步後 {SUBMIT_TIMEOUT:.0f}s 沒有結果", "spent": SUBMIT_TIMEOUT}


async def _wait_open() -> None:
    """定時啟動：倒數到開賣（+GRAB_DELAY_AFTER_OPEN）。倒數期間頁面就開著不動。"""
    if not config.ENABLE_TIME_WATCHER:
        print("[TIMER] 定時啟動已關閉，直接開搶")
        return
    watcher = TimeWatcher(config.TARGET_START_TIME, config.TIME_WATCH_URL, lead_seconds=0.0)
    print(f"[TIMER] 目標時間: {config.TARGET_START_TIME}（JS 點擊模式，準點開始刷票況）")
    await watcher.wait_for_open_async()
    delay = float(getattr(config, "GRAB_DELAY_AFTER_OPEN", 0.0) or 0.0)
    if delay > 0:
        print(f"[TIMER] 開賣後刻意延遲 {delay:.1f}s（GRAB_DELAY_AFTER_OPEN）")
        await asyncio.sleep(delay)


async def run(browser, tab, event_id: str, plan: dict) -> dict:
    """JS 點擊主迴圈。回 {"ok": True, "path", "label"} 或 {"ok": False, "error"}。
    沒有總時間上限（跟 API 模式清票一致），跑到搶到 / 使用者 STOP。
    成功時 outcome["tab"] 是當下在用的分頁（中途可能換過新分頁），finish() 要用它截圖。"""
    page = _Page(browser, tab)
    session_id = plan["session_id"]
    amount = int(plan["amount"])
    targets = _js_targets(plan)
    # 每一輪：先掃全場「現在有剩票」的票種（只留 plan 允許的 —— 排除詞 / 嚴格清票已經篩過），
    # 再依策略挑一個。原本是「照順序找第一個加號能按的」，只要頁面一直顯示某區有票（實際送出
    # 卻一直 121），就整場死盯那一區（2026-12 使用者回報：黃3H區連送 25 輪）。
    strategy = str(config.AREA_AUTO_SELECT_MODE or "").strip()
    if not plan.get("balanced"):
        strategy = "志願"            # 嚴格清票：照關鍵字順序，不套位置策略
    cooling: dict[str, float] = {}   # pid → 冷卻到何時（剛送單失敗的先讓給別區）
    # 全場所有票區 / 票種名（含被排除的）—— 頁面比對名稱時要知道「還有哪些更長的名字」才不會認錯列
    all_names = (plan.get("all_area_names") or [t["area"] for t in targets if t["area"]],
                 plan.get("all_product_names") or [t["product"] for t in targets])
    print(f"[JS] 點擊模式：{len(targets)} 個志願，{amount} 張，挑法「{strategy}」；送單交給官網前端")

    if not await _goto_order(page, event_id, session_id):
        return {"ok": False, "error": "購票頁打不開（沒登入？）"}
    print("[JS] 購票頁已就緒，等開賣")
    await _wait_open()
    opened = time.monotonic()

    attempt = 0
    last_refresh = 0.0
    chosen = None
    while True:
        attempt += 1
        # 1. 刷票況直到有志願可以按（第一輪也刷：倒數期間畫面上是開賣前的舊狀態）
        while True:
            gap = REFRESH_GAP if time.monotonic() - opened < BURST_WINDOW else CLEAR_COOLDOWN
            if time.monotonic() - last_refresh >= gap:
                r = await _eval(page.tab, _REFRESH_JS)
                if r == "clicked":
                    last_refresh = time.monotonic()
                elif r == "missing":
                    # 浮動鈕不在（頁面剛 reload / 被別的狀態蓋住）→ 整頁重開最保險
                    await _goto_order(page, event_id, session_id)
                    last_refresh = time.monotonic()
            scan = await _eval(page.tab, _SCAN_JS) or {"state": "loading"}
            if scan.get("state") == "ok":
                now = time.monotonic()
                by_pid = {a["pid"]: a for a in scan["avail"]}
                avail = [dict(t, pos=by_pid[t["pid"]]["pos"], remain=by_pid[t["pid"]]["remain"])
                         for t in targets
                         if t["pid"] in by_pid and cooling.get(t["pid"], 0) <= now]
                if not avail:
                    await asyncio.sleep(0.1)
                    continue
                chosen = _choose(avail, strategy)
                left = "" if chosen["remain"] is None else f"，剩 {chosen['remain']}"
                print(f"[JS] 第 {attempt} 輪：{len(avail)} 個票種有剩，{strategy}挑中 {chosen['label']}{left}")
                # 同一輪只點這一個：選票要好幾步（展開面板 → 按加號），中途換目標會選到一半跑掉
                picked = await _pick(page.tab, [chosen], amount, timeout=3.0, names=all_names)
                if picked["state"] not in ("ready", "dialog"):
                    # 資料說有、畫面卻按不了（剛好被買走 / 頁面還沒跟上）→ 短冷卻換別的
                    cooling[chosen["pid"]] = time.monotonic() + PICK_FAIL_COOLDOWN
                    # 加號按到一半失敗時畫面上可能已經有張數 —— 不歸零就換別區，無劃位活動會
                    # 兩個票種一起送出去（多買）。有殘留就整頁重載，最保險
                    if await _eval(page.tab, _HAS_SELECTION_JS):
                        print("[JS] 畫面上有選到一半的張數，重載購票頁歸零再挑")
                        await _goto_order(page, event_id, session_id)
                        last_refresh = time.monotonic()
                    continue
            else:
                picked = {"state": scan.get("state", "loading")}
            if picked["state"] == "dialog":
                print(f"[JS] 對話框：{picked.get('text')}")
                await _eval(page.tab, _CLOSE_DIALOG_JS)
                await asyncio.sleep(1.0)
                continue
            if picked["state"] == "ready":
                break
            await asyncio.sleep(0.1)

        label = picked.get("label")
        note = f"（只加到 {picked.get('count')} 張，上限或剩餘不足）" if picked.get("partial") else ""
        print(f"[JS] 選好 {label} × {picked.get('count')} 張{note} — 開賣後 "
              f"{time.monotonic() - opened:.2f}s（第 {attempt} 輪）")

        # 2. 序號
        if config.PRESALE_CODE:
            s = await _eval(page.tab, f"({_SERIAL_JS})({json.dumps(str(config.PRESALE_CODE))})")
            if s == "filled":
                print("[JS] 已填專屬代碼（PRESALE_CODE）")

        # 3. 下一步
        clicked = await _eval(page.tab, _NEXT_JS)
        if clicked != "clicked":
            print(f"[JS] 下一步按不下去（{clicked}），重載購票頁歸零再來")
            # 畫面上已選的張數不清掉，下一輪挑到別的票種就會兩種一起送（無劃位活動）
            await _goto_order(page, event_id, session_id)
            last_refresh = time.monotonic()
            continue
        print("[JS] 已按下一步，官網送單中…")
        result = await _wait_result(page.tab, time.monotonic())
        if result["ok"]:
            return {"ok": True, "path": result["path"], "label": label,
                    "total_s": time.monotonic() - opened, "tab": page.tab}

        # 4. 失敗：讀出原因、關對話框（121 那顆會 reload 頁面）、冷卻後清票
        print(f"[JS] 沒搶到（{result['spent']:.1f}s）：{result.get('dialog')}")
        # 這個票種剛被打回（121 = 已售完或達張數上限）→ 冷卻一段時間，讓其他有剩的票區先上
        if chosen is not None:
            cooling[chosen["pid"]] = time.monotonic() + SUBMIT_FAIL_COOLDOWN
            print(f"[JS] {chosen['label']} 冷卻 {SUBMIT_FAIL_COOLDOWN:.0f}s，先挑別區")
        await _eval(page.tab, _CLOSE_DIALOG_JS)
        await asyncio.sleep(CLEAR_COOLDOWN)
        if not await _goto_order(page, event_id, session_id):
            return {"ok": False, "error": "購票頁打不開（登入掉了？）"}
        last_refresh = 0.0


async def finish(tab, plan: dict, outcome: dict, event_id: str) -> None:
    """搶到之後：音效、印摘要、LINE 推播 + 截圖（頁面已經在官方結帳頁，不用再跳）。"""
    from LineBot import line_push
    alerts.play_checkout()
    print(f"[SUCCESS] 🎉 搶到 {outcome.get('label')}（JS 點擊模式）")
    print(f"[SUCCESS] 開賣 → 到結帳頁共 {outcome.get('total_s', 0):.1f}s")
    print(f"[SUCCESS] 結帳頁: {tp_browser.BASE}{outcome.get('path')}")
    if config.ENABLE_LINE_NOTIFY and config.LINE_USER_ID:
        line_push.notify_grabbed(config.LINE_USER_ID, slug=event_id,
                                 amount=str(plan["amount"]), fee=config.TICKET_FEE,
                                 platform="TICKETPLUS")
        await tp_browser.wait_checkout_ready(tab)
        await line_push.notify_checkout_from_tab(config.LINE_USER_ID, tab)
