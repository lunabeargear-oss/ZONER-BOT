"""BitCo-Bot style exhaustive audit logger for ZONER-BOT v21.

Logs every tick, strategy verdict, orderbook quote, fair probability, fee-adjusted
edge, NO_TRADE / BLOCKED_BY_RISK reason, and trade fill/exit into:
  - logs/zoner_audit.db  (SQLite)
  - logs/decisions.jsonl (newline-delimited JSON)
  - logs/trades.csv      (realized trade ledger)
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class AuditLogger:
    def __init__(self, base_dir: str) -> None:
        self.log_dir = Path(base_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.log_dir / "zoner_audit.db"
        self.jsonl_path = self.log_dir / "decisions.jsonl"
        self.csv_path = self.log_dir / "trades.csv"
        self._init_db()
        self._init_csv()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    market_slug TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    btc_spot REAL NOT NULL,
                    up_bid REAL NOT NULL,
                    up_ask REAL NOT NULL,
                    down_bid REAL NOT NULL,
                    down_ask REAL NOT NULL,
                    spread REAL NOT NULL,
                    action TEXT NOT NULL,
                    strategy TEXT,
                    side TEXT,
                    fair_prob REAL,
                    net_edge REAL,
                    reason TEXT NOT NULL,
                    details_json TEXT
                );

                CREATE TABLE IF NOT EXISTS trade_ledger (
                    trade_id TEXT PRIMARY KEY,
                    ts TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    strategy TEXT NOT NULL,
                    market_slug TEXT NOT NULL,
                    side TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    exit_price REAL,
                    stake_usd REAL NOT NULL,
                    shares REAL NOT NULL,
                    pnl_usd REAL DEFAULT 0.0,
                    status TEXT NOT NULL,
                    close_reason TEXT
                );
                """
            )

    def _init_csv(self) -> None:
        if not self.csv_path.exists():
            with self.csv_path.open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(
                    [
                        "trade_id",
                        "ts",
                        "mode",
                        "strategy",
                        "market_slug",
                        "side",
                        "entry_price",
                        "exit_price",
                        "stake_usd",
                        "shares",
                        "pnl_usd",
                        "status",
                        "close_reason",
                    ]
                )

    def log_decision(
        self,
        *,
        mode: str,
        market_slug: str,
        timeframe: str,
        btc_spot: float,
        book: dict[str, Any],
        action: str,
        reason: str,
        strategy: str | None = None,
        side: str | None = None,
        fair_prob: float | None = None,
        net_edge: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = utc_now_iso()
        record = {
            "ts": ts,
            "time": datetime.now().strftime("%H:%M:%S"),
            "mode": mode,
            "market_slug": market_slug or "scanning",
            "timeframe": timeframe or "all",
            "btc_spot": round(float(btc_spot or 0.0), 2),
            "up_bid": round(float(book.get("up_bid") or 0.0), 3),
            "up_ask": round(float(book.get("up_ask") or 0.0), 3),
            "down_bid": round(float(book.get("down_bid") or 0.0), 3),
            "down_ask": round(float(book.get("down_ask") or 0.0), 3),
            "spread": round(float(book.get("spread") or 0.0), 4),
            "action": action,
            "strategy": strategy or "NONE",
            "side": side or "-",
            "fair_prob": round(float(fair_prob), 4) if fair_prob is not None else None,
            "net_edge": round(float(net_edge), 4) if net_edge is not None else None,
            "reason": reason,
            "details": details or {},
        }
        try:
            with self.jsonl_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO decisions (
                        ts, mode, market_slug, timeframe, btc_spot,
                        up_bid, up_ask, down_bid, down_ask, spread,
                        action, strategy, side, fair_prob, net_edge, reason, details_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts,
                        record["mode"],
                        record["market_slug"],
                        record["timeframe"],
                        record["btc_spot"],
                        record["up_bid"],
                        record["up_ask"],
                        record["down_bid"],
                        record["down_ask"],
                        record["spread"],
                        record["action"],
                        record["strategy"],
                        record["side"],
                        record["fair_prob"],
                        record["net_edge"],
                        record["reason"],
                        json.dumps(record["details"]),
                    ),
                )
        except Exception:
            pass
        return record

    def log_trade(
        self,
        *,
        trade_id: str,
        mode: str,
        strategy: str,
        market_slug: str,
        side: str,
        entry_price: float,
        exit_price: float | None,
        stake_usd: float,
        shares: float,
        pnl_usd: float,
        status: str,
        close_reason: str | None = None,
    ) -> None:
        ts = utc_now_iso()
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO trade_ledger (
                        trade_id, ts, mode, strategy, market_slug, side,
                        entry_price, exit_price, stake_usd, shares, pnl_usd, status, close_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trade_id,
                        ts,
                        mode,
                        strategy,
                        market_slug,
                        side,
                        round(float(entry_price), 4),
                        round(float(exit_price), 4) if exit_price is not None else None,
                        round(float(stake_usd), 2),
                        round(float(shares), 4),
                        round(float(pnl_usd), 2),
                        status,
                        close_reason,
                    ),
                )
            with self.csv_path.open("a", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(
                    [
                        trade_id,
                        ts,
                        mode,
                        strategy,
                        market_slug,
                        side,
                        round(float(entry_price), 4),
                        round(float(exit_price), 4) if exit_price is not None else "",
                        round(float(stake_usd), 2),
                        round(float(shares), 4),
                        round(float(pnl_usd), 2),
                        status,
                        close_reason or "",
                    ]
                )
        except Exception:
            pass

    def get_recent_decisions(self, limit: int = 50, mode: str | None = None) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                if mode:
                    rows = conn.execute(
                        "SELECT * FROM decisions WHERE mode = ? ORDER BY id DESC LIMIT ?",
                        (mode.upper(), limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM decisions ORDER BY id DESC LIMIT ?",
                        (limit,),
                    ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["details"] = json.loads(d.pop("details_json") or "{}")
                except Exception:
                    d["details"] = {}
                out.append(d)
            return out
        except Exception:
            return []

    def get_counts(self) -> dict[str, int]:
        try:
            with self._connect() as conn:
                dec_count = conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
                tr_count = conn.execute("SELECT COUNT(*) FROM trade_ledger").fetchone()[0]
            return {"decisions_logged": int(dec_count), "trades_logged": int(tr_count)}
        except Exception:
            return {"decisions_logged": 0, "trades_logged": 0}
