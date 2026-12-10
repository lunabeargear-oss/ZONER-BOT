import json
import os
import threading
import time
from datetime import datetime
from flask import Flask, Response, jsonify, render_template, request, send_file

from ai_guide import answer_user_question, build_live_briefing
from audit_logger import AuditLogger
from btc_analytics import BTCAnalytics
from config import BotConfig, RISK_PRESETS
from execution import PolymarketExecutor
from market_discovery import MarketDiscovery
from strategy_engine import DemoMarketSimulator, evaluate_all_engines

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUNTIME_CONFIG_PATH = os.path.join(BASE_DIR, "runtime_config.json")
TRADES_STATE_PATH = os.path.join(BASE_DIR, "trades_state.json")

app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"))

cfg = BotConfig.from_env()
btc = BTCAnalytics()
discovery = MarketDiscovery()
executor = PolymarketExecutor(cfg)
audit = AuditLogger(BASE_DIR)
demo_sim = DemoMarketSimulator()
state_lock = threading.Lock()

bot_state = {
    "paused": False,
    "breaker_tripped": False,
    "breaker_reason": "",
    "last_error": "",
    "spot": 96500.0,
    "spot_history": [],
    "btc_matrix": {},
    "signal": {"side": "UP", "score": 0.5, "p_win": 0.5, "move_pct": 0.0, "abs_move": 0.0, "aligned_timeframes": 0, "rsi_15m": 50.0},
    "multi_engine": {
        "fair_up": 0.5,
        "fair_down": 0.5,
        "window_strike": 96500.0,
        "pct_from_strike": 0.0,
        "combined_ask": 1.04,
        "engines": {},
        "best_candidate": None,
    },
    "market": None,
    "window_strikes": {},
    "book": {
        "up_ask": 0.52,
        "up_bid": 0.48,
        "down_ask": 0.52,
        "down_bid": 0.48,
        "spread": 0.04,
        "ask_depth": 0.0,
        "bid_depth": 0.0,
        "book_source": "Fallback",
    },
    "gate": {"ready": False, "strategy": "NONE", "side": "UP", "reason": "Starting up...", "score": 0.5, "ev_edge": 0.0},
    "account": {"connected": False, "cash_usd": 300.0 if cfg.dry_run else 0.0, "equity_usd": 300.0 if cfg.dry_run else 0.0, "positions": [], "error": ""},
    "last_account_ts": 0.0,
    "last_trade_ts": 0.0,
    "peak_equity_usd": 0.0,
    "peak_daily_pnl": 0.0,
    "loss_streak": 0,
    "next_stake_usd": cfg.stake_usd,
    "open_positions": [],
    "trades": [],
    "audit_counts": {"decisions_logged": 0, "trades_logged": 0},
}


def _parse_bool(val) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _active_mode() -> str:
    return str(getattr(cfg, "run_mode", "PAPER" if cfg.dry_run else "LIVE")).upper()


