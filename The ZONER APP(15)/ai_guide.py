import time


def build_live_briefing(bot_state: dict, cfg, metrics: dict) -> dict:
    run_mode = str(getattr(cfg, "run_mode", "PAPER" if cfg.dry_run else "LIVE")).upper()
    mode_label = {
        "DEMO": "DEMO (Offline Sim Replay)",
        "PAPER": "PAPER (Live Data, $0 Risk)",
        "LIVE": "LIVE (Real Money)",
    }.get(run_mode, run_mode)

    acct = bot_state.get("account") or {}
    connected = bool(acct.get("connected"))
    cash = float(acct.get("cash_usd") or 0.0)
    spot = float(bot_state.get("spot") or 0.0)
    market = bot_state.get("market")
    book = bot_state.get("book") or {}
    gate = bot_state.get("gate") or {}
    open_pos = bot_state.get("open_positions") or []
    matrix = bot_state.get("btc_matrix") or {}
    conf = matrix.get("confluence") or {}
    multi = bot_state.get("multi_engine") or {}
    engines = multi.get("engines") or {}

    active_engines = [name for name, info in engines.items() if info.get("enabled")]

    if run_mode == "LIVE" and not cfg.keys_configured():
        headline = "API keys are missing — add POLYMARKET_KEY_ID and POLYMARKET_SECRET_KEY in Render Environment."
        mood = "warn"
    elif bot_state.get("paused"):
        headline = "Bot is PAUSED. Auto-trading is off, though live telemetry and open exits still update."
        mood = "warn"
    elif bot_state.get("breaker_tripped"):
        headline = f"Safety Circuit Breaker tripped ({bot_state.get('breaker_reason') or 'Limit hit'}). Click Reset Breaker to resume."
        mood = "warn"
    elif gate.get("ready"):
        headline = f"Signal READY via {gate.get('strategy', 'MULTI')}: {gate.get('side')} ({gate.get('reason')})."
        mood = "good"
    else:
        headline = f"Scanning ({run_mode}): {gate.get('reason') or 'Evaluating all 4 engines...'}"
        mood = "info"

    bullets = [
        (
            f"Mode & Wallet: {mode_label} | API {'Connected' if connected else ('Demo Sim' if run_mode == 'DEMO' else 'Disconnected')} | "
            f"Cash: ${cash:.2f} | Profit: +${metrics.get('gross_profit', 0.0):.2f} | "
            f"Loss: -${metrics.get('gross_loss', 0.0):.2f} | Net P&L: ${metrics.get('net_pnl', 0.0):+.2f}"
        ),
        (
            f"Active Engines ({len(active_engines)}/4): {', '.join(active_engines) or 'None'} | "
            f"Non-Greedy Target: ${cfg.target_profit_min_usd:.2f}-${cfg.target_profit_max_usd:.2f}/trade"
        ),
    ]

    if market:
        bullets.append(
            f"Active Market: {market.get('title')} ({market.get('seconds_left', 0)}s left) | "
            f"{book.get('book_source', 'Fallback')}: UP ${book.get('up_ask', 0):.2f} / DOWN ${book.get('down_ask', 0):.2f} | "
            f"Combined Ask: ${multi.get('combined_ask', 1.04):.3f} | Spread: ${book.get('spread', 0):.2f}"
        )
    else:
        tf_desc = "5m / 15m / 1h / 1d" if cfg.target_timeframe == "all" else cfg.target_timeframe.upper()
        bullets.append(f"Scanning {tf_desc} BTC Up/Down markets — waiting for an open window.")

    conf_dir = conf.get("direction", "NEUTRAL")
    conf_pct = int(conf.get("agreement_pct", 0))
    bullets.append(
        f"BTC Pulse: ${spot:,.2f} | Multi-timeframe trend: {conf_dir} ({conf_pct}% agreement) | "
        f"Fair UP: {multi.get('fair_up', 0.5)*100:.0f}%"
    )

    if open_pos:
        pos_summaries = []
        now = time.time()
        for p in open_pos[:3]:
            side = p.get("side", "UP")
            entry = float(p.get("entry_price") or 0.5)
            bid = float(book.get("up_bid", entry) if side == "UP" else book.get("down_bid", entry))
            pnl_pct = ((bid - entry) / max(0.01, entry)) * 100.0
            held = int(now - float(p.get("opened_ts") or now))
            pos_summaries.append(f"{p.get('strategy', 'SCALP')} {side} @{entry:.2f} ({pnl_pct:+.1f}%, {held}s)")
        bullets.append("Open Positions: " + " | ".join(pos_summaries))
    else:
        bullets.append(
            f"Exits Armed: +${cfg.target_profit_min_usd:.2f}-${cfg.target_profit_max_usd:.2f} Dollar TP or "
            f"+{cfg.scalp_take_profit_pct*100:.0f}% TP, -{cfg.scalp_stop_loss_pct*100:.0f}% SL, "
            f"{cfg.scalp_trailing_stop_pct*100:.1f}% Trail, {cfg.scalp_max_hold_sec}s Max Hold."
        )

    if run_mode == "DEMO":
        guidance = "You're in DEMO replay mode watching all 4 engines fire on simulated BTC impulses. Switch to PAPER mode to test with live Polymarket US books before going LIVE."
    elif run_mode == "PAPER":
        guidance = "You're in PAPER mode (live Polymarket US books, $0 risked). Review the Decision Audit Log and verify 100+ trades before switching to LIVE."
    else:
        guidance = "You're LIVE on Polymarket US. Every tick, fill, and skip is logged to SQLite/JSONL/CSV—monitor Today's Profit, Loss, and Daily Loss Limit."

    return {
        "headline": headline,
        "mood": mood,
        "bullets": bullets,
        "guidance": guidance,
        "ts": time.time(),
    }


