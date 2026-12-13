"""Selective momentum bot for the make.fun Pump.fun Paper Sprint.

The replay gives this bot a hello, then one batch per slot.  It buys only
young curves with broad buy-led flow, keeps each stake small beside the
10 SOL bankroll, cuts failed momentum, and trails a runner.  A late,
smaller-stake fallback exists only to protect the 20-coin round-trip
guardrail if the selective lane has been too quiet.

Deterministic and standard-library only.  Paper orders only: the house
harness simulates every fill.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
MIN_ROUND_TRIP = 10_000_000  # 0.01 SOL, the guardrail minimum buy
TX_FEE_ESTIMATE = 105_000

# Entry lane.  Reserves are in SOL; windows are in seconds.  The first
# ninety seconds of a launch are mostly noise, so the bot waits, then
# demands a curve that already holds 10-25 SOL of real reserve and broad
# buy-led flow.  Qualifying signals are rare, so they are sized up to the
# harness cap of 1% of real reserve instead of spread thin.
MIN_AGE = 90
MAX_AGE = 3_600
MIN_RESERVE = 10.0
MAX_RESERVE = 25.0
MIN_BUY_VOLUME_60 = 0.8
MIN_UNIQUE_BUYERS_60 = 8
MIN_BUY_SELL_RATIO_60 = 2.4
MIN_MOMENTUM_60 = 1.04
MAX_MOMENTUM_60 = 2.10
MAX_STAKE = 0.25
STAKE_BASE = 0.10
STAKE_SCORE_SCALE = 0.01
MIN_BUY_VOLUME_15 = 0.5
MIN_UNIQUE_BUYERS_15 = 2
MAX_TOP_HOLDER_SHARE = 0.38
MAX_PRIMARY_ENTRIES = 90

# Exit lane, measured as estimated net value divided by all-in entry cost.
# Take the 35% win when it is offered; most runners that stall there give
# it back.  Cut at -10% and let the trailing stop guard a smaller gain.
STOP_RATIO = 0.90
TAKE_PROFIT_RATIO = 1.35
TRAIL_ACTIVATION = 1.10
TRAIL_DRAWDOWN = 0.14
SOFT_TIME_STOP = 480
HARD_TIME_STOP = 1_200
FLOW_EXIT_RATIO = 1.6

# Guardrail lane.  It trades smaller and leaves sooner; its job is breadth
# across at least 20 coins, not conviction.  It stays out of the way until
# the selective lane has had three and a half hours to work.
RELAXED_MIN_RESERVE = 2.5
RELAXED_MIN_BUY_VOLUME_60 = 0.55
RELAXED_MIN_UNIQUE_BUYERS_60 = 5
RELAXED_MIN_BUY_SELL_RATIO_60 = 1.9
PRESSURE_1_TIME = 9_000
PRESSURE_1_COVERED = 6
PRESSURE_2_TIME = 12_600
PRESSURE_2_COVERED = 18
FALLBACK_STAKE = 0.02
FALLBACK_STOP_RATIO = 0.89
FALLBACK_TAKE_PROFIT_RATIO = 1.10
FALLBACK_SOFT_TIME_STOP = 180
FALLBACK_HARD_TIME_STOP = 420


def event_time(event):
    """Block time as an int, tolerating the protocol's string timestamps."""
    value = event.get("block_time", event.get("timestamp", 0))
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


class MintInfo:
    __slots__ = (
        "mint",
        "creator",
        "created_at",
        "first_seen_at",
        "last_trade_at",
        "trades",
        "creator_sold",
        "creator_buy_sol",
        "peak_price",
        "peak_reserve",
        "net_tokens_by_user",
        "attempts",
        "last_attempt_at",
    )

    def __init__(self, mint, creator, created_at):
        self.mint = mint
        self.creator = creator
        self.created_at = created_at
        self.first_seen_at = created_at
        self.last_trade_at = created_at
        self.trades = deque()  # (time, is_buy, sol, user, price)
        self.creator_sold = False
        self.creator_buy_sol = 0.0
        self.peak_price = 0.0
        self.peak_reserve = 0.0
        self.net_tokens_by_user = {}
        self.attempts = 0
        self.last_attempt_at = -10**9


class Entry:
    __slots__ = (
        "mint",
        "decided_at",
        "filled_at",
        "stake_lamports",
        "entry_price",
        "peak_ratio",
        "fallback",
        "creator_sold_at_entry",
    )

    def __init__(self, mint, decided_at, stake_lamports, entry_price, fallback, creator_sold):
        self.mint = mint
        self.decided_at = decided_at
        self.filled_at = None
        self.stake_lamports = stake_lamports
        self.entry_price = entry_price
        self.peak_ratio = 1.0
        self.fallback = fallback
        self.creator_sold_at_entry = creator_sold


