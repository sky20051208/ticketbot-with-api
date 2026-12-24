-- D1 schema，部署後跑一次：
--   wrangler d1 execute linebot-ticket-db --remote --file=schema.sql

CREATE TABLE IF NOT EXISTS customers (
  user_id TEXT PRIMARY KEY,
  name    TEXT NOT NULL,
  concert TEXT,
  form    TEXT,  -- 客人 LINE 填的表單 JSON（含帳密），GUI 選客人時帶入卡片、「建立 Profile」分頁顯示帳密
  profiles TEXT  -- 建立 Profile 完成標記 {平台: {by: 電腦名, at: ms}}，共用這份 D1 的人都看得到
);
--   wrangler d1 execute linebot-ticket-db --remote --command="ALTER TABLE customers ADD COLUMN profiles TEXT"
-- 舊資料庫補欄位（已有 form 欄會報 duplicate column，忽略即可）：
--   wrangler d1 execute linebot-ticket-db --remote --command="ALTER TABLE customers ADD COLUMN form TEXT"

-- 客人在「搶票」流程問到哪一步（name / concert），取代本機版用記憶體字典的做法，
-- 因為 Workers 無狀態、不能跨請求保留記憶體。
CREATE TABLE IF NOT EXISTS pending (
  user_id TEXT PRIMARY KEY,
  stage   TEXT NOT NULL,
  name    TEXT
);

-- 結帳頁截圖暫存（LINE 圖片訊息要求公開 HTTPS 網址，本機 Python 沒有，借這裡當圖床）。
CREATE TABLE IF NOT EXISTS screenshots (
  id         TEXT PRIMARY KEY,
  data       BLOB NOT NULL,
  created_at INTEGER NOT NULL
);

-- 一位客人可以有多筆搶票訂單（同時登記寬宏跟拓元）。customers.form 永遠 = 最新一筆（舊版相容）。
-- 舊資料搬移（部署新版時跑一次，重跑安全）：
--   INSERT INTO orders (user_id, form, created_at)
--     SELECT user_id, form, strftime('%s','now') * 1000 FROM customers
--     WHERE form IS NOT NULL AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id = customers.user_id);
CREATE TABLE IF NOT EXISTS orders (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    TEXT NOT NULL,
  form       TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders (user_id);

-- 常駐素材（教學影片/縮圖之類），跟 screenshots 不一樣的地方是沒有 TTL、用固定 name 當 key。
-- 一次性上傳（本機跑，見 LineBot/upload_asset.py）：
--   python -m LineBot.upload_asset <name> <檔案路徑>
CREATE TABLE IF NOT EXISTS assets (
  name         TEXT PRIMARY KEY,
  data         BLOB NOT NULL,
  content_type TEXT NOT NULL,
  updated_at   INTEGER NOT NULL
);

-- 演唱會清單（你自己維護，見 webgui topbar「場次管理」）：客人填表單時改成從這裡下拉選，
-- 不再自己貼網址。新到舊排序，當前場次清單的「當前」就是這張表的全部內容。
CREATE TABLE IF NOT EXISTS concerts (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL,
  url        TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
