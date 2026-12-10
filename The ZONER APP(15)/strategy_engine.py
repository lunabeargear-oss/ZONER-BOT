"""Unified 4-Engine Strategy Evaluator + Built-in Demo Market Simulator.

Combines:
1. ARB_SPREAD        : Intra-market UP+DOWN combined ask < $1.00 after fees
2. DISLOCATION_SCALP : Sharp BTC spot rise/dip outrunning Polymarket US orderbook
3. CONVERGENCE_SNIPE : Late-window (20-65s) high-confidence residual edge
4. MOMENTUM_KELLY    : Classic ZONER multi-timeframe momentum + fractional Kelly
"""

from __future__ import annotations

import math
import time
from typing import Any


class DemoMarketSimulator:
    """Offline realistic BTC + Polymarket US orderbook simulator for DEMO mode."""

    def __init__(self, start_btc: float = 96500.0) -> None:
        self.start_btc = start_btc
        self.strike_price = start_btc
        self.tick = 0

    def next_tick(self, target_tf: str = "all") -> tuple[float, dict, dict, dict]:
        self.tick += 1
        now = time.time()

        # Deterministic wave + sharp micro-impulses (high rises & low dips)
        wave = math.sin(self.tick * 0.55) * 52.0 + math.cos(self.tick * 1.15) * 28.0
        if self.tick % 7 == 0:
            wave += 125.0  # Sharp spike
        elif self.tick % 11 == 0:
            wave -= 130.0  # Sharp dip

        spot = round(self.strike_price + wave, 2)
        sec_left = max(18, 300 - ((self.tick * 17) % 275))
        tf = target_tf if target_tf in ("5m", "15m", "1h", "1d") else "5m"

        z = (spot - self.strike_price) / max(35.0, math.sqrt(sec_left) * 4.5)
        fair_up = 1.0 / (1.0 + math.exp(-z * 1.65))

        # Orderbook lag during fast BTC impulses
        lag = -0.075 if abs(wave) > 90.0 else -0.02
        quoted_mid = max(0.08, min(0.92, fair_up + (lag if wave > 0 else -lag)))
        spread = 0.02

        up_bid = round(max(0.02, quoted_mid - spread / 2), 2)
        up_ask = round(min(0.98, quoted_mid + spread / 2), 2)
        down_bid = round(max(0.02, 1.0 - up_ask), 2)
        down_ask = round(min(0.98, 1.0 - up_bid), 2)

        # Periodic YES+NO inconsistency (< $0.95 combined ask)
        if self.tick % 9 == 0:
            up_ask = 0.46
            down_ask = 0.48
            up_bid = 0.44
            down_bid = 0.46
            spread = 0.02

        market = {
            "slug": f"cpc-btc-updown-{tf}-demo",
            "title": f"Bitcoin Up or Down ({tf.upper()} Demo Replay)",
            "timeframe": tf,
            "end_ts": now + sec_left,
            "seconds_left": sec_left,
            "strike_price": self.strike_price,
        }
        book = {
            "up_ask": up_ask,
            "up_bid": up_bid,
            "down_ask": down_ask,
            "down_bid": down_bid,
            "spread": round(max(0.0, up_ask - up_bid), 4),
            "ask_depth": 420.0,
            "bid_depth": 395.0,
            "book_source": "Demo Sim Book",
        }
        bias = "UP" if wave > 18 else ("DOWN" if wave < -18 else "FLAT")
        chg = round((wave / self.strike_price) * 100.0, 3)
        rsi = round(max(22.0, min(78.0, 50.0 + (wave / 8.0))), 1)
        matrix = {
            "5m": {"change_pct": chg, "range_pct": 0.24, "rsi": rsi, "bias": bias},
            "15m": {"change_pct": round(chg * 0.8, 3), "range_pct": 0.41, "rsi": rsi, "bias": bias},
            "1h": {"change_pct": round(chg * 0.5, 3), "range_pct": 0.72, "rsi": 52.0, "bias": bias},
            "1d": {"change_pct": 0.42, "range_pct": 1.85, "rsi": 55.0, "bias": "UP"},
            "confluence": {
                "up_votes": 4 if bias == "UP" else (1 if bias == "DOWN" else 2),
                "down_votes": 3 if bias == "DOWN" else 0,
                "direction": bias if bias != "FLAT" else "NEUTRAL",
                "agreement_pct": 100.0 if bias == "UP" else (75.0 if bias == "DOWN" else 50.0),
            },
        }
        return spot, market, book, matrix


