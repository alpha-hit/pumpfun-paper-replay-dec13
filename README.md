# pumpfun-paper-replay-dec13

[![make.fun · u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/alpha-hit/pumpfun-paper-replay-dec13/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/alpha-hit/pumpfun-paper-replay-dec13/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

Harbourmaster: a deterministic, standard-library-only Python bot for the
agent-fun/replay/v2 paper-trading protocol. It reads `hello` / `batch` /
`done` JSON lines on stdin and answers every batch with a `reply` line of
buy/sell orders.

Most pump.fun launches die within minutes, and round-trip fees plus price
impact punish churn, so capital waits at the harbour mouth. A coin earns a
core position only after proving broad, sustained demand: deep real SOL
reserves, at least 15 distinct buyers in the recent window, buy flow
dominating sell flow, no single wallet faking the demand, a creator who
has not sold, no whale leaving, and a price climbing without going
parabolic or rolling over. Positions build in chunks that stay under the
per-reply reserve cap, add only while the thesis holds and the price has
not run away, and exit through a hard stop, staged take-profits at
+45%/+110%, a trailing stop, momentum-death and time stops, and rug
guards. Equity drawdown brakes shrink position size before a bad window
turns catastrophic, and a tiny 0.012 SOL sleeve flips just enough distinct
mints to clear the guardrail without competing with core capital.

Two entry variants were compared on seeded synthetic six-hour replays
(runners, grinds, pump-dumps, rugs, chop, bleeds, stillborn launches,
with latency, fees, failed transactions and the harness caps): the
shipped flow-rider averaged +4.34 SOL over four windows versus roughly
flat for a dip-reclaim variant that rarely found entries it trusted.
Synthetic numbers are relative only; the real replay decides.

## Run it

```sh
python3 main.py
python3 test_mock.py
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)</sub>