def _load_runtime_config():
    if not os.path.exists(RUNTIME_CONFIG_PATH):
        return
    try:
        with open(RUNTIME_CONFIG_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
        for k, v in saved.items():
            if hasattr(cfg, k):
                cur = getattr(cfg, k)
                if isinstance(cur, bool):
                    setattr(cfg, k, _parse_bool(v))
                elif isinstance(cur, int):
                    setattr(cfg, k, int(v))
                elif isinstance(cur, float):
                    setattr(cfg, k, float(v))
                else:
                    setattr(cfg, k, str(v))
        cfg.dry_run = cfg.run_mode != "LIVE"
    except Exception:
        pass


def _save_runtime_config():
    try:
        with open(RUNTIME_CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg.to_public_dict(), f, indent=2)
    except Exception:
        pass


def _load_trades_state():
    if not os.path.exists(TRADES_STATE_PATH):
        return
    try:
        with open(TRADES_STATE_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
        bot_state["trades"] = saved.get("trades", [])[:200]
        bot_state["open_positions"] = saved.get("open_positions", [])
        bot_state["loss_streak"] = int(saved.get("loss_streak", 0))
    except Exception:
        pass


def _save_trades_state():
    try:
        with open(TRADES_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({
                "trades": bot_state["trades"][:200],
                "open_positions": bot_state["open_positions"],
                "loss_streak": bot_state["loss_streak"],
            }, f, indent=2)
    except Exception:
        pass


def _is_purchased_status(status: str) -> bool:
    s = str(status).upper()
    return ("FILLED" in s) or ("PAPER_EXECUTED" in s) or ("MANUAL_PAPER" in s) or ("DEMO_EXECUTED" in s)


def _compute_metrics() -> dict:
    active_mode = _active_mode()
    today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    realized = []
    for t in bot_state["trades"]:
        if str(t.get("mode", "")).upper() != active_mode:
            continue
        if float(t.get("ts") or 0) < today_start:
            continue
        status = str(t.get("status", "")).upper()
        side = str(t.get("side", "")).upper()
        is_closed = status.startswith(("SETTLED_WIN", "SETTLED_LOSS", "PAPER_SCALP", "LIVE_SCALP", "DEMO_SCALP")) or (
            side.startswith("SELL_") and bool(t.get("purchased", False))
        )
        if is_closed:
            realized.append(t)

    pnls = [float(t.get("pnl") or 0.0) for t in realized]
    gross_profit = round(sum(p for p in pnls if p > 0), 2)
    gross_loss = round(sum(abs(p) for p in pnls if p < 0), 2)
    net_pnl = round(gross_profit - gross_loss, 2)
    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p < 0)
    win_rate = round((wins / max(1, wins + losses)) * 100.0, 1) if (wins + losses) else 0.0
    mode_open = [p for p in bot_state["open_positions"] if str(p.get("mode", active_mode)).upper() == active_mode]
    return {
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "net_pnl": net_pnl,
        "wins": wins,
        "losses": losses,
        "closed_count": wins + losses,
        "win_rate": win_rate,
        "open_count": len(mode_open),
        "mode": active_mode,
    }


def _compute_smart_stake(p_win: float, ask_price: float) -> tuple[float, float]:
    """Sizes stake using fractional Kelly + non-greedy $1-$5 target profit cap."""
    price = max(0.05, min(0.95, float(ask_price)))
    fee = price * float(cfg.estimated_taker_fee_rate)
    ev_edge = round(p_win - price - fee, 4)
    bankroll = float(bot_state["account"].get("cash_usd") or 0.0)
    if cfg.dry_run and bankroll <= 0:
        bankroll = 300.0

    # Target-dollar stake so a typical scalp take-profit yields ~$1-$5
    tp_move = max(0.03, price * float(cfg.scalp_take_profit_pct))
    target_mid = (float(cfg.target_profit_min_usd) + float(cfg.target_profit_max_usd)) / 2.0
    target_shares = target_mid / tp_move
    target_stake = target_shares * price

    if bankroll <= 0:
        return round(min(cfg.max_stake_usd, max(cfg.stake_usd, target_stake)), 2), ev_edge

    full_kelly = max(0.0, (p_win - price) / max(0.05, 1.0 - price))
    kelly_usd = bankroll * full_kelly * cfg.kelly_fraction
    blended = min(target_stake, max(cfg.stake_usd, kelly_usd)) if ev_edge >= cfg.min_ev_edge else cfg.stake_usd
    stake = min(blended, cfg.max_stake_usd, max(2.0, bankroll * 0.20))
    return round(max(2.0, stake), 2), ev_edge


def _check_safety_breakers(metrics: dict):
    net_pnl = metrics["net_pnl"]
    bot_state["peak_daily_pnl"] = max(bot_state["peak_daily_pnl"], net_pnl)

    if net_pnl <= -cfg.max_daily_loss_usd:
        bot_state["breaker_tripped"] = True
        bot_state["breaker_reason"] = f"Daily loss limit (-${cfg.max_daily_loss_usd:.0f}) reached"
    elif cfg.anti_greed_profit_usd > 0 and net_pnl >= cfg.anti_greed_profit_usd:
        bot_state["breaker_tripped"] = True
        bot_state["breaker_reason"] = f"Anti-Greed Profit Pause (+${cfg.anti_greed_profit_usd:.0f}) reached"
    elif bot_state["peak_daily_pnl"] >= 10.0 and cfg.profit_lock_pct > 0:
        floor = bot_state["peak_daily_pnl"] * cfg.profit_lock_pct
        if net_pnl <= floor:
            bot_state["breaker_tripped"] = True
            bot_state["breaker_reason"] = f"Profit-Lock Floor (${floor:.2f}) triggered"
    elif bot_state["loss_streak"] >= cfg.max_consecutive_losses:
        bot_state["breaker_tripped"] = True
        bot_state["breaker_reason"] = f"Max loss streak ({cfg.max_consecutive_losses}) reached"


def _settle_expired_trades(spot: float, now: float):
    changed = False
    for t in bot_state["trades"]:
        if not t.get("purchased"):
            continue
        status = str(t.get("status", ""))
        settle_ts = float(t.get("settle_ts") or 0)
        if status.startswith("OPEN") and settle_ts > 0 and now >= settle_ts:
            side = str(t.get("side", "UP")).upper()
            is_live = str(t.get("mode", "")).upper() == "LIVE"
            won = None
            if is_live:
                s_val = discovery.fetch_settlement(t.get("slug", ""))
                if s_val is not None:
                    won = (s_val >= 0.5) if side == "UP" else (s_val < 0.5)
                elif now < settle_ts + 300:
                    continue
                else:
                    t["pnl"] = 0.0
                    t["status"] = "SETTLED_UNVERIFIED"
                    changed = True
                    continue
            if won is None:
                start_spot = float(t.get("window_start_spot") or t.get("spot") or spot)
                went_up = spot >= start_spot
                won = (side == "UP" and went_up) or (side == "DOWN" and not went_up)

            stake = float(t.get("stake") or 0.0)
            price = max(0.05, float(t.get("price") or 0.5))
            shares = stake / price
            fee = round(stake * float(cfg.estimated_taker_fee_rate), 2)
            pnl = round(shares - stake - fee, 2) if won else round(-stake, 2)
            t["pnl"] = pnl
            t["status"] = "SETTLED_WIN" if won else "SETTLED_LOSS"

            audit.log_trade(
                trade_id=t["id"],
                mode=str(t.get("mode", _active_mode())),
                strategy=str(t.get("strategy", "SCALP")),
                market_slug=str(t.get("slug", "")),
                side=side,
                entry_price=price,
                exit_price=1.0 if won else 0.0,
                stake_usd=stake,
                shares=shares,
                pnl_usd=pnl,
                status=t["status"],
                close_reason="WINDOW_SETTLED",
            )

            if won:
                bot_state["loss_streak"] = 0
            else:
                bot_state["loss_streak"] += 1
            changed = True

    if changed:
        bot_state["open_positions"] = [p for p in bot_state["open_positions"] if now < float(p.get("end_ts") or 0)]
        _check_safety_breakers(_compute_metrics())
        _save_trades_state()


def _evaluate_scalp_exits(market, book, spot, now):
    """Exits are NEVER blocked by risk limits or pause toggles."""
    if not cfg.scalp_enabled or not bot_state["open_positions"]:
        return
    remaining = []
    changed = False
    active_mode = _active_mode()
    for pos in bot_state["open_positions"]:
        if str(pos.get("mode", active_mode)).upper() != active_mode:
            remaining.append(pos)
            continue

        slug = pos.get("slug")
        side = pos.get("side", "UP")
        entry_price = float(pos.get("entry_price") or 0.5)
        opened_ts = float(pos.get("opened_ts") or now)
        held_sec = now - opened_ts
        stake_usd = float(pos.get("stake_usd") or cfg.stake_usd)
        qty = float(pos.get("quantity") or (stake_usd / max(0.05, entry_price)))

        if active_mode == "DEMO":
            pos_book = book
        else:
            pos_book = book if (market and slug == market.get("slug")) else discovery.fetch_book(slug)

        current_bid = float(pos_book.get("up_bid", 0.50) if side == "UP" else pos_book.get("down_bid", 0.46))
        peak_price = max(float(pos.get("peak_price") or entry_price), current_bid)
        pos["peak_price"] = peak_price

        if held_sec < cfg.scalp_min_hold_sec:
            remaining.append(pos)
            continue

        pnl_pct = (current_bid - entry_price) / max(0.01, entry_price)
        unrealized_usd = (current_bid - entry_price) * qty - (stake_usd * float(cfg.estimated_taker_fee_rate))
        drawdown_from_peak = (peak_price - current_bid) / max(0.01, peak_price)
        breakeven_armed = peak_price >= entry_price * (1.0 + cfg.scalp_breakeven_pct)
        trail_armed = peak_price >= entry_price * (1.0 + cfg.scalp_take_profit_pct * 0.5)

        max_loss_trade = float(getattr(cfg, "max_loss_per_trade_usd", 4.0))
        reason = None
        if unrealized_usd >= float(cfg.target_profit_max_usd):
            reason = "DOLLAR_TP_CAP"
        elif unrealized_usd >= float(cfg.target_profit_min_usd) and pnl_pct >= cfg.scalp_take_profit_pct:
            reason = "TAKE_PROFIT"
        elif pnl_pct >= cfg.scalp_take_profit_pct:
            reason = "TAKE_PROFIT"
        elif trail_armed and current_bid > entry_price and drawdown_from_peak >= cfg.scalp_trailing_stop_pct:
            reason = "TRAIL_LOCK"
        elif breakeven_armed and current_bid <= entry_price:
            reason = "BREAKEVEN_LOCK"
        elif unrealized_usd <= -max_loss_trade:
            reason = "DOLLAR_STOP_CAP"
        elif pnl_pct <= -cfg.scalp_stop_loss_pct:
            reason = "STOP_LOSS"
        elif cfg.scalp_max_hold_sec > 0 and held_sec >= cfg.scalp_max_hold_sec:
            reason = "MAX_HOLD"

        if not reason:
            remaining.append(pos)
            continue

        res = executor.close_scalp_position(
            slug=slug,
            side=side,
            exit_price=current_bid,
            quantity=qty,
            entry_price=entry_price,
            stake_usd=stake_usd,
            spot_price=spot,
            reason=reason,
        )
        if not res.get("ok"):
            remaining.append(pos)
            continue

        pnl_usd = float(res.get("pnl_usd") or 0.0)
        if pnl_usd < 0:
            bot_state["loss_streak"] += 1
        elif pnl_usd > 0:
            bot_state["loss_streak"] = 0

        for t in bot_state["trades"]:
            if t.get("id") == pos.get("trade_id"):
                t["status"] = "CLOSED_SCALP"
                break

        mode_tag = active_mode
        status_str = f"{mode_tag}_SCALP_{reason} ({pnl_usd:+.2f})"
        exit_id = f"sclp_{int(now * 1000)}"
        exit_px = float(res.get("exit_price") or current_bid)

        bot_state["trades"].insert(0, {
            "id": exit_id,
            "ts": now,
            "time": datetime.now().strftime("%H:%M:%S"),
            "slug": slug,
            "strategy": pos.get("strategy", "SCALP"),
            "side": f"SELL_{side}",
            "price": exit_px,
            "spot": spot,
            "window_start_spot": spot,
            "stake": stake_usd,
            "mode": mode_tag,
            "status": status_str,
            "purchased": True,
            "pnl": pnl_usd,
            "settle_ts": 0,
        })
        audit.log_trade(
            trade_id=exit_id,
            mode=mode_tag,
            strategy=str(pos.get("strategy", "SCALP")),
            market_slug=str(slug),
            side=f"SELL_{side}",
            entry_price=entry_price,
            exit_price=exit_px,
            stake_usd=stake_usd,
            shares=qty,
            pnl_usd=pnl_usd,
            status=status_str,
            close_reason=reason,
        )
        changed = True

    bot_state["open_positions"] = remaining
    if changed:
        _check_safety_breakers(_compute_metrics())
        _save_trades_state()


def _record_entry_trade(market, side, price, spot, stake, res, now, strategy: str = "MOMENTUM_KELLY"):
    mode_tag = _active_mode()
    raw_status = str(res.get("status", ""))
    if mode_tag == "DEMO" and res.get("ok"):
        raw_status = "DEMO_EXECUTED"
    purchased = bool(res.get("ok")) and _is_purchased_status(raw_status)
    display_status = f"OPEN ({raw_status})" if purchased else raw_status
    trade_id = f"tr_{int(now * 1000)}_{len(bot_state['trades'])}"
    fill_price = float(res.get("price") or price)
    fill_stake = float(res.get("stake") or stake)
    fill_shares = float(res.get("shares") or (fill_stake / max(0.05, fill_price)))

    trade = {
        "id": trade_id,
        "ts": now,
        "time": datetime.now().strftime("%H:%M:%S"),
        "slug": market["slug"],
        "strategy": strategy,
        "side": side,
        "price": fill_price,
        "spot": spot,
        "window_start_spot": float(market.get("strike_price") or spot),
        "stake": fill_stake,
        "mode": mode_tag,
        "status": display_status,
        "purchased": purchased,
        "pnl": 0.0,
        "settle_ts": market["end_ts"] if purchased else 0,
    }
    bot_state["trades"].insert(0, trade)
    if purchased:
        bot_state["open_positions"].append({
            "trade_id": trade_id,
            "mode": mode_tag,
            "strategy": strategy,
            "slug": market["slug"],
            "side": side,
            "entry_price": fill_price,
            "peak_price": fill_price,
            "quantity": fill_shares,
            "stake_usd": fill_stake,
            "opened_ts": now,
            "end_ts": market["end_ts"],
        })
        audit.log_trade(
            trade_id=trade_id,
            mode=mode_tag,
            strategy=strategy,
            market_slug=market["slug"],
            side=side,
            entry_price=fill_price,
            exit_price=None,
            stake_usd=fill_stake,
            shares=fill_shares,
            pnl_usd=0.0,
            status=display_status,
            close_reason=None,
        )
    _save_trades_state()
    return trade


def run_single_tick():
    """Executes one complete scan -> exit -> multi-engine signal -> risk -> audit cycle."""
    now = time.time()
    active_mode = _active_mode()

    if active_mode == "DEMO":
        spot, market, book, matrix = demo_sim.next_tick(cfg.target_timeframe)
        acct = {"connected": True, "cash_usd": 300.0, "equity_usd": 300.0, "positions": [], "error": ""}
    else:
        spot = btc.fetch_spot()
        matrix = btc.get_variation_matrix()
        market = discovery.find_best_btc_market(cfg.target_timeframe, allow_fallback=True)
        book = discovery.fetch_book(market["slug"]) if market else bot_state["book"]
        acct = None
        if now - bot_state["last_account_ts"] > 15:
            acct = executor.get_account_snapshot()

    with state_lock:
        bot_state["last_error"] = ""
        if acct is not None:
            bot_state["account"] = acct
            bot_state["last_account_ts"] = now
            eq = float(acct.get("equity_usd") or 0.0)
            if eq > bot_state["peak_equity_usd"]:
                bot_state["peak_equity_usd"] = eq

        bot_state["spot"] = spot
        bot_state["spot_history"].append({"ts": now, "price": spot})
        bot_state["spot_history"] = [p for p in bot_state["spot_history"] if now - p["ts"] <= 180]
        bot_state["btc_matrix"] = matrix
        bot_state["market"] = market
        bot_state["book"] = book

        if market:
            slug = market["slug"]
            if slug not in bot_state["window_strikes"]:
                bot_state["window_strikes"][slug] = float(market.get("strike_price") or spot)
            window_strike = bot_state["window_strikes"][slug]
        else:
            window_strike = spot

        # 1. Exits always run first
        _settle_expired_trades(spot, now)
        _evaluate_scalp_exits(market, book, spot, now)

        # 2. Evaluate all 4 integrated engines
        sig = btc.evaluate_signal(spot, bot_state["spot_history"], matrix, cfg.min_spot_move_pct)
        bot_state["signal"] = sig
        multi = evaluate_all_engines(
            cfg=cfg,
            spot=spot,
            market=market,
            book=book,
            signal=sig,
            window_strike=window_strike,
        )
        bot_state["multi_engine"] = multi
        best = multi.get("best_candidate")

        side = best["side"] if best else sig["side"]
        ask_price = best["entry_price"] if best else (book["up_ask"] if side == "UP" else book["down_ask"])
        fair_p = best["fair_prob"] if best else sig["p_win"]
        next_stake, ev_edge = _compute_smart_stake(fair_p, ask_price)
        if best:
            ev_edge = best["net_edge"]
        bot_state["next_stake_usd"] = next_stake

        mode_open = [p for p in bot_state["open_positions"] if str(p.get("mode", active_mode)).upper() == active_mode]
        slug_str = market["slug"] if market else "scanning"
        tf_str = market["timeframe"] if market else cfg.target_timeframe

        # 3. Risk Gate + Exhaustive Audit Log
        if bot_state["paused"]:
            gate = {"ready": False, "strategy": "NONE", "side": side, "reason": "Bot paused", "score": fair_p, "ev_edge": ev_edge}
            audit.log_decision(mode=active_mode, market_slug=slug_str, timeframe=tf_str, btc_spot=spot, book=book, action="NO_TRADE", reason="BOT_PAUSED", side=side, fair_prob=fair_p, net_edge=ev_edge)
        elif bot_state["breaker_tripped"]:
            reason = bot_state["breaker_reason"] or "Circuit breaker tripped"
            gate = {"ready": False, "strategy": "NONE", "side": side, "reason": reason, "score": fair_p, "ev_edge": ev_edge}
            audit.log_decision(mode=active_mode, market_slug=slug_str, timeframe=tf_str, btc_spot=spot, book=book, action="BLOCKED_BY_RISK", reason=reason, side=side, fair_prob=fair_p, net_edge=ev_edge)
        elif market and any(p.get("slug") == market.get("slug") for p in mode_open):
            reason = "Already holding active position in this market"
            gate = {"ready": False, "strategy": "NONE", "side": side, "reason": reason, "score": fair_p, "ev_edge": ev_edge}
            audit.log_decision(mode=active_mode, market_slug=slug_str, timeframe=tf_str, btc_spot=spot, book=book, action="NO_TRADE", reason="ALREADY_IN_MARKET", side=side, fair_prob=fair_p, net_edge=ev_edge)
        elif len(mode_open) >= cfg.max_open_positions:
            reason = f"Max open positions ({len(mode_open)}/{cfg.max_open_positions})"
            gate = {"ready": False, "strategy": "NONE", "side": side, "reason": reason, "score": fair_p, "ev_edge": ev_edge}
            audit.log_decision(mode=active_mode, market_slug=slug_str, timeframe=tf_str, btc_spot=spot, book=book, action="BLOCKED_BY_RISK", reason="MAX_OPEN_POSITIONS", side=side, fair_prob=fair_p, net_edge=ev_edge)
        elif not market:
            reason = "Scanning 5m / 15m / 1h / 1d BTC markets..." if cfg.target_timeframe == "all" else f"Waiting for next {cfg.target_timeframe.upper()} BTC window"
            gate = {"ready": False, "strategy": "NONE", "side": side, "reason": reason, "score": fair_p, "ev_edge": ev_edge}
            audit.log_decision(mode=active_mode, market_slug="scanning", timeframe=tf_str, btc_spot=spot, book=book, action="NO_TRADE", reason="SCANNING_WINDOWS", side=side, fair_prob=fair_p, net_edge=ev_edge)
        elif market["seconds_left"] < cfg.min_seconds_left:
            reason = f"Window closing ({market['seconds_left']}s left)"
            gate = {"ready": False, "strategy": "NONE", "side": side, "reason": reason, "score": fair_p, "ev_edge": ev_edge}
            audit.log_decision(mode=active_mode, market_slug=slug_str, timeframe=tf_str, btc_spot=spot, book=book, action="NO_TRADE", reason="WINDOW_CLOSING", side=side, fair_prob=fair_p, net_edge=ev_edge)
        elif book["spread"] > cfg.max_spread and (not best or best["strategy"] != "ARB_SPREAD"):
            reason = f"Spread ${book['spread']:.2f} > ${cfg.max_spread:.2f}"
            gate = {"ready": False, "strategy": "NONE", "side": side, "reason": reason, "score": fair_p, "ev_edge": ev_edge}
            audit.log_decision(mode=active_mode, market_slug=slug_str, timeframe=tf_str, btc_spot=spot, book=book, action="NO_TRADE", reason="SPREAD_TOO_WIDE", side=side, fair_prob=fair_p, net_edge=ev_edge)
        elif book["ask_depth"] < cfg.min_ask_depth_shares:
            reason = f"Low depth ({int(book['ask_depth'])} < {cfg.min_ask_depth_shares}sh)"
            gate = {"ready": False, "strategy": "NONE", "side": side, "reason": reason, "score": fair_p, "ev_edge": ev_edge}
            audit.log_decision(mode=active_mode, market_slug=slug_str, timeframe=tf_str, btc_spot=spot, book=book, action="NO_TRADE", reason="LOW_BOOK_DEPTH", side=side, fair_prob=fair_p, net_edge=ev_edge)
        elif not best:
            reason = f"No engine edge >= +{cfg.min_ev_edge*100:.1f}% (best net EV {ev_edge*100:+.1f}%)"
            gate = {"ready": False, "strategy": "NONE", "side": side, "reason": reason, "score": fair_p, "ev_edge": ev_edge}
            audit.log_decision(mode=active_mode, market_slug=slug_str, timeframe=tf_str, btc_spot=spot, book=book, action="NO_TRADE", reason="EDGE_BELOW_FEE_THRESHOLD", side=side, fair_prob=fair_p, net_edge=ev_edge)
        else:
            gate = {
                "ready": True,
                "strategy": best["strategy"],
                "side": side,
                "reason": best["reason"],
                "score": fair_p,
                "ev_edge": best["net_edge"],
            }
            cooldown_sec = 3 if active_mode == "DEMO" else 18
            if now - bot_state["last_trade_ts"] >= cooldown_sec:
                bot_state["last_trade_ts"] = now
                res = executor.place_order(market["slug"], side, ask_price, next_stake, spot, manual=False)
                _record_entry_trade(market, side, ask_price, spot, next_stake, res, now, strategy=best["strategy"])
                audit.log_decision(
                    mode=active_mode,
                    market_slug=slug_str,
                    timeframe=tf_str,
                    btc_spot=spot,
                    book=book,
                    action="ENTRY_FILLED" if res.get("ok") else "ENTRY_UNFILLED",
                    reason=best["reason"],
                    strategy=best["strategy"],
                    side=side,
                    fair_prob=fair_p,
                    net_edge=best["net_edge"],
                    details={"stake_usd": next_stake, "status": res.get("status")},
                )
            else:
                audit.log_decision(
                    mode=active_mode,
                    market_slug=slug_str,
                    timeframe=tf_str,
                    btc_spot=spot,
                    book=book,
                    action="NO_TRADE",
                    reason="ENTRY_COOLDOWN",
                    strategy=best["strategy"],
                    side=side,
                    fair_prob=fair_p,
                    net_edge=best["net_edge"],
                )

        bot_state["gate"] = gate
        bot_state["audit_counts"] = audit.get_counts()


def bot_loop():
    while True:
        try:
            run_single_tick()
        except Exception as exc:
            print(f"[bot_loop error] {exc}", flush=True)
            with state_lock:
                bot_state["last_error"] = str(exc)
        time.sleep(2.5 if _active_mode() == "DEMO" else 4.0)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/widget")
def widget():
    return render_template("widget.html")


@app.route("/calculations")
def calculations():
    with state_lock:
        metrics = _compute_metrics()
        return render_template(
            "calculations.html",
            metrics=metrics,
            cfg=cfg.to_public_dict(),
            spot=bot_state["spot"],
            book=bot_state["book"],
            multi=bot_state["multi_engine"],
            next_stake=bot_state["next_stake_usd"],
            account=bot_state["account"],
        )


@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "version": "v21.1-unified",
        "run_mode": _active_mode(),
        "keys_configured": cfg.keys_configured(),
        "dry_run": cfg.dry_run,
        "scalp_enabled": cfg.scalp_enabled,
    })