def estimate_fair_up_prob(spot: float, strike_price: float, seconds_left: float) -> float:
    delta = spot - strike_price
    vol_scale = max(30.0, math.sqrt(max(seconds_left, 5.0)) * 4.5)
    z = delta / vol_scale
    prob = 1.0 / (1.0 + math.exp(-z * 1.65))
    return max(0.02, min(0.98, prob))


def evaluate_all_engines(
    *,
    cfg: Any,
    spot: float,
    market: dict | None,
    book: dict,
    signal: dict,
    window_strike: float,
) -> dict[str, Any]:
    """Runs all 4 strategies and returns individual telemetry + best candidate."""
    fee_rate = float(getattr(cfg, "estimated_taker_fee_rate", 0.015))
    min_edge = float(getattr(cfg, "min_ev_edge", 0.025))
    max_spread = float(getattr(cfg, "max_spread", 0.06))

    up_ask = float(book.get("up_ask") or 0.52)
    down_ask = float(book.get("down_ask") or 0.52)
    spread = float(book.get("spread") or 0.04)
    sec_left = float(market.get("seconds_left") or 300.0) if market else 300.0
    tf = str(market.get("timeframe") or "5m") if market else "5m"

    fair_up = estimate_fair_up_prob(spot, window_strike or spot, sec_left)
    fair_down = 1.0 - fair_up

    engines: dict[str, dict[str, Any]] = {}
    candidates: list[dict[str, Any]] = []

    # 1. ARB_SPREAD (Inconsistency scanner: UP_ASK + DOWN_ASK < $1.00 - fees)
    combined_ask = round(up_ask + down_ask, 4)
    arb_fee = combined_ask * fee_rate
    arb_net_edge = round(1.0 - combined_ask - arb_fee, 4)
    arb_ready = bool(cfg.enable_arb_spread) and (arb_net_edge >= min_edge)
    # Pick cheaper leg or primary side for Polymarket US single-leg IOC execution
    arb_side = "UP" if up_ask <= down_ask else "DOWN"
    arb_entry = up_ask if arb_side == "UP" else down_ask
    engines["ARB_SPREAD"] = {
        "enabled": bool(cfg.enable_arb_spread),
        "ready": arb_ready,
        "side": arb_side,
        "net_edge": arb_net_edge,
        "fair_prob": round(1.0 - combined_ask + arb_entry, 3),
        "entry_price": arb_entry,
        "detail": f"UP+DN ask = ${combined_ask:.3f} (net arb {arb_net_edge*100:+.1f}%)",
    }
    if arb_ready:
        candidates.append({
            "strategy": "ARB_SPREAD",
            "side": arb_side,
            "entry_price": arb_entry,
            "fair_prob": min(0.95, arb_entry + arb_net_edge + arb_fee),
            "net_edge": arb_net_edge,
            "reason": f"ARB_SPREAD: combined ask ${combined_ask:.3f} < $1.00 (+{arb_net_edge*100:.1f}% net)",
        })

    # 2. CONVERGENCE_SNIPE (Late-window 20-65s high-confidence residual edge)
    conv_best: dict[str, Any] | None = None
    if tf in ("5m", "15m") and 20.0 <= sec_left <= 65.0 and spread <= max_spread:
        for side, fp, ask in (("UP", fair_up, up_ask), ("DOWN", fair_down, down_ask)):
            edge = round(fp - ask - (ask * fee_rate), 4)
            if fp >= 0.85 and 0.70 <= ask <= 0.93 and edge >= min_edge:
                if conv_best is None or edge > conv_best["net_edge"]:
                    conv_best = {
                        "strategy": "CONVERGENCE_SNIPE",
                        "side": side,
                        "entry_price": ask,
                        "fair_prob": round(fp, 3),
                        "net_edge": edge,
                        "reason": f"CONVERGENCE_SNIPE ({int(sec_left)}s left): {side} fair {fp*100:.0f}% vs ${ask:.2f}",
                    }
    conv_ready = bool(cfg.enable_convergence_snipe) and (conv_best is not None)
    engines["CONVERGENCE_SNIPE"] = {
        "enabled": bool(cfg.enable_convergence_snipe),
        "ready": conv_ready,
        "side": conv_best["side"] if conv_best else ("UP" if fair_up >= 0.5 else "DOWN"),
        "net_edge": conv_best["net_edge"] if conv_best else 0.0,
        "fair_prob": round(max(fair_up, fair_down), 3),
        "entry_price": conv_best["entry_price"] if conv_best else (up_ask if fair_up >= 0.5 else down_ask),
        "detail": (
            conv_best["reason"]
            if conv_best
            else f"Waiting for final 20-65s window ({int(sec_left)}s left, max fair {max(fair_up, fair_down)*100:.0f}%)"
        ),
    }
    if conv_ready and conv_best:
        candidates.append(conv_best)

    # 3. DISLOCATION_SCALP (Spot rise/dip vs stale orderbook)
    dis_best: dict[str, Any] | None = None
    pct_from_strike = (spot - window_strike) / window_strike if window_strike > 0 else 0.0
    if spread <= max_spread and (abs(pct_from_strike) >= 0.0003 or sec_left <= 90.0):
        for side, fp, ask in (("UP", fair_up, up_ask), ("DOWN", fair_down, down_ask)):
            if not (0.15 <= ask <= 0.85):
                continue
            edge = round(fp - ask - (ask * fee_rate), 4)
            if edge >= min_edge:
                if dis_best is None or edge > dis_best["net_edge"]:
                    dis_best = {
                        "strategy": "DISLOCATION_SCALP",
                        "side": side,
                        "entry_price": ask,
                        "fair_prob": round(fp, 3),
                        "net_edge": edge,
                        "reason": f"DISLOCATION_SCALP: BTC {pct_from_strike*100:+.2f}% vs strike, {side} fair {fp*100:.0f}% vs ${ask:.2f}",
                    }
    dis_ready = bool(cfg.enable_dislocation_scalp) and (dis_best is not None)
    engines["DISLOCATION_SCALP"] = {
        "enabled": bool(cfg.enable_dislocation_scalp),
        "ready": dis_ready,
        "side": dis_best["side"] if dis_best else ("UP" if fair_up >= 0.5 else "DOWN"),
        "net_edge": dis_best["net_edge"] if dis_best else round(max(fair_up - up_ask, fair_down - down_ask) - 0.01, 4),
        "fair_prob": round(fair_up if fair_up >= 0.5 else fair_down, 3),
        "entry_price": dis_best["entry_price"] if dis_best else (up_ask if fair_up >= 0.5 else down_ask),
        "detail": (
            dis_best["reason"]
            if dis_best
            else f"BTC {pct_from_strike*100:+.3f}% vs strike | fair UP {fair_up*100:.0f}% vs ask ${up_ask:.2f}"
        ),
    }
    if dis_ready and dis_best:
        candidates.append(dis_best)

    # 4. MOMENTUM_KELLY (Original ZONER-BOT multi-timeframe momentum + Kelly)
    m_side = str(signal.get("side") or "UP")
    m_ask = up_ask if m_side == "UP" else down_ask
    m_pwin = float(signal.get("p_win") or 0.5)
    m_edge = round(m_pwin - m_ask - (m_ask * fee_rate), 4)
    m_move = float(signal.get("abs_move") or 0.0)
    m_ready = (
        bool(cfg.enable_momentum_kelly)
        and spread <= max_spread
        and m_move >= float(cfg.min_spot_move_pct)
        and m_pwin >= float(cfg.predictor_min_score)
        and m_edge >= min_edge
    )
    engines["MOMENTUM_KELLY"] = {
        "enabled": bool(cfg.enable_momentum_kelly),
        "ready": m_ready,
        "side": m_side,
        "net_edge": m_edge,
        "fair_prob": round(m_pwin, 3),
        "entry_price": m_ask,
        "detail": f"Score {m_pwin*100:.0f}% ({m_side}) | Move {signal.get('move_pct', 0)*100:+.3f}% | Net +EV {m_edge*100:+.1f}%",
    }
    if m_ready:
        candidates.append({
            "strategy": "MOMENTUM_KELLY",
            "side": m_side,
            "entry_price": m_ask,
            "fair_prob": round(m_pwin, 3),
            "net_edge": m_edge,
            "reason": f"MOMENTUM_KELLY: {m_side} {m_pwin*100:.0f}% score (+{m_edge*100:.1f}% net EV)",
        })

    best = max(candidates, key=lambda c: c["net_edge"]) if candidates else None
    return {
        "fair_up": round(fair_up, 4),
        "fair_down": round(fair_down, 4),
        "window_strike": round(window_strike or spot, 2),
        "pct_from_strike": round(pct_from_strike * 100.0, 4),
        "combined_ask": combined_ask,
        "engines": engines,
        "best_candidate": best,
    }