def answer_user_question(question: str, bot_state: dict, cfg, metrics: dict) -> str:
    q = (question or "").strip().lower()
    briefing = build_live_briefing(bot_state, cfg, metrics)
    acct = bot_state.get("account") or {}
    gate = bot_state.get("gate") or {}
    book = bot_state.get("book") or {}
    market = bot_state.get("market")
    trades = bot_state.get("trades") or []
    multi = bot_state.get("multi_engine") or {}

    if not q or "going on" in q or "status" in q or "update" in q:
        return f"{briefing['headline']}\n\n" + "\n".join(f"• {b}" for b in briefing["bullets"]) + f"\n\n{briefing['guidance']}"

    if "engine" in q or "strateg" in q or "arb" in q or "scalp" in q:
        engines = multi.get("engines") or {}
        lines = [
            f"• **{name}** ({'ON' if info.get('enabled') else 'OFF'}): {info.get('detail', '')}"
            for name, info in engines.items()
        ]
        return "Here is the live status of all 4 integrated engines:\n\n" + "\n".join(lines)

    if "why" in q and ("trad" in q or "buy" in q or "not" in q or "hold" in q or "stuck" in q):
        reason = gate.get("reason") or "Scanning market"
        return (
            f"Right now the Signal Gate says: **{reason}**.\n\n"
            f"• Active Market: {market['title'] if market else 'Scanning 5m / 15m / 1h / 1d BTC markets'}\n"
            f"• Book: {book.get('book_source', 'Fallback')} | Depth: {int(book.get('ask_depth', 0))}sh (Min: {cfg.min_ask_depth_shares}sh) | Spread: ${book.get('spread', 0):.2f} (Max: ${cfg.max_spread:.2f})\n\n"
            f"{briefing['guidance']}"
        )

    if "demo" in q or "paper" in q or "live" in q or "mode" in q:
        return (
            f"Active mode is **{cfg.run_mode}**.\n\n"
            f"• **DEMO**: Offline instant BTC + orderbook simulator (great for verifying triggers & logs).\n"
            f"• **PAPER**: Live Polymarket US orderbooks & BTC spot feeds with simulated fills ($0 risked).\n"
            f"• **LIVE**: Real orders on Polymarket US using your ZONER API keys (Cash: ${float(acct.get('cash_usd') or 0):.2f})."
        )

    if "log" in q or "audit" in q or "csv" in q:
        counts = bot_state.get("audit_counts") or {}
        return (
            f"Exhaustive Audit Logging is active: **{counts.get('decisions_logged', 0)}** tick decisions and "
            f"**{counts.get('trades_logged', 0)}** trade records saved to SQLite, JSONL, and CSV. "
            f"Use the **Decision Audit Log** tab or the **Export CSV / JSONL** buttons anytime."
        )

    if "last" in q or "trade" in q or "history" in q:
        if not trades:
            return "No trades have been logged in this session yet. Switch to DEMO mode for instant simulated trades or wait for a live signal."
        t = trades[0]
        return (
            f"Most recent trade: **{t.get('strategy', 'SCALP')} {t.get('side')}** on `{t.get('slug')}` at **${float(t.get('price') or 0):.2f}** "
            f"(Stake: ${float(t.get('stake') or 0):.2f}, Mode: {t.get('mode')}, Status: {t.get('status')}, P&L: ${float(t.get('pnl') or 0):+.2f})."
        )

    return f"{briefing['headline']}\n\n{briefing['guidance']}\n\nAsk me about: the 4 engines, why it isn't trading, DEMO vs PAPER vs LIVE mode, audit logs, or your last trade."