@app.route("/api/status")
def api_status():
    with state_lock:
        metrics = _compute_metrics()
        briefing = build_live_briefing(bot_state, cfg, metrics)
        return jsonify({
            "version": "v21",
            "keys_configured": cfg.keys_configured(),
            "config": cfg.to_public_dict(),
            "presets": {k: v["label"] for k, v in RISK_PRESETS.items()},
            "paused": bot_state["paused"],
            "breaker_tripped": bot_state["breaker_tripped"],
            "breaker_reason": bot_state["breaker_reason"],
            "last_error": bot_state.get("last_error", ""),
            "spot": bot_state["spot"],
            "spot_history": bot_state["spot_history"][-40:],
            "btc_matrix": bot_state["btc_matrix"],
            "signal": bot_state["signal"],
            "multi_engine": bot_state["multi_engine"],
            "market": bot_state["market"],
            "book": bot_state["book"],
            "gate": bot_state["gate"],
            "account": bot_state["account"],
            "next_stake_usd": bot_state["next_stake_usd"],
            "metrics": metrics,
            "open_positions": [p for p in bot_state["open_positions"] if str(p.get("mode", _active_mode())).upper() == _active_mode()],
            "trades": [t for t in bot_state["trades"] if str(t.get("mode", _active_mode())).upper() == _active_mode()][:40],
            "audit_counts": bot_state["audit_counts"],
            "ai_briefing": briefing,
        })


