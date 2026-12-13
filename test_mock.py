#!/usr/bin/env python3
"""Synthetic replay comparison + protocol smoke tests for Harbourmaster.

Two entry variants ("flow" and "dip") run the same seeded synthetic
six-hour windows through a small curve/fill simulator with 2-slot latency,
~1.25% curve fees per side, transaction fees, failed transactions and the
harness caps.  The shipped variant is whichever survives these windows
better; the numbers are relative, not a promise about the real replay.
"""

import hashlib
import importlib.util
import json
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    "harbourmaster_main", os.path.join(HERE, "main.py"))
MAIN = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MAIN)

SOL = 1_000_000_000
TX_FEE = 105_000
FEE_RATE = 0.0125


class SimCoin:
    def __init__(self, mint, birth, kind, rng):
        self.mint = mint
        self.birth = birth
        self.kind = kind
        self.creator = "creator-" + mint
        self.vq = 30.0 * SOL
        self.vt = 1.073e15
        self.rq = 0.0
        self.rt = 793.1e12
        self.users = ["u%s-%d" % (mint, i) for i in range(60)]
        self.rng = rng
        self.dead = False

    def reserves(self):
        return {
            "virtual_quote_reserves": str(int(self.vq)),
            "virtual_token_reserves": str(int(self.vt)),
            "real_quote_reserves": str(max(0, int(self.rq))),
            "real_token_reserves": str(max(0, int(self.rt))),
        }

    def external_buy(self, sol):
        tokens = self.vt * sol / (self.vq + sol)
        self.vq += sol
        self.vt -= tokens
        self.rq += sol
        self.rt -= tokens
        return tokens

    def external_sell_sol(self, sol):
        sol = min(sol, self.rq * 0.95, self.vq * 0.6)
        if sol <= 0:
            return 0
        tokens = self.vt * sol / max(1.0, self.vq - sol)
        self.vq -= sol
        self.vt += tokens
        self.rq -= sol
        self.rt += tokens
        return tokens

    def trade_plan(self, slot):
        """Return (is_buy, sol_lamports, user) or None for this slot."""
        rng = self.rng
        age = slot - self.birth
        if age < 0 or self.dead:
            return None
        kind = self.kind
        if kind == "runner":
            if age > 9_000:
                # Late distribution: holders bleed out.
                if rng.random() < 0.05:
                    return False, rng.uniform(0.1, 0.5) * SOL, rng.choice(self.users)
                return None
            pullback = (age // 700) % 3 == 2
            if pullback and rng.random() < 0.045:
                return False, rng.uniform(0.15, 0.55) * SOL, rng.choice(self.users)
            if rng.random() < 0.085:
                return True, rng.uniform(0.12, 0.65) * SOL, rng.choice(self.users)
            if rng.random() < 0.018:
                return False, rng.uniform(0.05, 0.3) * SOL, rng.choice(self.users)
        elif kind == "grind":
            if age > 22_000:
                return None
            if rng.random() < 0.045:
                return True, rng.uniform(0.08, 0.4) * SOL, rng.choice(self.users)
            if rng.random() < 0.02:
                return False, rng.uniform(0.05, 0.28) * SOL, rng.choice(self.users)
        elif kind == "pumpdump":
            if age < 1_200:
                if rng.random() < 0.14:
                    return True, rng.uniform(0.15, 0.7) * SOL, rng.choice(self.users[:18])
            elif age < 2_200:
                if rng.random() < 0.09:
                    return False, rng.uniform(0.2, 0.8) * SOL, rng.choice(self.users[:18])
            return None
        elif kind == "rug":
            if age < 700:
                if rng.random() < 0.10:
                    return True, rng.uniform(0.1, 0.55) * SOL, rng.choice(self.users[:12])
            elif age == 700:
                self.dead = True
                return False, max(0.1 * SOL, self.rq * 0.8), self.creator
            return None
        elif kind == "chop":
            if age > 6_000:
                return None
            if rng.random() < 0.05:
                return True, rng.uniform(0.08, 0.35) * SOL, rng.choice(self.users)
            if rng.random() < 0.048:
                return False, rng.uniform(0.08, 0.35) * SOL, rng.choice(self.users)
        elif kind == "bleed":
            if age < 500:
                if rng.random() < 0.09:
                    return True, rng.uniform(0.1, 0.5) * SOL, rng.choice(self.users)
            elif age < 5_000:
                if rng.random() < 0.035:
                    return False, rng.uniform(0.08, 0.4) * SOL, rng.choice(self.users)
                if rng.random() < 0.012:
                    return True, rng.uniform(0.05, 0.2) * SOL, rng.choice(self.users)
            return None
        else:  # stillborn
            if age < 400 and rng.random() < 0.02:
                return True, rng.uniform(0.03, 0.15) * SOL, rng.choice(self.users[:5])
            return None
        return None


def make_universe(seed):
    rng = random.Random(seed)
    kinds = (["runner"] * 14 + ["grind"] * 16 + ["pumpdump"] * 30
             + ["rug"] * 22 + ["chop"] * 26 + ["bleed"] * 26
             + ["stillborn"] * 40)
    coins = []
    for i, kind in enumerate(kinds):
        birth = int(rng.uniform(0, 42_000))
        coins.append(SimCoin("mint%03d" % i, birth, kind,
                             random.Random(seed * 10_000 + i)))
    return coins


def run_window(seed, variant):
    coins = make_universe(seed)
    by_mint = {c.mint: c for c in coins}
    bot = MAIN.Harbourmaster({"variant": variant})
    bot.on_hello({
        "type": "hello", "protocol": "agent-fun/replay/v2", "seed": "1",
        "capital": {"lamports": str(10 * SOL)},
        "caps": {"max_open_positions": 5,
                 "max_order_bps_of_real_reserve": 100,
                 "max_orders_per_batch": 16,
                 "shorts": False, "leverage": False},
        "latency_slots": 2,
        "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                 "base_fee_lamports": "5000",
                 "priority_fee_lamports": "100000", "failed_tx_bps": 200},
    })
    cash = 10.0 * SOL
    positions = {}       # mint -> [tokens, cost]
    pending = []         # (resolve_slot, order, decision_rq)
    fills = []
    bought_big = set()
    round_tripped = set()
    order_count = fill_count = 0
    peak = 10.0
    max_drawdown = 0.0
    seq = 0
    for slot in range(0, 54_200, 5):
        events = []
        for coin in coins:
            if coin.birth == slot or (coin.birth < slot <= coin.birth + 5
                                      and slot - 5 < coin.birth):
                events.append({
                    "event": "CreateEvent", "mint": coin.mint,
                    "slot": coin.birth, "creator": coin.creator,
                    "user": coin.creator,
                    "virtual_quote_reserves": str(int(coin.vq)),
                    "virtual_token_reserves": str(int(coin.vt)),
                    "real_token_reserves": str(int(coin.rt)),
                })
            plan = coin.trade_plan(slot)
            if plan is None:
                continue
            is_buy, sol, user = plan
            if is_buy:
                tokens = coin.external_buy(sol)
            else:
                tokens = coin.external_sell_sol(sol)
            event = {
                "event": "TradeEvent", "mint": coin.mint, "slot": slot,
                "is_buy": is_buy, "user": user, "creator": coin.creator,
                "quote_amount": str(int(sol)),
                "sol_amount": str(int(sol)),
                "token_amount": str(int(tokens)),
            }
            event.update(coin.reserves())
            events.append(event)
        # Resolve bot orders decided 2 slots ago (here: previous step).
        still_pending = []
        for resolve_slot, order, decision_rq in pending:
            if resolve_slot > slot:
                still_pending.append((resolve_slot, order, decision_rq))
                continue
            coin = by_mint[order["mint"]]
            digest = hashlib.sha256(
                ("%d:%s" % (seed, order["client_id"])).encode()).digest()
            failed = digest[0] % 50 == 0        # ~2% failed transactions
            fill = {"client_id": order["client_id"], "mint": coin.mint,
                    "side": order["side"], "slot": slot,
                    "decided_slot": resolve_slot - 2,
                    "reason": None, "fee_lamports": "0",
                    "tx_fee_lamports": str(TX_FEE), "fee_fallback": True}
            if failed:
                fill.update(status="failed", quote_lamports="0",
                            token_amount="0")
                cash -= TX_FEE
                fills.append(fill)
                continue
            if order["side"] == "buy":
                quote = int(order["quote_lamports"])
                if quote > decision_rq * 0.01 + 1 or quote > cash:
                    fill.update(status="rejected", reason="max_order_size",
                                quote_lamports="0", token_amount="0")
                    fills.append(fill)
                    continue
                if coin.mint not in positions and len(positions) >= 5:
                    fill.update(status="rejected",
                                reason="max_open_positions",
                                quote_lamports="0", token_amount="0")
                    fills.append(fill)
                    continue
                net = quote / (1.0 + FEE_RATE)
                tokens = coin.external_buy(net)
                cash -= quote + TX_FEE
                pos = positions.setdefault(coin.mint, [0.0, 0.0])
                pos[0] += tokens
                pos[1] += quote + TX_FEE
                if quote >= 10_000_000:
                    bought_big.add(coin.mint)
                fill.update(status="filled", quote_lamports=str(quote),
                            token_amount=str(int(tokens)))
                fill_count += 1
            else:
                want = int(order["token_amount"])
                pos = positions.get(coin.mint)
                if not pos or want <= 0:
                    fill.update(status="rejected",
                                reason="insufficient_tokens",
                                quote_lamports="0", token_amount="0")
                    fills.append(fill)
                    continue
                amount = min(want, pos[0])
                gross = coin.vq * amount / (coin.vt + amount)
                gross = min(gross, coin.rq * 0.98)
                coin.vq -= gross
                coin.vt += amount
                coin.rq -= gross
                coin.rt += amount
                received = gross * (1.0 - FEE_RATE) - TX_FEE
                cash += received
                cost_share = pos[1] * amount / pos[0] if pos[0] else 0
                pos[0] -= amount
                pos[1] -= cost_share
                if pos[0] <= 1:
                    del positions[coin.mint]
                if coin.mint in bought_big:
                    round_tripped.add(coin.mint)
                fill.update(status="filled",
                            quote_lamports=str(max(0, int(received))),
                            token_amount=str(int(amount)))
                fill_count += 1
            fills.append(fill)
        pending = still_pending
        account = {
            "cash_lamports": str(max(0, int(cash))),
            "positions": [
                {"mint": mint, "token_amount": str(int(tokens)),
                 "cost_lamports": str(int(cost))}
                for mint, (tokens, cost) in sorted(positions.items())
            ],
        }
        reply = bot.on_batch({
            "type": "batch", "seq": seq, "slot": slot, "events": events,
            "marks": [], "fills": fills, "account": account,
        })
        fills = []
        seq += 1
        assert reply["type"] == "reply" and len(reply["orders"]) <= 16
        for order in reply["orders"]:
            order_count += 1
            pending.append((slot + 5, order, by_mint[order["mint"]].rq))
        if slot % 500 == 0:
            equity = cash / SOL
            for mint, (tokens, _cost) in positions.items():
                coin = by_mint[mint]
                equity += coin.vq * tokens / (coin.vt + tokens) / SOL
            peak = max(peak, equity)
            if peak > 0:
                max_drawdown = max(max_drawdown, 1.0 - equity / peak)
    # Flatten whatever is left at curve value less fees.
    final = cash
    for mint, (tokens, _cost) in positions.items():
        coin = by_mint[mint]
        gross = min(coin.vq * tokens / (coin.vt + tokens), coin.rq * 0.98)
        final += gross * (1.0 - FEE_RATE) - TX_FEE
        if mint in bought_big:
            round_tripped.add(mint)
    return {
        "final_sol": final / SOL,
        "round_trips": len(round_tripped),
        "orders": order_count,
        "fills": fill_count,
        "max_drawdown": max_drawdown,
        "open_at_end": len(positions),
    }


