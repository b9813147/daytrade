# daytrade：現股當沖自動交易系統

（資料夾名稱沿用最早的期貨版，現在交易的是**股票現股當沖**。）用 Shioaji 模擬行情驗證策略，委託一律在本機模擬撮合，不送到 Shioaji；手機用 Vue PWA 看狀態、按緊急停止。

- 監控清單直接填股票代號（例如 `"2330"`），一律整張（1000 股）本機模擬委託。
- 可多可空：空單是現股當沖「先賣後買」，帳戶要有當沖資格；券商標示不可先賣的股票會自動跳過（`trading.allow_short` 可關閉做空）。
- 帳上原本的庫存（長期持有、其他程式買的）不會被動到：每天第一次啟動時記下庫存當基準，系統只管理今天自己當沖的部分。

> `run` 固定使用本機模擬委託：行情由 Shioaji 模擬環境提供；下單、刪單、改價、查單、持倉與交易額度都在本機處理，不呼叫 Shioaji 委託 API。`SHIOAJI_SIMULATION` 和 `live_orders_enabled` 不會切換成正式下單。模擬資料存放在 `data/local-simulation.db`，首次啟動會複製原資料庫的監控清單與風控／策略設定；委託、成交與持倉和舊 `data/trader.db` 分開。若要完全離線，可用 `replay --demo` 或 `replay --ticks`。

## 快速開始

```bash
cd daytrade
cp .env.example .env                                 # 填 Shioaji 金鑰、Telegram、DASHBOARD_TOKEN
cp config/settings.example.yaml config/settings.yaml # 監控清單、風控參數
# config/holidays.csv 請依證交所公告填入今年的平日休市日

cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q

cd ../frontend && npm install && npm run build       # 建置手機前端（後端會直接提供）
cd ../backend
```

不用任何帳號就能先看整套流程（假資料重播一整天，結束後打開前端）：

```bash
DASHBOARD_TOKEN=demo python -m app replay --demo --serve
# 瀏覽器開 http://127.0.0.1:8100 ，登入碼 demo
```

## 指令

所有指令都在 `backend/` 下執行：`python -m app <指令>`

| 指令 | 用途 |
| --- | --- |
| `check` | 登入券商，檢查股票（可否當沖／先賣）、庫存、交易額度、流量、憑證、休市日（先跑這個） |
| `run` | Shioaji 模擬行情 + 本機模擬委託 + API 與前端，同一時間只能開一個 |
| `replay --ticks data/ticks/2027-01-05.csv` | 用錄下來的 tick 重播一整天（`run` 會錄到 `data/ticks/`） |
| `replay --demo [--serve]` | 用假資料重播；`--serve` 結束後開前端看結果 |
| `demo-ticks` | 產生一天的假 tick 檔 |
| `fetch-kbars --code 2330 --start 2026-01-01 --end 2026-12-31` | 下載 1 分 K 給回測用（網頁「績效 → 回測」也可以） |
| `backtest --bars data/bars/xxx.csv --split 2026-09-30` | 回測；`--split` 之前調參、之後只驗證 |
| `totp-setup` | 產生二次驗證金鑰（修改風控、重新啟用策略、解除只出不進需要） |

## 架構