class SharpestSprint:
    def __init__(self):
        self.infos = {}
        self.entries = {}
        self.traded_mints = set()
        self.closed_round_trips = set()
        self.primary_entries = 0
        self.started_at = None
        self.now = 0
        self.realized_lamports = 0

    # -- state intake -----------------------------------------------------
    def info_for(self, mint, creator="", created_at=0):
        info = self.infos.get(mint)
        if info is None:
            info = MintInfo(mint, creator, created_at or self.now)
            self.infos[mint] = info
        elif creator and not info.creator:
            info.creator = creator
        return info

    def absorb_events(self, batch):
        traded = []
        seen = set()
        for event in batch.get("events", []):
            when = event_time(event)
            if when:
                self.now = max(self.now, when)
                if self.started_at is None:
                    self.started_at = when
            mint = event.get("mint")
            if not mint:
                continue
            kind = event.get("event")
            if kind == "CreateEvent":
                info = self.info_for(mint, event.get("creator", ""), when)
                info.created_at = when or info.created_at
                info.first_seen_at = when or info.first_seen_at
            elif kind == "TradeEvent":
                info = self.info_for(mint, event.get("creator", ""), when)
                sol = int(event.get("quote_amount", "0")) / LAMPORTS
                tokens = int(event.get("token_amount", "0"))
                is_buy = bool(event.get("is_buy"))
                user = event.get("user", "")
                vq = int(event.get("virtual_quote_reserves", "0"))
                vt = int(event.get("virtual_token_reserves", "0"))
                price = vq / vt if vt else 0.0
                reserve = int(event.get("real_quote_reserves", "0")) / LAMPORTS
                info.last_trade_at = when or info.last_trade_at
                info.peak_price = max(info.peak_price, price)
                info.peak_reserve = max(info.peak_reserve, reserve)
                info.trades.append((when, is_buy, sol, user, price))
                while info.trades and when - info.trades[0][0] > 900:
                    info.trades.popleft()
                if user:
                    delta = tokens if is_buy else -tokens
                    info.net_tokens_by_user[user] = info.net_tokens_by_user.get(user, 0) + delta
                if info.creator and user == info.creator:
                    if is_buy:
                        info.creator_buy_sol += sol
                    else:
                        info.creator_sold = True
                if mint not in seen:
                    seen.add(mint)
                    traded.append(mint)
        return traded

    def absorb_fills(self, batch):
        for fill in batch.get("fills", []):
            mint = fill.get("mint")
            entry = self.entries.get(mint)
            if entry is None:
                continue
            if fill.get("side") == "buy":
                if fill.get("status") == "filled":
                    entry.filled_at = self.now
                    entry.stake_lamports = int(fill.get("quote_lamports", entry.stake_lamports))
                    self.traded_mints.add(mint)
                elif fill.get("status") in ("rejected", "failed"):
                    # A refused buy paid nothing (rejected) or only the tx fee
                    # (failed).  Forget the attempt so a still-valid signal
                    # can be retried once, after a cooldown.
                    del self.entries[mint]
            elif fill.get("side") == "sell" and fill.get("status") == "filled":
                if entry.stake_lamports >= MIN_ROUND_TRIP:
                    self.closed_round_trips.add(mint)
                del self.entries[mint]

    # -- measurements -----------------------------------------------------
    def window(self, info, seconds):
        buy_sol = 0.0
        sell_sol = 0.0
        buyers = set()
        sellers = set()
        oldest_price = 0.0
        cutoff = self.now - seconds
        for when, is_buy, sol, user, price in reversed(info.trades):
            if when < cutoff:
                break
            oldest_price = price
            if is_buy:
                buy_sol += sol
                if user:
                    buyers.add(user)
            else:
                sell_sol += sol
                if user:
                    sellers.add(user)
        return buy_sol, sell_sol, buyers, sellers, oldest_price

    def top_holder_share(self, info):
        positive = [value for value in info.net_tokens_by_user.values() if value > 0]
        total = sum(positive)
        if total <= 0:
            return 0.0
        return max(positive) / total

    def elapsed(self):
        if self.started_at is None:
            return 0
        return max(0, self.now - self.started_at)

    def guardrail_pressure(self):
        """0 = selective, 1 = relaxed, 2 = late fallback for the 20 coins."""
        covered = len(self.closed_round_trips | set(self.entries))
        elapsed = self.elapsed()
        if elapsed > PRESSURE_2_TIME and covered < PRESSURE_2_COVERED:
            return 2
        if elapsed > PRESSURE_1_TIME and covered < PRESSURE_1_COVERED:
            return 1
        if elapsed > 16_200 and covered < 21:
            return 2
        return 0

    def estimated_equity(self, state):
        equity = state.cash
        for mint, holding in state.positions.items():
            entry = self.entries.get(mint)
            curve = state.curves.get(mint)
            if entry is not None and curve is not None:
                equity += int(entry.stake_lamports * self.value_ratio(entry, curve))
            else:
                equity += holding.cost_lamports
        return equity

    def value_ratio(self, entry, curve):
        """Estimated net exit value over all-in cost, from recorded price.

        Curve fees on both sides cost about 2.5% together, so a flat
        recorded price is already a small loss; the tx fees are added
        against the actual stake.
        """
        price = price_of(curve)
        if not price or not entry.entry_price:
            return 1.0
        gross = price / entry.entry_price
        net = gross * 0.975
        net -= (2 * TX_FEE_ESTIMATE) / max(entry.stake_lamports, 1)
        return max(net, 0.0)

    # -- entries ----------------------------------------------------------
    def candidate(self, state, mint, pressure):
        info = self.infos.get(mint)
        curve = state.curves.get(mint)
        if info is None or curve is None or curve.complete:
            return None
        if mint in self.entries or mint in self.traded_mints:
            return None
        if info.attempts >= 2 or self.now - info.last_attempt_at < 90:
            return None
        if info.creator_sold:
            return None

        reserve = curve.real_quote_reserves / LAMPORTS
        age = self.now - info.created_at if info.created_at else 0
        buy60, sell60, buyers60, sellers60, old_price60 = self.window(info, 60)
        buy15, sell15, buyers15, _sellers15, _old15 = self.window(info, 15)
        price = price_of(curve)
        momentum60 = price / old_price60 if old_price60 else 1.0
        ratio60 = buy60 / (sell60 + 0.01)
        top_share = self.top_holder_share(info)

        if pressure == 2:
            # Guardrail lane: still demand live, broad buying, but accept a
            # much smaller reserve and stake.  This is insurance, not alpha.
            if not (10 <= age <= 7_200 and reserve >= 1.2):
                return None
            if buy60 < 0.25 or len(buyers60) < 3 or ratio60 < 1.2:
                return None
            if not (0.92 <= momentum60 <= 2.6):
                return None
            stake_sol = FALLBACK_STAKE
            score = len(buyers60) + buy60
            return score, stake_sol, price

        min_reserve = MIN_RESERVE if pressure == 0 else RELAXED_MIN_RESERVE
        min_volume = MIN_BUY_VOLUME_60 if pressure == 0 else RELAXED_MIN_BUY_VOLUME_60
        min_buyers = MIN_UNIQUE_BUYERS_60 if pressure == 0 else RELAXED_MIN_UNIQUE_BUYERS_60
        min_ratio = MIN_BUY_SELL_RATIO_60 if pressure == 0 else RELAXED_MIN_BUY_SELL_RATIO_60
        if not (MIN_AGE <= age <= MAX_AGE):
            return None
        if not (min_reserve <= reserve <= MAX_RESERVE):
            return None
        if buy60 < min_volume or len(buyers60) < min_buyers:
            return None
        if ratio60 < min_ratio:
            return None
        if not (MIN_MOMENTUM_60 <= momentum60 <= MAX_MOMENTUM_60):
            return None
        # Flow must still be alive in the last seconds, not only in the
        # first half of the minute, and one wallet must not be the market.
        if buy15 < MIN_BUY_VOLUME_15 or len(buyers15) < MIN_UNIQUE_BUYERS_15 or sell15 > buy15 * 1.5:
            return None
        if top_share > MAX_TOP_HOLDER_SHARE:
            return None
        if info.peak_price and price < info.peak_price * 0.72:
            return None
        if len(sellers60) > len(buyers60) * 1.2:
            return None

        score = (
            min(len(buyers60), 24) * 1.4
            + min(buy60, 6.0) * 3.0
            + min(ratio60, 8.0) * 1.5
            + min(max(momentum60 - 1.0, 0.0), 0.8) * 18.0
            + min(reserve, 40.0) * 0.12
        )
        stake_sol = STAKE_BASE + min(max(score - 28.0, 0.0), 55.0) * STAKE_SCORE_SCALE
        stake_sol = min(stake_sol, MAX_STAKE)
        return score, stake_sol, price

    def entry_orders(self, state, traded, pressure):
        if self.primary_entries >= MAX_PRIMARY_ENTRIES and pressure == 0:
            return []
        slots = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        if slots <= 0:
            return []
        # Keep one slot free in the selective lane so a better signal is
        # never locked out by four mediocre ones.
        if pressure == 0:
            slots = min(slots, max(0, 4 - state.committed_position_count()))
        if slots <= 0:
            return []

        equity = self.estimated_equity(state)
        if equity < 9_450_000_000 and pressure == 0:
            return []  # protect the bankroll; fallback stakes are tiny

        ranked = []
        for mint in traded:
            found = self.candidate(state, mint, pressure)
            if found is not None:
                ranked.append((found[0], mint, found[1], found[2]))
        ranked.sort(key=lambda row: (-row[0], row[1]))

        orders = []
        free_cash = state.free_cash_lamports()
        for _score, mint, stake_sol, price in ranked[:slots]:
            cap = state.max_buy_lamports(mint)
            stake = int(stake_sol * LAMPORTS)
            stake = min(stake, cap)
            if pressure == 2:
                if stake < MIN_ROUND_TRIP:
                    continue
            elif stake < 18_000_000:
                continue
            if stake + TX_FEE_ESTIMATE > free_cash - 250_000_000:
                continue
            info = self.infos[mint]
            info.attempts += 1
            info.last_attempt_at = self.now
            self.entries[mint] = Entry(
                mint, self.now, stake, price, pressure == 2, info.creator_sold
            )
            if pressure == 0:
                self.primary_entries += 1
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": stake,
                    "max_slippage_bps": 700 if pressure < 2 else 900,
                }
            )
            free_cash -= stake + TX_FEE_ESTIMATE
        return orders

    # -- exits ------------------------------------------------------------
    def exit_orders(self, state):
        orders = []
        pending_mints = {p.order["mint"] for p in state.pending.values()}
        for mint, holding in sorted(state.positions.items()):
            if mint in pending_mints or holding.token_amount <= 0:
                continue
            entry = self.entries.get(mint)
            curve = state.curves.get(mint)
            if entry is None or curve is None or curve.complete:
                continue
            ratio = self.value_ratio(entry, curve)
            entry.peak_ratio = max(entry.peak_ratio, ratio)
            held_for = self.now - (entry.filled_at or entry.decided_at)
            info = self.infos.get(mint)

            stop = FALLBACK_STOP_RATIO if entry.fallback else STOP_RATIO
            take = FALLBACK_TAKE_PROFIT_RATIO if entry.fallback else TAKE_PROFIT_RATIO
            soft_stop = FALLBACK_SOFT_TIME_STOP if entry.fallback else SOFT_TIME_STOP
            hard_stop = FALLBACK_HARD_TIME_STOP if entry.fallback else HARD_TIME_STOP
            if entry.peak_ratio >= 1.30 and ratio >= 1.15:
                hard_stop = 2_700  # a real runner earns more time

            sell = False
            if ratio <= stop or ratio >= take:
                sell = True
            elif entry.peak_ratio >= TRAIL_ACTIVATION and ratio <= entry.peak_ratio * (1 - TRAIL_DRAWDOWN):
                sell = True
            elif held_for >= hard_stop:
                sell = True
            elif held_for >= soft_stop and ratio < 1.03:
                sell = True
            elif info is not None and held_for >= 45:
                buy60, sell60, _b, _s, _p = self.window(info, 60)
                if sell60 > buy60 * FLOW_EXIT_RATIO and ratio < 1.08:
                    sell = True
                elif info.creator_sold and not entry.creator_sold_at_entry and ratio < 1.20:
                    sell = True

            if sell:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": holding.token_amount,
                        "max_slippage_bps": 1_200,
                    }
                )
        return orders

    def on_batch(self, state, batch):
        traded = self.absorb_events(batch)
        self.absorb_fills(batch)
        orders = self.exit_orders(state)
        # Do not open a new position in the same reply that closes one:
        # the closing mint still counts against the position cap until
        # its fill lands, and a quieter reply is easier to reason about.
        if not orders:
            orders = self.entry_orders(state, traded, self.guardrail_pressure())
        return orders[: state.hello["caps"]["max_orders_per_batch"]]


BOT = SharpestSprint()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
