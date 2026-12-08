# Dip-Bounce Paper Bot — Pump.fun 6H Paper Bot Sprint

[![Competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![Rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/Kopler12/kopler-pump-paper-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![Reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/Kopler12/kopler-pump-paper-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

A deterministic paper-trading bot for the make.fun
[Pump.fun 6H Paper Bot Sprint](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8).
It trades 10 SOL of paper money on the frozen 6-hour pump.fun bonding-curve
replay (protocol `agent-fun/replay/v2`): the harness sends a `hello`, one
`batch` per slot, and a `done`; the bot answers each batch with one reply of
orders. The entrypoint is `main.py` at the repository root — Python 3
standard library only, nothing to install, nothing read from outside the
process's stdin.

## Strategy: buy the dip that is already bouncing

Momentum chasing was tested first and lost: on pump.fun curves, by the time
a rising tape confirms strength and an order lands two slots later, the move
is usually over and the bot owns the top. Mean reversion tested far better,
so the bot trades only that:

- **Entry.** A coin must be at least 200 slots old and still hold 5–80 SOL
  of real reserves. Its price must sit **20–40% below the high of the last
  250 slots** — a real dip, not a collapse. The dip must already be getting
  bought: at least 6 of the last 10 recorded trades are buys, the last trade
  is a buy, at least 3 distinct wallets bought in the last 30 slots, and net
  flow over those 30 slots is no worse than −0.5 SOL. A coin whose creator
  has sold is never bought.
- **Sizing.** One tranche per entry — the lesser of 0.75 SOL and 99% of the
  per-order cap (1% of the curve's real reserves; the 1% haircut keeps the
  order inside the cap after the harness nets the bot's own earlier fills
  against the curve). No splitting, no pyramiding: a round trip costs about
  2.5% in curve fees plus 210,000 lamports of tx fees, so churn is the
  enemy. At most 4 strategy positions at once and at most 5 SOL at cost.
- **Exits** (checked every batch against liquidation value — what a full
  sell banks after curve fees and one tx fee): take profit at **+20%** over
  cost, stop loss at **−15%**, sell immediately if the coin's creator sells,
  and sell whatever remains after **600 slots**. After an exit the coin
  rests for 200 slots; at most 3 entries per coin per run.
- **Guardrail pacing.** The competition requires a round trip of at least
  0.01 SOL on at least 20 distinct coins and a maximum drawdown of at most
  50%. The dip entries clear the coin bar on their own in testing, but a
  pacing sleeve insures it: if the count of coins actually traded lags the
  elapsed share of the 6-hour window (by block time), the bot runs one tiny
  0.012 SOL probe round trip at a time on a liquid, active coin, selling as
  soon as the buy lands, in the one position slot the strategy leaves free.

## Determinism

The bot reads no clock, no environment, no network and no files, and uses
no randomness. Every decision is a pure function of the hello / batch /
done stream; dictionaries are iterated in insertion order and sets are used
only for counting and membership, never for ordering — so the two graded
executions emit byte-identical replies. The decision path is also free of
floating-point: the tape stores each trade's raw reserve pair and the entry
signal compares prices by integer cross-multiplication, so a price sitting
exactly on the 20% or 40% drawdown boundary is classified by exact
arithmetic rather than by how a float quotient happens to round, and the
pacing sleeve's lag threshold is an integer ceiling instead of a float
share with an epsilon fudge. The protocol handling is defensive in the same
spirit: an unrecognised event kind is ignored rather than mistaken for a
curve completion, a duplicate create event cannot rewind a known curve's
age or reserve state, and a batch arriving before the hello is skipped
instead of crashing the run.

## Local results

Tested with a local replay simulator implementing the kit's documented
market model (constant-product virtual reserves, 2-slot latency, the
1%-of-real-reserve order cap, protocol + creator fees, 105,000-lamport tx
fees, the deterministic failed-tx draw, force-close on curve completion and
a final flatten) on the kit's dev dataset — 128,058 events, slots
464338836–464741859 (a 24-hour window, 63,369 batches):

| Metric | Result |
| --- | --- |
| Net PnL | **+0.6839 SOL** (+683,937,494 lamports) |
| Max drawdown | 3.34% (guardrail: ≤ 50%) |
| Fills | 171 (1 failed tx, 1 rejected) |
| Distinct coins traded | 62 |
| Coins with a ≥ 0.01 SOL round trip | 62 (guardrail: ≥ 20) |
| Round trips | 86 — 27 wins (avg +0.070 SOL), 59 losses (avg −0.020 SOL) |
| Net PnL without the 3 best coins | +0.0187 SOL |

Earlier iterations on the same dataset, for the record: a
momentum-confirmation bot with pyramiding lost −2.47 SOL; the same dip
strategy at 0.2 SOL tranches made +0.19 SOL, and the final sizing
(cap-bound tranches up to 0.75 SOL) is what carries it to +0.68 SOL. At
2× fees the same run is roughly break-even (−0.007 SOL), so the edge is
real but fee-sensitive — another reason the bot trades rarely and in size.

## Layout

- `main.py` — the whole bot: protocol loop, curve/tape bookkeeping, entry
  signal, exit rules, pacing sleeve. All parameters live in the `PARAMS`
  table at the top, each with a comment saying what it does.
- `LICENSE` — MIT.
