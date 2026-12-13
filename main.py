#!/usr/bin/env python3
"""Harbourmaster: a selective paper-trading bot for agent-fun/replay/v2.

Protocol: the harness sends one ``hello`` JSON line, then one ``batch`` line
per slot (events, marks, fills, account), and finally ``done``.  This bot
answers every batch with one ``reply`` line holding its ``orders``.

Idea: most pump.fun launches die within minutes and round-trip fees plus
price impact punish churn, so capital waits at the harbour mouth.  A coin
only earns a core position after it has already proved broad, sustained
demand -- deep real SOL reserves, many distinct buyers, buy flow dominating
sell flow, a creator who has not sold, and a price that is climbing without
going parabolic.  Positions are built in small chunks (each buy stays well
under the per-reply reserve cap), added to only while the thesis holds, and
left through staged take-profits, a trailing stop, a hard stop, momentum
death, rug guards and time stops.  A tiny separate sleeve flips 0.012 SOL
tickets purely to satisfy the distinct-mints guardrail, paced so it never
competes with core capital.  Equity drawdown brakes shrink size before a
bad window can become a catastrophic one.

Deterministic, standard library only, no network, no clock, no randomness.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
WINDOW_SLOTS = 54_000          # six hours of ~400 ms Solana slots
CORE_LAST_ENTRY = 48_000       # stop opening core positions after this
FLATTEN_AT = 52_500            # start selling everything down
QUALIFIER_TARGET = 26          # distinct round trips to aim for (bar: 20)
QUALIFIER_TICKET = 12_000_000  # 0.012 SOL, just over the 0.01 SOL bar

# Two entry philosophies were drafted and compared on synthetic replays
# (see test_mock.py): "flow" boards coins whose demand is still rising,
# "dip" waits for proven coins to wash out and reclaim.  PARAMS selects
# the shipped variant; the comparison harness flips it in-process.
PARAMS = {
    "variant": "flow",
    "min_real_sol": 6.0,
    "max_real_sol": 82.0,
    "min_multiple": 1.7,
    "max_multiple": 16.0,
    "min_age_slots": 240,
    "max_age_slots": 24_000,
    "min_buyers": 15,
    "min_trades": 26,
    "min_buy_share": 0.63,
    "min_buy_volume_sol": 3.5,
    "max_peak_drawdown": 0.26,
    "velocity_300_min": -0.03,
    "velocity_300_max": 0.42,
    "base_target_sol": 0.65,
    "max_target_sol": 1.60,
    "hard_stop": 0.89,          # exit at 89% of average cost
    "trail_arm": 1.18,          # trailing stop arms at +18%
    "trail_gap": 0.09,          # ... and exits 9% below the peak
}


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    __slots__ = (
        "mint", "born_slot", "launch_price", "price", "peak_price",
        "virtual_quote", "virtual_token", "real_quote", "real_token",
        "last_trade_slot", "creator", "creator_sold", "complete",
        "trades", "price_points", "seen_create",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.born_slot = slot
        self.launch_price = 0.0
        self.price = 0.0
        self.peak_price = 0.0
        self.virtual_quote = 0
        self.virtual_token = 0
        self.real_quote = 0
        self.real_token = 0
        self.last_trade_slot = slot
        self.creator = ""
        self.creator_sold = 0
        self.complete = False
        self.trades = deque()        # (slot, is_buy, sol_lamports, user)
        self.price_points = deque()  # (slot, price) sampled checkpoints
        self.seen_create = False

    def set_reserves(self, slot, vq, vt, rq, rt):
        if vq <= 0 or vt <= 0:
            return
        self.virtual_quote = vq
        self.virtual_token = vt
        self.real_quote = rq
        self.real_token = rt
        self.price = vq / vt
        if self.launch_price <= 0:
            self.launch_price = self.price
        if self.price > self.peak_price:
            self.peak_price = self.price
        if (not self.price_points
                or slot - self.price_points[-1][0] >= 25):
            self.price_points.append((slot, self.price))
            while len(self.price_points) > 400:
                self.price_points.popleft()

    def price_ago(self, slot, lookback):
        """Price at the checkpoint nearest to slot-lookback (or oldest)."""
        target = slot - lookback
        best = None
        for point_slot, point_price in self.price_points:
            if point_slot <= target:
                best = point_price
            else:
                break
        if best is None and self.price_points:
            # No checkpoint that old: only trust it if the coin itself is
            # at least lookback old, else the move is not measurable.
            if slot - self.born_slot >= lookback:
                best = self.price_points[0][1]
        return best

    def flow(self, slot, lookback):
        """(buy_sol, sell_sol, distinct_buyers, trade_count, max_sell)."""
        buy_sol = sell_sol = max_sell = 0
        buyers = set()
        count = 0
        cutoff = slot - lookback
        for trade_slot, is_buy, sol, user in self.trades:
            if trade_slot < cutoff:
                continue
            count += 1
            if is_buy:
                buy_sol += sol
                buyers.add(user)
            else:
                sell_sol += sol
                if sol > max_sell:
                    max_sell = sol
        return buy_sol, sell_sol, len(buyers), count, max_sell

    def prune(self, slot):
        cutoff = slot - 1_500
        while self.trades and self.trades[0][0] < cutoff:
            self.trades.popleft()


class PositionMeta:
    __slots__ = ("kind", "opened_slot", "peak_price", "stage", "target",
                 "last_add_slot")

    def __init__(self, kind, slot, price, target):
        self.kind = kind            # "core" or "qualifier"
        self.opened_slot = slot
        self.peak_price = price
        self.stage = 0              # take-profit stages already taken
        self.target = target        # lamports of cost to build toward
        self.last_add_slot = slot


class Harbourmaster:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        if self.p["variant"] == "dip":
            # A washed-out coin rarely still shows pristine flow, so the
            # dip variant trades breadth for depth of the pullback.
            self.p.update({
                "min_real_sol": 12.0, "min_multiple": 2.2,
                "min_buyers": 12, "min_trades": 20,
                "min_buy_share": 0.55, "min_buy_volume_sol": 2.5,
            })
        self.last_eval = {}
        self.coins = {}
        self.positions = {}         # mint -> (token_amount, cost_lamports)
        self.meta = {}              # mint -> PositionMeta
        self.pending = {}           # client_id -> dict(side, mint, kind, slot, quote)
        self.cash = 10 * LAMPORTS
        self.start_cash = self.cash
        self.first_slot = None
        self.order_counter = 0
        self.max_positions = 5
        self.max_orders = 16
        self.reserve_cap_bps = 100
        self.bought_big = set()     # mints with a filled buy >= 0.01 SOL
        self.round_tripped = set()  # ... later sold: guardrail progress
        self.peak_equity = float(self.cash)
        self.batches = 0

    # ------------------------------------------------------------ intake
    def on_hello(self, msg):
        capital = msg.get("capital") or {}
        self.cash = _int(capital.get("lamports"), self.cash)
        self.start_cash = self.cash
        self.peak_equity = float(self.cash)
        caps = msg.get("caps") or {}
        self.max_positions = _int(caps.get("max_open_positions"), 5) or 5
        self.max_orders = _int(caps.get("max_orders_per_batch"), 16) or 16
        self.reserve_cap_bps = _int(
            caps.get("max_order_bps_of_real_reserve"), 100) or 100

    def _coin(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot)
            self.coins[mint] = coin
        return coin

    def on_event(self, event, slot):
        kind = event.get("event")
        mint = event.get("mint")
        if not mint:
            return None
        coin = self._coin(mint, _int(event.get("slot"), slot))
        event_slot = _int(event.get("slot"), slot)
        if kind == "CreateEvent":
            coin.seen_create = True
            coin.born_slot = event_slot
            coin.creator = event.get("creator") or event.get("user") or ""
            coin.set_reserves(
                event_slot,
                _int(event.get("virtual_quote_reserves"))
                or _int(event.get("virtual_sol_reserves")),
                _int(event.get("virtual_token_reserves")),
                0,
                _int(event.get("real_token_reserves")),
            )
            if coin.price > 0:
                coin.launch_price = coin.price
                coin.peak_price = coin.price
        elif kind == "TradeEvent":
            coin.set_reserves(
                event_slot,
                _int(event.get("virtual_quote_reserves"))
                or _int(event.get("virtual_sol_reserves")),
                _int(event.get("virtual_token_reserves")),
                _int(event.get("real_quote_reserves"))
                or _int(event.get("real_sol_reserves")),
                _int(event.get("real_token_reserves")),
            )
            sol = _int(event.get("quote_amount")) or _int(
                event.get("sol_amount"))
            is_buy = bool(event.get("is_buy"))
            user = event.get("user") or ""
            creator = event.get("creator") or coin.creator
            if creator and not coin.creator:
                coin.creator = creator
            if not is_buy and user and user == coin.creator:
                coin.creator_sold += sol
            coin.trades.append((event_slot, is_buy, sol, user))
            coin.last_trade_slot = event_slot
            coin.prune(event_slot)
        elif kind == "CompleteEvent":
            coin.complete = True
        return mint

    def on_fill(self, fill):
        client_id = fill.get("client_id") or ""
        order = self.pending.pop(client_id, None)
        if fill.get("status") != "filled":
            return
        mint = fill.get("mint")
        quote = _int(fill.get("quote_lamports"))
        if fill.get("side") == "buy" and quote >= 10_000_000:
            self.bought_big.add(mint)
        elif fill.get("side") == "sell" and mint in self.bought_big:
            self.round_tripped.add(mint)
        if order is not None and fill.get("side") == "buy":
            coin = self.coins.get(mint)
            price = coin.price if coin else 0.0
            if mint not in self.meta:
                self.meta[mint] = PositionMeta(
                    order["kind"], _int(fill.get("slot")), price,
                    order.get("target", quote))

    def on_account(self, account):
        if not isinstance(account, dict):
            return
        self.cash = _int(account.get("cash_lamports"), self.cash)
        positions = {}
        for pos in account.get("positions") or []:
            mint = pos.get("mint")
            tokens = _int(pos.get("token_amount"))
            if mint and tokens > 0:
                positions[mint] = (tokens, _int(pos.get("cost_lamports")))
        self.positions = positions
        for mint in list(self.meta):
            if mint not in positions and not self._pending_for(mint):
                del self.meta[mint]

    def _pending_for(self, mint, side=None):
        for order in self.pending.values():
            if order["mint"] == mint and (side is None
                                          or order["side"] == side):
                return order
        return None

    # ------------------------------------------------------------ pricing
    def equity(self):
        total = float(self.cash)
        for mint, (tokens, _cost) in self.positions.items():
            coin = self.coins.get(mint)
            if coin and coin.virtual_token > 0:
                # Curve value of selling the whole bag, before fees.
                total += (coin.virtual_quote * tokens
                          / (coin.virtual_token + tokens))
        return total

    def size_factor(self):
        equity = self.equity()
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity <= 0:
            return 1.0
        drawdown = 1.0 - equity / self.peak_equity
        if drawdown > 0.18:
            return 0.30
        if drawdown > 0.10:
            return 0.55
        if drawdown > 0.05:
            return 0.80
        return 1.0

    def buy_cap(self, coin):
        """Largest buy that stays safely under the per-reply reserve cap."""
        cap = coin.real_quote * (self.reserve_cap_bps - 10) // 10_000
        return max(0, cap)

    def sell_cap_tokens(self, coin, tokens):
        """Trim a sell so its curve output stays under real reserves."""
        if coin.virtual_quote <= 0 or coin.virtual_token <= 0:
            return tokens
        budget = int(coin.real_quote * 0.80)
        if budget <= 0:
            return tokens
        if budget >= coin.virtual_quote:
            return tokens
        # output = vq*t/(vt+t) <= budget  =>  t <= vt*budget/(vq-budget)
        cap = coin.virtual_token * budget // (coin.virtual_quote - budget)
        return max(0, min(tokens, cap))

    # ------------------------------------------------------------ scoring
    def entry_score(self, coin, slot):
        """Score a coin for a fresh core entry; None means do not board."""
        p = self.p
        if coin.complete or coin.price <= 0 or coin.launch_price <= 0:
            return None
        real_sol = coin.real_quote / LAMPORTS
        if not (p["min_real_sol"] <= real_sol <= p["max_real_sol"]):
            return None
        age = slot - coin.born_slot
        if coin.seen_create and not (p["min_age_slots"] <= age
                                     <= p["max_age_slots"]):
            return None
        if slot - coin.last_trade_slot > 45:
            return None
        multiple = coin.price / coin.launch_price
        if not (p["min_multiple"] <= multiple <= p["max_multiple"]):
            return None
        if coin.creator_sold > LAMPORTS // 5:      # creator dumped >0.2 SOL
            return None
        peak_drawdown = 1.0 - coin.price / coin.peak_price \
            if coin.peak_price > 0 else 1.0
        buy_sol, sell_sol, buyers, trades, max_sell = coin.flow(slot, 700)
        if buyers < p["min_buyers"] or trades < p["min_trades"]:
            return None
        if buy_sol < p["min_buy_volume_sol"] * LAMPORTS:
            return None
        total = buy_sol + sell_sol
        buy_share = buy_sol / total if total > 0 else 0.0
        if buy_share < p["min_buy_share"]:
            return None
        if max_sell > 0.10 * coin.real_quote:      # a whale is leaving
            return None
        # One wallet must not be most of the "demand".
        by_user = {}
        for trade_slot, is_buy, sol, user in coin.trades:
            if is_buy and trade_slot >= slot - 700:
                by_user[user] = by_user.get(user, 0) + sol
        if by_user and max(by_user.values()) > 0.45 * buy_sol:
            return None
        old_price = coin.price_ago(slot, 300)
        if old_price is None or old_price <= 0:
            return None
        velocity = coin.price / old_price - 1.0
        recent = coin.price_ago(slot, 60)
        recent_velocity = (coin.price / recent - 1.0) if recent else 0.0
        if p["variant"] == "dip":
            if not (0.10 <= peak_drawdown <= 0.42):
                return None
            if recent_velocity < 0.01:             # must be reclaiming
                return None
            if velocity < -0.35:
                return None
        else:
            if peak_drawdown > p["max_peak_drawdown"]:
                return None
            if not (p["velocity_300_min"] <= velocity
                    <= p["velocity_300_max"]):
                return None
            if recent_velocity < -0.08:            # rolling over now
                return None
        score = (
            2.0 * buy_share
            + min(buyers, 40) / 40.0
            + min(real_sol, 60.0) / 60.0
            + max(0.0, 0.35 - abs(velocity - 0.12))
            - 1.2 * peak_drawdown
        )
        return score

    def thesis_holds(self, coin, slot):
        if coin.complete or coin.price <= 0:
            return False
        buy_sol, sell_sol, buyers, _trades, max_sell = coin.flow(slot, 700)
        total = buy_sol + sell_sol
        if total <= 0 or buy_sol / total < 0.52:
            return False
        if buyers < 8 or max_sell > 0.14 * coin.real_quote:
            return False
        if coin.creator_sold > LAMPORTS // 2:
            return False
        return True

    # ------------------------------------------------------------ orders
    def _order(self, orders, side, mint, kind, slot, quote=0, tokens=0,
               target=0, slippage_bps=450):
        self.order_counter += 1
        client_id = "h%d" % self.order_counter
        if side == "buy":
            orders.append({
                "side": "buy", "client_id": client_id, "mint": mint,
                "quote_lamports": str(int(quote)),
                "max_slippage_bps": int(slippage_bps),
            })
        else:
            orders.append({
                "side": "sell", "client_id": client_id, "mint": mint,
                "token_amount": str(int(tokens)),
                "max_slippage_bps": int(slippage_bps),
            })
        self.pending[client_id] = {
            "side": side, "mint": mint, "kind": kind, "slot": slot,
            "quote": int(quote), "target": int(target),
        }

    def exit_orders(self, slot, elapsed, orders):
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                return
            if self._pending_for(mint, "sell"):
                continue
            tokens, cost = self.positions[mint]
            coin = self.coins.get(mint)
            meta = self.meta.get(mint)
            if coin is None or coin.price <= 0 or tokens <= 0:
                continue
            if meta is None:
                meta = PositionMeta("core", slot, coin.price, cost)
                self.meta[mint] = meta
            if coin.price > meta.peak_price:
                meta.peak_price = coin.price
            avg_cost = cost / tokens if tokens else 0.0
            gain = coin.price / avg_cost if avg_cost > 0 else 1.0
            peak_gain = meta.peak_price / avg_cost if avg_cost > 0 else 1.0
            held = slot - meta.opened_slot
            sell_fraction = 0.0
            if elapsed >= FLATTEN_AT or coin.complete:
                sell_fraction = 1.0
            elif meta.kind == "qualifier":
                if gain >= 1.09 or gain <= 0.92 or held >= 180:
                    sell_fraction = 1.0
            elif gain <= self.p["hard_stop"]:
                sell_fraction = 1.0
            elif peak_gain >= 2.10 and coin.price <= meta.peak_price * 0.84:
                sell_fraction = 1.0
            elif peak_gain >= self.p["trail_arm"] and \
                    coin.price <= meta.peak_price * (1.0 - self.p["trail_gap"]):
                sell_fraction = 1.0
            elif meta.stage == 0 and gain >= 1.45:
                sell_fraction = 0.40
                meta.stage = 1
            elif meta.stage == 1 and gain >= 2.10:
                sell_fraction = 0.40
                meta.stage = 2
            elif held >= 3_600:
                sell_fraction = 1.0
            elif held >= 2_400 and gain < 1.10:
                sell_fraction = 1.0
            elif held >= 1_200 and gain < 1.03 and \
                    not self.thesis_holds(coin, slot):
                sell_fraction = 1.0
            else:
                # Rug guard: reserves draining or a whale dumping now.
                _b, _s, _buyers, _t, max_sell = coin.flow(slot, 90)
                recent = coin.price_ago(slot, 60)
                crash = recent and coin.price / recent - 1.0 <= -0.18
                if max_sell > 0.16 * coin.real_quote or crash:
                    sell_fraction = 1.0
            if sell_fraction <= 0:
                continue
            amount = int(tokens * sell_fraction)
            if sell_fraction >= 1.0:
                amount = tokens
            amount = self.sell_cap_tokens(coin, amount)
            if amount <= 0:
                continue
            self._order(orders, "sell", mint, meta.kind, slot,
                        tokens=amount, slippage_bps=700)

    def add_orders(self, slot, elapsed, orders):
        if elapsed >= CORE_LAST_ENTRY:
            return
        factor = self.size_factor()
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                return
            meta = self.meta.get(mint)
            if meta is None or meta.kind != "core":
                continue
            if self._pending_for(mint):
                continue
            if slot - meta.last_add_slot < 25:
                continue
            tokens, cost = self.positions[mint]
            if cost >= meta.target:
                continue
            coin = self.coins.get(mint)
            if coin is None or not self.thesis_holds(coin, slot):
                continue
            avg_cost = cost / tokens if tokens else 0.0
            if avg_cost > 0 and not (0.92 * avg_cost <= coin.price
                                     <= 1.30 * avg_cost):
                continue                      # never chase, never catch
            chunk = min(300_000_000, self.buy_cap(coin),
                        meta.target - cost, int(self.cash * 0.20))
            chunk = int(chunk * factor) if factor < 1.0 else chunk
            if chunk < 40_000_000:
                continue
            meta.last_add_slot = slot
            self._order(orders, "buy", mint, "core", slot, quote=chunk,
                        target=meta.target)

    def entry_orders(self, slot, elapsed, active_mints, orders):
        if elapsed >= CORE_LAST_ENTRY:
            return
        factor = self.size_factor()
        if self.equity() < 0.82 * self.start_cash:
            return                            # survival brake
        core_open = sum(1 for m in self.meta.values() if m.kind == "core")
        core_open += sum(1 for o in self.pending.values()
                         if o["side"] == "buy" and o["kind"] == "core"
                         and o["mint"] not in self.positions)
        seats = min(self.max_positions - 1, 4) - core_open
        if seats <= 0 or len(self.positions) >= self.max_positions:
            return
        exposure = sum(cost for _t, cost in self.positions.values())
        if exposure > 0.48 * self.start_cash:
            return
        candidates = []
        for mint in active_mints:
            if mint in self.positions or self._pending_for(mint):
                continue
            coin = self.coins.get(mint)
            if coin is None:
                continue
            if slot - self.last_eval.get(mint, -10_000) < 10:
                continue          # throttle: flow scans are the hot path
            self.last_eval[mint] = slot
            score = self.entry_score(coin, slot)
            if score is not None:
                candidates.append((score, mint))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        for score, mint in candidates[:seats]:
            if len(orders) >= self.max_orders:
                return
            coin = self.coins[mint]
            span = self.p["max_target_sol"] - self.p["base_target_sol"]
            target_sol = self.p["base_target_sol"] + span * max(
                0.0, min(1.0, (score - 1.6) / 1.6))
            target = int(target_sol * LAMPORTS * factor)
            chunk = min(300_000_000, self.buy_cap(coin), target,
                        int(self.cash * 0.20))
            if chunk < 50_000_000:
                continue
            self._order(orders, "buy", mint, "core", slot, quote=chunk,
                        target=target)

    def qualifier_orders(self, slot, elapsed, active_mints, orders):
        if len(orders) >= self.max_orders:
            return
        if len(self.positions) >= self.max_positions:
            return
        if any(m.kind == "qualifier" for m in self.meta.values()):
            return
        if any(o["kind"] == "qualifier" and o["side"] == "buy"
               for o in self.pending.values()):
            return
        done = len(self.round_tripped)
        in_progress = len(self.bought_big - self.round_tripped)
        if done + in_progress >= QUALIFIER_TARGET:
            return
        # Pace: be on track to finish well before the flatten, but never
        # let the sleeve run when core trades already cover the bar.
        expected = QUALIFIER_TARGET * min(1.0, elapsed / 42_000)
        urgent = elapsed > 30_000 and done < 20
        if done + in_progress >= expected and not urgent:
            return
        if elapsed >= FLATTEN_AT:
            return
        best = None
        for mint in active_mints:
            if mint in self.positions or mint in self.bought_big:
                continue
            if self._pending_for(mint):
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete or coin.price <= 0:
                continue
            if coin.real_quote < 2_500_000_000:
                continue
            if slot - coin.last_trade_slot > 30:
                continue
            recent = coin.price_ago(slot, 60)
            if recent and coin.price / recent - 1.0 < -0.12:
                continue
            if self.buy_cap(coin) < QUALIFIER_TICKET:
                continue
            rank = (coin.real_quote, mint)
            if best is None or rank > best[0]:
                best = (rank, mint)
        if best is not None:
            self._order(orders, "buy", best[1], "qualifier", slot,
                        quote=QUALIFIER_TICKET, target=QUALIFIER_TICKET,
                        slippage_bps=500)

    # ------------------------------------------------------------ driver
    def on_batch(self, msg):
        slot = _int(msg.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
        elapsed = slot - self.first_slot
        self.batches += 1
        active = []
        seen = set()
        for event in msg.get("events") or []:
            mint = self.on_event(event, slot)
            if mint and mint not in seen:
                seen.add(mint)
                active.append(mint)
        for mark in msg.get("marks") or []:
            mint = mark.get("mint")
            if not mint:
                continue
            coin = self._coin(mint, slot)
            coin.set_reserves(
                _int(mark.get("slot"), slot),
                _int(mark.get("virtual_quote_reserves")),
                _int(mark.get("virtual_token_reserves")),
                _int(mark.get("real_quote_reserves")),
                _int(mark.get("real_token_reserves")),
            )
        for fill in msg.get("fills") or []:
            self.on_fill(fill)
        self.on_account(msg.get("account"))
        # Stale pendings (should resolve within latency) stop blocking.
        for client_id in [cid for cid, o in self.pending.items()
                          if slot - o["slot"] > 60]:
            del self.pending[client_id]
        if self.batches % 1_000 == 0:
            for mint in [m for m, c in self.coins.items()
                         if m not in self.positions
                         and slot - c.last_trade_slot > 8_000]:
                del self.coins[mint]
        orders = []
        self.exit_orders(slot, elapsed, orders)
        self.add_orders(slot, elapsed, orders)
        self.entry_orders(slot, elapsed, active, orders)
        self.qualifier_orders(slot, elapsed, active, orders)
        return {"type": "reply", "seq": _int(msg.get("seq")),
                "orders": orders[: self.max_orders]}


def main(stdin=None, stdout=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    bot = Harbourmaster()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            try:
                reply = bot.on_batch(msg)
            except Exception:
                # A crash forfeits the whole window; an empty reply for
                # one slot only forfeits that slot's orders.
                reply = {"type": "reply", "seq": _int(msg.get("seq")),
                         "orders": []}
            stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            stdout.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
