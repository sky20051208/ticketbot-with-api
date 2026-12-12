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
