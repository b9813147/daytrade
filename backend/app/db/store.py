"""SQLite 資料存取。所有時間欄位都是台北時間（ISO 字串）。

signals → orders → fills 用 ID 串起來，任何一筆交易都能從訊號追到成交與成本。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
    code TEXT PRIMARY KEY, name TEXT, underlying TEXT, multiplier INTEGER,
    reference REAL, limit_up REAL, limit_down REAL, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS watchlist (
    trade_date TEXT, code TEXT, reason TEXT, PRIMARY KEY (trade_date, code)
);
CREATE TABLE IF NOT EXISTS bars_1m (
    code TEXT, start TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER, amount REAL,
    PRIMARY KEY (code, start)
);
CREATE TABLE IF NOT EXISTS signals (
    id TEXT PRIMARY KEY, ts TEXT, trade_date TEXT, strategy TEXT, code TEXT, side TEXT,
    price REAL, stop REAL, target REAL, reason TEXT, indicators TEXT,
    risk_ok INTEGER, risk_reason TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    local_id TEXT PRIMARY KEY, broker_id TEXT, trade_date TEXT, signal_id TEXT, code TEXT,
    action TEXT, qty INTEGER, price REAL, price_type TEXT, purpose TEXT, status TEXT,
    filled_qty INTEGER, avg_fill_price REAL, note TEXT, created_at TEXT, updated_at TEXT,
    history TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, trade_date TEXT, code TEXT, action TEXT,
    qty INTEGER, price REAL, ts TEXT, fee REAL, tax REAL, external INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, trade_date TEXT, code TEXT, side TEXT, qty INTEGER,
    entry_price REAL, exit_price REAL, entry_ts TEXT, exit_ts TEXT, gross REAL, costs REAL,
    net REAL, strategy TEXT, signal_id TEXT, exit_reason TEXT
);
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, code TEXT, side TEXT, qty INTEGER,
    avg_price REAL, unrealized REAL, source TEXT
);
CREATE TABLE IF NOT EXISTS risk_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, trade_date TEXT, rule TEXT, value TEXT,
    action TEXT
);
CREATE TABLE IF NOT EXISTS daily_pnl (
    trade_date TEXT PRIMARY KEY, realized REAL, costs REAL, trades INTEGER, wins INTEGER,
    win_rate REAL, max_drawdown REAL, note TEXT
);
CREATE TABLE IF NOT EXISTS system_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, module TEXT, message TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS settings_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, old_value TEXT, new_value TEXT, ts TEXT
);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT, trade_date TEXT, code TEXT, name TEXT, kind TEXT, side TEXT,
    qty INTEGER, multiplier INTEGER, entry_ts TEXT, entry_price REAL, reason TEXT, note TEXT, stop REAL,
    exit_ts TEXT, exit_price REAL, exit_reason TEXT, gross REAL, costs REAL, net REAL
);
CREATE INDEX IF NOT EXISTS idx_orders_date ON orders(trade_date);
CREATE INDEX IF NOT EXISTS idx_fills_date ON fills(trade_date);
CREATE INDEX IF NOT EXISTS idx_signals_date ON signals(trade_date);
CREATE INDEX IF NOT EXISTS idx_trades_date ON trades(trade_date);
"""