@app.route("/api/audit-logs")
def api_audit_logs():
    limit = min(200, max(10, int(request.args.get("limit", 60))))
    mode = request.args.get("mode")
    return jsonify({
        "logs": audit.get_recent_decisions(limit=limit, mode=mode),
        "counts": audit.get_counts(),
    })


@app.route("/api/export/trades.csv")
def export_trades_csv():
    if audit.csv_path.exists():
        return send_file(str(audit.csv_path), mimetype="text/csv", as_attachment=True, download_name="zoner_trades.csv")
    return Response("trade_id,ts,mode,strategy,market_slug,side,entry_price,exit_price,stake_usd,shares,pnl_usd,status,close_reason\n", mimetype="text/csv")


@app.route("/api/export/decisions.jsonl")
def export_decisions_jsonl():
    if audit.jsonl_path.exists():
        return send_file(str(audit.jsonl_path), mimetype="application/x-ndjson", as_attachment=True, download_name="zoner_decisions.jsonl")
    return Response("", mimetype="application/x-ndjson")


@app.route("/api/config", methods=["POST"])
def api_config():
    data = request.get_json(silent=True) or {}
    with state_lock:
        if "paused" in data:
            bot_state["paused"] = _parse_bool(data["paused"])
        if "run_mode" in data:
            cfg.set_run_mode(str(data["run_mode"]))
            bot_state["breaker_tripped"] = False
            bot_state["breaker_reason"] = ""
            bot_state["loss_streak"] = 0
        for k, v in data.items():
            if k in ("paused", "run_mode") or not hasattr(cfg, k):
                continue
            cur = getattr(cfg, k)
            if isinstance(cur, bool):
                setattr(cfg, k, _parse_bool(v))
            elif isinstance(cur, int):
                setattr(cfg, k, int(v))
            elif isinstance(cur, float):
                setattr(cfg, k, float(v))
            else:
                setattr(cfg, k, str(v))
        if "dry_run" in data and "run_mode" not in data:
            cfg.run_mode = "PAPER" if cfg.dry_run else "LIVE"
        cfg.dry_run = cfg.run_mode != "LIVE"
        executor.cfg = cfg
        _save_runtime_config()
    return jsonify({"ok": True, "config": cfg.to_public_dict(), "paused": bot_state["paused"]})