def protocol_smoke():
    hello = {
        "type": "hello", "protocol": "agent-fun/replay/v2", "seed": "7",
        "capital": {"lamports": "10000000000"},
        "caps": {"max_open_positions": 5,
                 "max_order_bps_of_real_reserve": 100,
                 "max_orders_per_batch": 16,
                 "shorts": False, "leverage": False},
        "latency_slots": 2,
        "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                 "base_fee_lamports": "5000",
                 "priority_fee_lamports": "100000", "failed_tx_bps": 200},
    }
    lines = [
        json.dumps(hello),
        "this is not json",
        json.dumps({"type": "batch", "seq": 0, "slot": 100, "events": [],
                    "marks": [], "fills": [],
                    "account": {"cash_lamports": "10000000000",
                                "positions": []}}),
        json.dumps({"type": "batch", "seq": 1, "slot": 101,
                    "events": [{"event": "CompleteEvent", "mint": "x",
                                "slot": 101}],
                    "marks": [], "fills": [],
                    "account": {"cash_lamports": "10000000000",
                                "positions": []}}),
        json.dumps({"type": "done", "seq": 2, "reason": "end_of_data",
                    "account": {"cash_lamports": "10000000000",
                                "positions": []}}),
    ]
    outputs = []
    for _ in range(2):
        proc = subprocess.run(
            [sys.executable, os.path.join(HERE, "main.py")],
            input="\n".join(lines) + "\n", capture_output=True, text=True,
            timeout=30)
        assert proc.returncode == 0, proc.stderr
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        assert [r["seq"] for r in replies] == [0, 1], replies
        assert all(r["orders"] == [] for r in replies)
        outputs.append(proc.stdout)
    assert outputs[0] == outputs[1], "replies must be byte-identical"
    print("protocol smoke: ok (malformed line tolerated, deterministic)")


def main():
    protocol_smoke()
    for variant in ("flow", "dip"):
        results = [run_window(seed, variant) for seed in (11, 23, 37, 41)]
        mean_final = sum(r["final_sol"] for r in results) / len(results)
        print("%s: mean final %.4f SOL | finals %s | round trips %s | "
              "fills %s | max DD %.1f%%" % (
                  variant, mean_final,
                  ["%.3f" % r["final_sol"] for r in results],
                  [r["round_trips"] for r in results],
                  [r["fills"] for r in results],
                  100 * max(r["max_drawdown"] for r in results)))
        assert all(r["final_sol"] > 6.5 for r in results), results
    print("all checks passed")


if __name__ == "__main__":
    main()