def _iso(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(bars_1m)")}
        if "amount" not in columns:
            self._conn.execute("ALTER TABLE bars_1m ADD COLUMN amount REAL")

    # ---- 共用 ----
    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, [_iso(p) for p in params])

    def _rows(self, sql: str, params: Iterable[Any] = ()) -> List[Dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(sql, [_iso(p) for p in params])
            return [dict(r) for r in cur.fetchall()]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def backup(self, dest_dir: Path, label: str) -> Path:
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"trader-{label}.db"
        with self._lock:
            tmp = sqlite3.connect(str(dest))
            self._conn.backup(tmp)
            tmp.close()
        return dest

    # ---- 模擬當沖日誌（跟自動交易的 trades 分開，沒有刪除或改價的方法）----
    def journal_insert(self, t: Dict[str, Any]) -> int:
        cols = ("trade_date", "code", "name", "kind", "side", "qty", "multiplier", "entry_ts", "entry_price",
                "reason", "note", "stop")
        cur = self._exec(f"INSERT INTO journal ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                         [t[c] for c in cols])
        return int(cur.lastrowid)

    def journal_close(self, trade_id: int, ts: datetime, price: float, why: str, gross: float, costs: float,
                      net: float) -> None:
        self._exec("UPDATE journal SET exit_ts=?, exit_price=?, exit_reason=?, gross=?, costs=?, net=? "
                   "WHERE id=? AND exit_ts IS NULL", (ts, price, why, gross, costs, net, trade_id))

    def journal_get(self, trade_id: int) -> Optional[Dict[str, Any]]:
        rows = self._rows("SELECT * FROM journal WHERE id=?", (trade_id,))
        return rows[0] if rows else None

    def journal_open(self) -> List[Dict[str, Any]]:
        return self._rows("SELECT * FROM journal WHERE exit_ts IS NULL ORDER BY id")

    def journal_closed(self, limit: Optional[int]) -> List[Dict[str, Any]]:
        return self._rows("SELECT * FROM journal WHERE exit_ts IS NOT NULL ORDER BY entry_ts DESC, id DESC LIMIT ?",
                          (-1 if limit is None else limit,))

    # ---- 合約 / 清單 / K 線 ----
    def upsert_contract(self, spec: Dict[str, Any], now: datetime) -> None:
        self._exec(
            "INSERT OR REPLACE INTO contracts VALUES (?,?,?,?,?,?,?,?)",
            (spec["code"], spec.get("name", ""), spec.get("underlying", ""), spec.get("multiplier"),
             spec.get("reference"), spec.get("limit_up"), spec.get("limit_down"), now),
        )

    def save_watchlist(self, trade_date: date, items: List[Dict[str, str]]) -> None:
        for it in items:
            self._exec("INSERT OR REPLACE INTO watchlist VALUES (?,?,?)", (trade_date, it["code"], it.get("reason", "")))

    def insert_bar(self, bar) -> None:
        self._exec(
            "INSERT OR REPLACE INTO bars_1m (code,start,open,high,low,close,volume,amount) VALUES (?,?,?,?,?,?,?,?)",
            (bar.code, bar.start, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount),
        )

    def bars(self, code: str, day: date) -> List[Dict[str, Any]]:
        return self._rows(
            "SELECT * FROM bars_1m WHERE code=? AND start LIKE ? ORDER BY start", (code, f"{day.isoformat()}%")
        )

    # ---- 訊號 / 委託 / 成交 / 交易 ----
    def insert_signal(self, sig, trade_date: date) -> None:
        d = sig.to_dict()
        self._exec(
            "INSERT OR REPLACE INTO signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d["id"], d["ts"], trade_date, d["strategy"], d["code"], d["side"], d["price"], d["stop"],
             d["target"], d["reason"], json.dumps(d["indicators"], ensure_ascii=False),
             None if d["risk_ok"] is None else int(bool(d["risk_ok"])), d["risk_reason"]),
        )

    def upsert_order(self, o: Dict[str, Any]) -> None:
        self._exec(
            "INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (o["local_id"], o.get("broker_id"), o["trade_date"], o.get("signal_id"), o["code"], o["action"],
             o["qty"], o.get("price"), o["price_type"], o["purpose"], o["status"], o["filled_qty"],
             o.get("avg_fill_price"), o.get("note", ""), o["created_at"], o["updated_at"],
             json.dumps(o.get("history", []), ensure_ascii=False)),
        )

    def insert_fill(self, f: Dict[str, Any]) -> None:
        self._exec(
            "INSERT INTO fills (order_id, trade_date, code, action, qty, price, ts, fee, tax, external) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f.get("order_id"), f["trade_date"], f["code"], f["action"], f["qty"], f["price"], f["ts"],
             f.get("fee", 0.0), f.get("tax", 0.0), int(bool(f.get("external")))),
        )

    def insert_trade(self, t: Dict[str, Any]) -> None:
        self._exec(
            "INSERT INTO trades (trade_date, code, side, qty, entry_price, exit_price, entry_ts, exit_ts, "
            "gross, costs, net, strategy, signal_id, exit_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t["trade_date"], t["code"], t["side"], t["qty"], t["entry_price"], t["exit_price"], t["entry_ts"],
             t["exit_ts"], t["gross"], t["costs"], t["net"], t.get("strategy", ""), t.get("signal_id"),
             t.get("exit_reason", "")),
        )

    def insert_position_snapshot(self, ts: datetime, p: Dict[str, Any]) -> None:
        self._exec(
            "INSERT INTO positions (ts, code, side, qty, avg_price, unrealized, source) VALUES (?,?,?,?,?,?,?)",
            (ts, p["code"], p["side"], p["qty"], p["avg_price"], p.get("unrealized", 0.0), p.get("source", "")),
        )

    def insert_risk_event(self, ts: datetime, rule: str, value: Any, action: str) -> None:
        self._exec(
            "INSERT INTO risk_events (ts, trade_date, rule, value, action) VALUES (?,?,?,?,?)",
            (ts, ts.date(), rule, str(value), action),
        )

    def upsert_daily_pnl(self, d: Dict[str, Any]) -> None:
        self._exec(
            "INSERT OR REPLACE INTO daily_pnl VALUES (?,?,?,?,?,?,?,?)",
            (d["trade_date"], d["realized"], d["costs"], d["trades"], d["wins"], d["win_rate"],
             d["max_drawdown"], d.get("note", "")),
        )

    def log(self, ts: datetime, level: str, module: str, message: str) -> None:
        self._exec("INSERT INTO system_logs (ts, level, module, message) VALUES (?,?,?,?)", (ts, level, module, message))

    # ---- 查詢 ----
    def orders(self, day: date) -> List[Dict[str, Any]]:
        rows = self._rows("SELECT * FROM orders WHERE trade_date=? ORDER BY created_at DESC", (day,))
        for r in rows:
            r["history"] = json.loads(r["history"] or "[]")
            note = str(r.get("note") or "").casefold()
            # 舊版把所有 place_order 例外記成 SENT；明確的簽署拒絕應呈現為 FAILED。
            if r["status"] == "sent" and not r.get("broker_id") and "code: 406" in note \
                    and "please sign " in note and " first" in note:
                r["status"] = "failed"
                r["note"] = "券商拒絕委託：API 下單文件尚未簽署。"
        return rows

    def cancel_open_orders_on_restart(self, day: date, now: datetime) -> int:
        """本機模擬器重啟後沒有掛單記憶，將資料庫裡尚未結束的委託標成已取消。"""
        open_statuses = {"pending", "sent", "working", "partial"}
        changed = 0
        for order in self.orders(day):
            if order["status"] not in open_statuses:
                continue
            previous = order["status"]
            order["status"] = "cancelled"
            order["updated_at"] = now.isoformat(timespec="seconds")
            order["note"] = "程式重啟，本機未成交委託已取消"
            order["history"].append({
                "ts": order["updated_at"], "from": previous, "to": "cancelled",
                "note": order["note"],
            })
            self.upsert_order(order)
            changed += 1
        return changed

    def fills(self, day: date) -> List[Dict[str, Any]]:
        return self._rows("SELECT * FROM fills WHERE trade_date=? ORDER BY ts DESC", (day,))

    def signals(self, day: date) -> List[Dict[str, Any]]:
        rows = self._rows("SELECT * FROM signals WHERE trade_date=? ORDER BY ts DESC", (day,))
        for r in rows:
            r["indicators"] = json.loads(r["indicators"] or "{}")
        return rows

    def trades(self, day: Optional[date] = None, since: Optional[date] = None) -> List[Dict[str, Any]]:
        if day is not None:
            return self._rows("SELECT * FROM trades WHERE trade_date=? ORDER BY exit_ts DESC", (day,))
        if since is not None:
            return self._rows("SELECT * FROM trades WHERE trade_date>=? ORDER BY exit_ts", (since,))
        return self._rows("SELECT * FROM trades ORDER BY exit_ts")

    def contract_names(self) -> Dict[str, str]:
        return {r["code"]: r["name"] for r in self._rows("SELECT code, name FROM contracts WHERE name != ''")}

    def risk_events(self, day: date) -> List[Dict[str, Any]]:
        return self._rows("SELECT * FROM risk_events WHERE trade_date=? ORDER BY ts DESC", (day,))

    def daily_pnl(self, since: Optional[date] = None) -> List[Dict[str, Any]]:
        if since:
            return self._rows("SELECT * FROM daily_pnl WHERE trade_date>=? ORDER BY trade_date", (since,))
        return self._rows("SELECT * FROM daily_pnl ORDER BY trade_date")

    # ---- 設定（含修改紀錄）----
    def get_setting(self, key: str, default: Any = None) -> Any:
        rows = self._rows("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set_setting(self, key: str, value: Any, now: datetime, record: bool = True) -> None:
        old = self.get_setting(key)
        self._exec("INSERT OR REPLACE INTO settings VALUES (?,?,?)", (key, json.dumps(value), now))
        if not record:
            return
        self._exec(
            "INSERT INTO settings_history (key, old_value, new_value, ts) VALUES (?,?,?,?)",
            (key, json.dumps(old), json.dumps(value), now),
        )

    def all_settings(self) -> Dict[str, Any]:
        return {r["key"]: json.loads(r["value"]) for r in self._rows("SELECT key, value FROM settings")}

    def settings_history(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self._rows("SELECT * FROM settings_history ORDER BY id DESC LIMIT ?", (limit,))