@app.route("/api/preset", methods=["POST"])
def api_preset():
    data = request.get_json(silent=True) or {}
    profile = str(data.get("profile", "")).strip().lower()
    with state_lock:
        ok = cfg.apply_preset(profile)
        if not ok:
            return jsonify({"ok": False, "error": "Unknown preset"}), 400
        executor.cfg = cfg
        _save_runtime_config()
    return jsonify({"ok": True, "config": cfg.to_public_dict()})


@app.route("/api/manual-trade", methods=["POST"])
def api_manual_trade():
    data = request.get_json(silent=True) or {}
    side = str(data.get("side", "UP")).strip().upper()
    if side not in ("UP", "DOWN"):
        return jsonify({"ok": False, "error": f"Invalid side: {side}"}), 400

    with state_lock:
        market = bot_state["market"]
        stake = float(data.get("stake") or bot_state["next_stake_usd"] or cfg.stake_usd)
        tf = cfg.target_timeframe
        spot = bot_state["spot"]
        active_mode = _active_mode()

    if active_mode == "DEMO":
        if not market:
            spot, market, fresh_book, _ = demo_sim.next_tick(tf)
        else:
            fresh_book = bot_state["book"]
    else:
        if not market or float(market.get("seconds_left") or 0) <= 10:
            market = discovery.find_best_btc_market(tf, allow_fallback=True)
        if not market:
            return jsonify({"ok": False, "error": "No open BTC Up/Down market available on Polymarket US right now."}), 400
        fresh_book = discovery.fetch_book(market["slug"])

    price = fresh_book["up_ask"] if side == "UP" else fresh_book["down_ask"]
    now = time.time()

    with state_lock:
        bot_state["market"] = market
        bot_state["book"] = fresh_book
        res = executor.place_order(market["slug"], side, price, stake, spot, manual=True)
        trade = _record_entry_trade(market, side, price, spot, stake, res, now, strategy="MANUAL")

    if res.get("ok") and not cfg.dry_run:
        acct = executor.get_account_snapshot()
        with state_lock:
            bot_state["account"] = acct
            bot_state["last_account_ts"] = time.time()

    ok = bool(res.get("ok"))
    return jsonify({
        "ok": ok,
        "error": "" if ok else str(res.get("status") or "Order failed"),
        "market": market,
        "trade": trade,
        "result": res,
    })