```
daytrade/
├── backend/
│   ├── app/
│   │   ├── broker/        # Broker 介面、Shioaji 行情、本機模擬撮合、限速器
│   │   ├── market/        # 訂閱後的 tick → 1 分 K、VWAP、報價中斷偵測、tick 錄製
│   │   ├── strategy/      # 策略介面、ORB+VWAP、漏斗（監控→接近→訊號→持倉）
│   │   ├── risk/          # 風控規則表、全域狀態（正常／只出不進／平倉／停止）
│   │   ├── execution/     # 委託狀態機、逾時查詢、改價、分段強制平倉
│   │   ├── position/      # 持倉簿、成本計算、與券商對帳、接管外部部位
│   │   ├── scheduler/     # 交易日曆、每日時間軸
│   │   ├── notify/        # Telegram 通知，緊急通知重送到確認為止
│   │   ├── api/           # FastAPI REST + WebSocket、登入與二次驗證
│   │   ├── db/            # SQLite（signals → orders → fills → trades 串得起來）
│   │   ├── trader.py      # 主程式：把上面全部串起來
│   │   └── replay.py      # 重播一整天
│   ├── backtest/          # 回測引擎，跟實盤共用 strategy/ 與 risk/
│   └── tests/
├── frontend/              # Vue 3 + Vite PWA：總覽、策略、個股、交易、績效（含回測）、設定
├── config/                # settings.example.yaml、holidays.csv
├── Dockerfile / docker-compose.yml
└── .env.example
```

## 每日流程（config/settings.yaml 的 schedule）

| 時間 | 動作 |
| --- | --- |
| 07:30 | 啟動檢查：登入、股票資料、交易額度；記下開盤前庫存當基準 |
| 08:30 | 訂閱股票報價 |
| 08:30–09:05 | 只觀察（試撮不算），不開倉 |
| 09:05–13:00 | 正常交易 |
| 13:00 | 只出不進，刪除未成交進場單 |
| 13:15 / 13:18 / 13:21 | 強制平倉：對手價 → 再靠 2 檔 → 市價（13:25 起是收盤集合競價，要在這之前平完） |
| 13:35 | 與本機模擬持倉對帳，當沖部位沒平完就緊急通知 |
| 13:45 | 盤後結算、Telegram 摘要、備份資料庫 |

中途啟動也沒問題：系統會補做啟動檢查與訂閱；盤中重啟會依本機模擬持倉接續處理，今天已實現的損益與進場次數會從資料庫接回來，單日虧損上限不會被重啟洗掉。

## 已經驗證的情境（tests/）

- 委託狀態機、跳動單位、交易日曆、時段切換、K 棒與 VWAP
- 風控規則表每一條、盤中參數只能更保守、當天停止後重啟仍停止
- 重播一整天：結束時持倉歸零、有盤後報表
- 手動或其他程式（例如 stocksell）的買賣 → 視為庫存變動，不接管；手動平掉系統的部位 → 系統跟著結案
- 開盤前帳上有庫存 → 照常交易、不動庫存；盤中重啟 → 接管今天的當沖部位
- 不可當沖、只能先買的股票 → 擋下不該做的方向
- 券商拒單不重送（只有收盤前強制平倉時會再試一次，仍被拒就發緊急通知）；委託沒回報先查詢、不重送
- 緊急停止、單日虧損上限、報價中斷
- 成本：手續費買賣都收（最低 20 元、可打折）、證交稅只有賣出收（當沖 0.15%）
- 回測：下一根開盤成交、停利、13:15 強制出場、成本扣除、訓練／驗證切分
- API：登入、二次驗證、危險操作要再確認

## 還沒驗證、上線前要做的事

1. **Shioaji 行情連線**：程式依 shioaji 1.8 的 API 撰寫，回呼欄位用防禦式讀取；需確認你的 API Key 有行情／資料權限。`run` 只用模擬行情，不送 Shioaji 委託。
2. **當沖資格與費率**：確認帳戶已簽現股當沖（做空需要）；`costs.fee_discount` 改成你跟永豐談的手續費折扣。
3. **資金**：高價股一張金額很大，`capital_twd`、券商交易額度要跟監控清單搭配；額度不夠的進場會被風控擋下。
4. `config/holidays.csv` 填入當年休市日。
5. 手機連線：API 預設只綁 127.0.0.1。請用 Tailscale 之類的 VPN 連回家中主機，不要直接對外開放。
6. 外部監控：用另一台機器或免費監控服務每分鐘打 `GET /api/health`（不用登入），`ok` 為 false 或連不上就通知你，主機整台當掉時才有人提醒。
