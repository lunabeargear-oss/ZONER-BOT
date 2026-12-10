"""Unified 4-Engine Strategy Evaluator + Realistic Demo Market Simulator (v21.1).

Fixes:
- Strict sweet-spot entry price filters (0.35-0.78 for directional scalps) so
  MOMENTUM_KELLY never buys crashing $0.09-$0.25 lottery contracts.
- Smooth, realistic BTC drift & orderbook lag in DemoMarketSimulator (no wild
  0.62 -> 0.18 teleportation in 5 seconds).
"""

from __future__ import annotations

import math
import time
from typing import Any


class DemoMarketSimulator:
    """Realistic smooth-drift BTC + Polymarket US orderbook simulator."""

    def __init__(self, start_btc: float = 96500.0) -> None:
        self.start_btc = start_btc
        self.strike_price = start_btc
        self.current_spot = start_btc
        self.prev_fair = 0.50
        self.tick = 0

    def next_tick(self, target_tf: str = "all") -> tuple[float, dict, dict, dict]:
        self.tick += 1
        now = time.time()

        # Smooth multi-sine trend (~$15-$35 per tick) instead of violent jumps
        delta_step = (
            math.sin(self.tick * 0.22) * 18.0
            + math.cos(self.tick * 0.09) * 14.0
        )
        # Gentle mean reversion so demo stays tradable across windows
        reversion = (self.strike_price - self.current_spot) * 0.06
        self.current_spot = round(self.current_spot + delta_step + reversion, 2)

        sec_left = max(25, 300 - ((self.tick * 6) % 270))
        if sec_left >= 294:
            self.strike_price = self.current_spot

        tf = target_tf if target_tf in ("5m", "15m", "1h", "1d") else "5m"

        z = (self.current_spot - self.strike_price) / max(45.0, math.sqrt(sec_left) * 5.2)
        fair_up = max(0.18, min(0.82, 1.0 / (1.0 + math.exp(-z * 1.45))))

        # Realistic 1-tick orderbook lag (book trails fair value smoothly)
        quoted_mid = round(self.prev_fair * 0.65 + fair_up * 0.35, 3)
        self.prev_fair = fair_up
        spread = 0.02

        up_bid = round(max(0.10, min(0.88, quoted_mid - spread / 2)), 2)
        up_ask = round(max(up_bid + 0.02, min(0.90, quoted_mid + spread / 2)), 2)
        down_bid = round(max(0.10, 1.0 - up_ask), 2)
        down_ask = round(min(0.90, 1.0 - up_bid), 2)

        # Occasional brief YES+NO spread inconsistency (< $0.96 combined ask)
        if self.tick % 18 == 0:
            up_ask = 0.46
            down_ask = 0.48
            up_bid = 0.44
            down_bid = 0.46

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
        offset = self.current_spot - self.strike_price
        bias = "UP" if offset > 20 else ("DOWN" if offset < -20 else "FLAT")
        chg = round((offset / self.strike_price) * 100.0, 3)
        rsi = round(max(28.0, min(72.0, 50.0 + (offset / 10.0))), 1)
        matrix = {
            "5m": {"change_pct": chg, "range_pct": 0.18, "rsi": rsi, "bias": bias},
            "15m": {"change_pct": round(chg * 0.75, 3), "range_pct": 0.34, "rsi": rsi, "bias": bias},
            "1h": {"change_pct": round(chg * 0.45, 3), "range_pct": 0.65, "rsi": 52.0, "bias": bias},
            "1d": {"change_pct": 0.35, "range_pct": 1.60, "rsi": 54.0, "bias": "UP"},
            "confluence": {
                "up_votes": 4 if bias == "UP" else (1 if bias == "DOWN" else 2),
                "down_votes": 3 if bias == "DOWN" else 0,
                "direction": bias if bias != "FLAT" else "NEUTRAL",
                "agreement_pct": 100.0 if bias == "UP" else (75.0 if bias == "DOWN" else 50.0),
            },
        }
        return self.current_spot, market, book, matrix


def estimate_fair_up_prob(spot: float, strike_price: float, seconds_left: float) -> float:
    delta = spot - strike_price
    vol_scale = max(40.0, math.sqrt(max(seconds_left, 5.0)) * 5.0)
    z = delta / vol_scale
    prob = 1.0 / (1.0 + math.exp(-z * 1.45))
    return max(0.05, min(0.95, prob))


def evaluate_all_engines(
    *,
    cfg: Any,
    spot: float,
    market: dict | None,
    book: dict,
    signal: dict,
    window_strike: float,
) -> dict[str, Any]:
    """Runs all 4 strategies with strict entry-price & fair-value alignment."""
    fee_rate = float(getattr(cfg, "estimated_taker_fee_rate", 0.015))
    min_edge = float(getattr(cfg, "min_ev_edge", 0.03))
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

    # 1. ARB_SPREAD (UP_ASK + DOWN_ASK < $1.00 after fees)
    combined_ask = round(up_ask + down_ask, 4)
    arb_fee = combined_ask * fee_rate
    arb_net_edge = round(1.0 - combined_ask - arb_fee, 4)
    arb_ready = bool(cfg.enable_arb_spread) and (arb_net_edge >= min_edge)
    arb_side = "UP" if up_ask <= down_ask else "DOWN"
    arb_entry = up_ask if arb_side == "UP" else down_ask
    engines["ARB_SPREAD"] = {
        "enabled": bool(cfg.enable_arb_spread),
        "ready": arb_ready,
        "side": arb_side,
        "net_edge": arb_net_edge,
        "fair_prob": round(min(0.95, arb_entry + arb_net_edge + arb_fee), 3),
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
            if fp >= 0.82 and 0.70 <= ask <= 0.92 and edge >= min_edge:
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

    # 3. DISLOCATION_SCALP (Sweet-spot $0.35-$0.78 only — avoids crashing lottery tickets)
    dis_best: dict[str, Any] | None = None
    pct_from_strike = (spot - window_strike) / window_strike if window_strike > 0 else 0.0
    if spread <= max_spread and (abs(pct_from_strike) >= 0.0003 or sec_left <= 90.0):
        for side, fp, ask in (("UP", fair_up, up_ask), ("DOWN", fair_down, down_ask)):
            if not (0.35 <= ask <= 0.78):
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

    # 4. MOMENTUM_KELLY (Strict $0.35-$0.78 price band + must agree with fair_prob >= 0.48)
    m_side = str(signal.get("side") or "UP")
    m_ask = up_ask if m_side == "UP" else down_ask
    m_fair = fair_up if m_side == "UP" else fair_down
    m_pwin = min(float(signal.get("p_win") or 0.5), m_fair + 0.06)
    m_edge = round(m_pwin - m_ask - (m_ask * fee_rate), 4)
    m_move = float(signal.get("abs_move") or 0.0)
    m_ready = (
        bool(cfg.enable_momentum_kelly)
        and (0.35 <= m_ask <= 0.78)
        and (m_fair >= 0.48)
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
        "detail": f"Score {m_pwin*100:.0f}% ({m_side} @ ${m_ask:.2f}) | Net +EV {m_edge*100:+.1f}%",
    }
    if m_ready:
        candidates.append({
            "strategy": "MOMENTUM_KELLY",
            "side": m_side,
            "entry_price": m_ask,
            "fair_prob": round(m_pwin, 3),
            "net_edge": m_edge,
            "reason": f"MOMENTUM_KELLY: {m_side} {m_pwin*100:.0f}% @ ${m_ask:.2f} (+{m_edge*100:.1f}% net EV)",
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