@app.route("/api/close-position", methods=["POST"])
def api_close_position():
    data = request.get_json(silent=True) or {}
    trade_id = str(data.get("trade_id") or "")
    now = time.time()
    with state_lock:
        target = next((p for p in bot_state["open_positions"] if p.get("trade_id") == trade_id), None)
        if not target:
            return jsonify({"ok": False, "error": "Position not found"}), 404
        side = target.get("side", "UP")
        active_mode = _active_mode()
        book = bot_state["book"] if active_mode == "DEMO" else discovery.fetch_book(target["slug"])
        exit_price = float(book.get("up_bid", 0.50) if side == "UP" else book.get("down_bid", 0.48))
        res = executor.close_scalp_position(
            slug=target["slug"],
            side=side,
            exit_price=exit_price,
            quantity=float(target.get("quantity") or 1),
            entry_price=float(target.get("entry_price") or 0.5),
            stake_usd=float(target.get("stake_usd") or cfg.stake_usd),
            spot_price=bot_state["spot"],
            reason="MANUAL",
        )
        bot_state["open_positions"] = [p for p in bot_state["open_positions"] if p.get("trade_id") != trade_id]
        for t in bot_state["trades"]:
            if t.get("id") == trade_id:
                t["status"] = "CLOSED_SCALP"
                break
        pnl_usd = float(res.get("pnl_usd") or 0.0)
        exit_id = f"sclp_{int(now * 1000)}"
        status_str = f"{active_mode}_SCALP_MANUAL ({pnl_usd:+.2f})"
        bot_state["trades"].insert(0, {
            "id": exit_id,
            "ts": now,
            "time": datetime.now().strftime("%H:%M:%S"),
            "slug": target["slug"],
            "strategy": target.get("strategy", "MANUAL"),
            "side": f"SELL_{side}",
            "price": exit_price,
            "spot": bot_state["spot"],
            "window_start_spot": bot_state["spot"],
            "stake": float(target.get("stake_usd") or cfg.stake_usd),
            "mode": active_mode,
            "status": status_str,
            "purchased": bool(res.get("ok")),
            "pnl": pnl_usd,
            "settle_ts": 0,
        })
        audit.log_trade(
            trade_id=exit_id,
            mode=active_mode,
            strategy=str(target.get("strategy", "MANUAL")),
            market_slug=target["slug"],
            side=f"SELL_{side}",
            entry_price=float(target.get("entry_price") or 0.5),
            exit_price=exit_price,
            stake_usd=float(target.get("stake_usd") or cfg.stake_usd),
            shares=float(target.get("quantity") or 1),
            pnl_usd=pnl_usd,
            status=status_str,
            close_reason="MANUAL",
        )
        _save_trades_state()
        return jsonify({"ok": bool(res.get("ok")), "result": res})


@app.route("/api/sync-account", methods=["POST"])
def api_sync_account():
    acct = executor.get_account_snapshot()
    with state_lock:
        bot_state["account"] = acct
        bot_state["last_account_ts"] = time.time()
    return jsonify({"ok": acct.get("connected", False), "account": acct})


@app.route("/api/reset-breaker", methods=["POST"])
def api_reset_breaker():
    with state_lock:
        bot_state["breaker_tripped"] = False
        bot_state["breaker_reason"] = ""
        bot_state["loss_streak"] = 0
        bot_state["peak_daily_pnl"] = 0.0
    return jsonify({"ok": True})


@app.route("/api/ai-guide", methods=["GET", "POST"])
def api_ai_guide():
    with state_lock:
        metrics = _compute_metrics()
        if request.method == "GET":
            return jsonify(build_live_briefing(bot_state, cfg, metrics))
        data = request.get_json(silent=True) or {}
        question = str(data.get("question") or "")
        reply = answer_user_question(question, bot_state, cfg, metrics)
        return jsonify({"reply": reply, "briefing": build_live_briefing(bot_state, cfg, metrics)})


_load_runtime_config()
_load_trades_state()
_loop_started = False


def start_background_loop():
    global _loop_started
    if not _loop_started and os.getenv("DISABLE_BG_LOOP", "0") != "1":
        _loop_started = True
        t = threading.Thread(target=bot_loop, daemon=True)
        t.start()


start_background_loop()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
