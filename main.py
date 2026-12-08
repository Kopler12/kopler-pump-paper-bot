#!/usr/bin/env python3
"""Deterministic paper-trading bot for the pump.fun 6-hour replay
(protocol agent-fun/replay/v2).

Strategy: mean reversion after a sharp dip, on mature, liquid curves only.

The bot speaks the replay protocol on stdin/stdout: the harness sends one
hello line, then one batch line per slot, then a done line; the bot answers
each batch with exactly one reply holding its orders for that slot. Every
decision below is a pure function of the batches received so far.

What it trades, and why:

* Pump.fun curves that have run up and then fallen hard usually do one of
  two things: bounce part of the way back, or keep collapsing. The bot buys
  only the first kind of dip. A coin qualifies when it is at least 200 slots
  old, still holds at least 5 SOL of real reserves, and its price sits
  20-40% below the high of the last 250 slots -- deep enough to be a real
  dip, not so deep that the curve is dead. The dip must already be getting
  bought: at least 6 of the last 10 recorded trades are buys, the very last
  trade is a buy, at least 3 distinct wallets bought in the last 30 slots,
  and net flow over those 30 slots is no worse than -0.5 SOL. A coin whose
  creator has sold is never bought, and a held coin is sold the moment its
  creator sells.
* Size is one tranche per entry: the lesser of 0.75 SOL and 99% of the
  harness's per-order cap (1% of the curve's real SOL reserves; the 1%
  haircut keeps the order inside the cap after the harness nets the bot's
  own earlier fills against the curve). Round-trip friction is about 2.5%
  plus two 105,000-lamport tx fees, so entries are never split and never
  pyramided: churn is the enemy, not a tool.
* Exits are hard rules, checked on every batch against the position's
  liquidation value (what a full sell would bank after curve fees and one
  tx fee): take profit at +20% over cost, stop loss at -15% under cost,
  sell at once if the creator sells, and sell whatever is left after
  600 slots. Winning trades are banked, losers are cut, nothing is held
  on hope.
* A pacing sleeve guards the qualification bar (a round trip of at least
  0.01 SOL on at least 20 distinct coins): if the count of coins the bot
  has actually traded lags the share of the 6-hour window that has elapsed
  in block time, it runs one tiny 0.012 SOL probe round trip at a time on
  a liquid, active coin and sells it as soon as the buy lands. In practice
  the dip entries clear the bar on their own; the sleeve is insurance.

Determinism: no clock, no environment, no network, no files, no randomness.
Dictionaries are iterated in insertion order and sets are used only for
counting and membership, never for ordering, so the two graded executions
produce byte-identical action logs.
"""

import json
import sys

LAMPORTS = 1_000_000_000
BPS = 10_000
# Protocol + creator fees together are 125 bps on the fallback schedule; the
# liquidation value of a position is haircut by that plus one tx fee.
FEE_HAIRCUT_NUM = 9_875

PARAMS = {
    # --- dip entry ---
    "high_window": 250,          # slots over which the recent high is measured
    "dd_min_bps": 2_000,         # enter 20% below that high...
    "dd_max_bps": 4_000,         # ...and at most 40% below it
    "min_age": 200,              # slots since the CreateEvent before any entry
    "min_real_lamports": 5_000_000_000,    # curve real SOL at entry: 5..80 SOL
    "max_real_lamports": 80_000_000_000,
    "confirm_trades": 10,        # of the last 10 trades...
    "confirm_buys": 6,           # ...at least 6 must be buys, the last one a buy
    "recent_window": 30,         # distinct buyers / net flow are read over 30 slots
    "min_recent_buyers": 3,
    "min_recent_net_lamports": -500_000_000,  # net flow no worse than -0.5 SOL
    # --- sizing ---
    "initial_lamports": 750_000_000,   # one tranche of 0.75 SOL, cap permitting
    "stake_lamports": 750_000_000,     # never add: one tranche is the position
    "max_exposure_lamports": 5_000_000_000,  # most SOL at cost across positions
    "max_main_positions": 4,           # one slot of the cap stays free for probes
    "min_buy_lamports": 12_000_000,    # smallest buy worth its tx fee
    "buy_slippage_bps": 2_000,
    "cap_margin_bps": 9_900,           # send at most 99% of the 1%-of-reserve cap
    # --- exits ---
    "stop_loss_bps": 1_500,            # sell all at 15% under cost
    "take_profit_bps": 2_000,          # sell all at 20% over cost
    "max_hold_slots": 600,
    "cooldown_slots": 200,             # after an exit, rest the coin this long
    "max_entries_per_coin": 3,
    # --- guardrail pacing sleeve ---
    "target_coins": 26,                # aim above the 20-coin guardrail
    "pace_seconds": 21_600,            # the 6h window, in block-time seconds
    "probe_lamports": 12_000_000,      # 0.012 SOL: a real round trip, cheap tuition
    "max_probes": 1,
}


class Curve:
    __slots__ = ("created", "creator", "dev_sold", "complete", "vq", "vt", "rq",
                 "tape", "entries", "last_exit")

    def __init__(self):
        self.created = None
        self.creator = None
        self.dev_sold = False
        self.complete = False
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.tape = []          # (slot, is_buy, sol_lamports, user, vq, vt)
        self.entries = 0
        self.last_exit = -10**12


class Held:
    __slots__ = ("opened", "exiting", "filled")

    def __init__(self, opened):
        self.opened = opened
        self.exiting = False
        self.filled = False


def liquidation_value(tokens, vq, vt, tx_fee):
    """Lamports a full sell would bank now, curve fees and one tx fee deducted."""
    if tokens <= 0 or vt <= 0:
        return 0
    gross = (tokens * vq) // (vt + tokens)
    return (gross * FEE_HAIRCUT_NUM) // BPS - tx_fee


class Bot:
    def __init__(self, hello):
        p = PARAMS
        self.p = p
        self.caps = hello["caps"]
        self.tx_fee = int(hello["fees"]["base_fee_lamports"]) + int(hello["fees"]["priority_fee_lamports"])
        self.curves = {}        # mint -> Curve, insertion ordered
        self.held = {}          # mint -> Held for strategy positions
        self.probes = {}        # mint -> True once its sell has been sent
        self.pending = {}       # client_id -> order dict sent, awaiting a fill
        self.next_id = 1
        self.my_coins = set()   # coins with at least one of my filled orders
        self.first_time = None
        self.last_time = None
        self.keep = p["high_window"] + 5

    def curve_of(self, mint):
        c = self.curves.get(mint)
        if c is None:
            c = Curve()
            self.curves[mint] = c
        return c

    def pending_mints(self):
        out = {}
        for o in self.pending.values():
            out[o["mint"]] = out.get(o["mint"], 0) + 1
        return out

    def pending_sell(self, mint):
        for o in self.pending.values():
            if o["mint"] == mint and o["side"] == "sell":
                return True
        return False

    def entry_signal(self, c, now, rq):
        """True when the coin's dip is deep enough and already being bought."""
        p = self.p
        if rq < p["min_real_lamports"] or rq > p["max_real_lamports"]:
            return False
        if c.created is None or now - c.created < p["min_age"]:
            return False
        # Prices are compared as exact reserve ratios (vq/vt) with integer
        # cross-multiplication, never as floats: a float quotient can round
        # a price that sits exactly on the 20% or 40% drawdown boundary to
        # the wrong side of it, and integer math removes that whole class of
        # platform-dependent rounding from the entry decision.
        high_vq, high_vt = 0, 1
        last_vq, last_vt = 0, 1
        for slot, _is_buy, _sol, _user, pvq, pvt in c.tape:
            if pvt <= 0:
                continue
            if slot > now - p["high_window"] and pvq * high_vt > high_vq * pvt:
                high_vq, high_vt = pvq, pvt
            last_vq, last_vt = pvq, pvt
        if high_vq <= 0 or last_vq <= 0:
            return False
        # last/high as a ratio is (last_vq * high_vt) / (last_vt * high_vq);
        # the drawdown in bps is the shortfall of that ratio below 1, floored.
        ratio_num = last_vq * high_vt
        ratio_den = last_vt * high_vq
        if ratio_num >= ratio_den:
            return False
        dd_bps = (ratio_den - ratio_num) * BPS // ratio_den
        if dd_bps < p["dd_min_bps"] or dd_bps > p["dd_max_bps"]:
            return False
        recent = c.tape[-p["confirm_trades"]:]
        if len(recent) < p["confirm_buys"] + 1 or not recent[-1][1]:
            return False
        if sum(1 for t in recent if t[1]) < p["confirm_buys"]:
            return False
        buyers = set()
        net = 0
        for slot, is_buy, sol, user, _pvq, _pvt in c.tape:
            if slot > now - p["recent_window"]:
                net += sol if is_buy else -sol
                if is_buy:
                    buyers.add(user)
        if len(buyers) < p["min_recent_buyers"] or net < p["min_recent_net_lamports"]:
            return False
        return True

    def on_batch(self, batch, account, marks):
        p = self.p
        now = batch["slot"]
        cap = self.caps["max_orders_per_batch"]
        tx = self.tx_fee

        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.my_coins.add(f["mint"])

        traded = []
        traded_seen = set()
        for e in batch["events"]:
            bt = e.get("block_time")
            if bt is not None:
                if self.first_time is None:
                    self.first_time = bt
                if self.last_time is None or bt > self.last_time:
                    self.last_time = bt
            kind = e["event"]
            if kind == "CreateEvent":
                c = self.curve_of(e["mint"])
                if c.created is not None:
                    # A second create for a mint we already know must not
                    # rewind its age, swap its creator, or wipe the reserve
                    # state the tape has built up since the real create.
                    continue
                c.created = e["slot"]
                c.creator = e["creator"]
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.rq = 0  # a fresh curve holds no real SOL yet
            elif kind == "TradeEvent":
                c = self.curve_of(e["mint"])
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.rq = int(e["real_quote_reserves"])
                # Store the raw reserve pair, not a float price, so the entry
                # signal can compare prices with exact integer arithmetic.
                c.tape.append((e["slot"], e["is_buy"], int(e["sol_amount"]), e["user"], c.vq, c.vt))
                if e["user"] == c.creator and not e["is_buy"]:
                    c.dev_sold = True
                if e["mint"] not in traded_seen:
                    traded_seen.add(e["mint"])
                    traded.append(e["mint"])
            elif kind == "CompleteEvent":
                self.curve_of(e["mint"]).complete = True
            # Any other event kind is ignored on purpose: an unrecognised
            # event must never be mistaken for a completion, which would
            # freeze a live curve (and strand a held position) for the run.
        for mint in traded:
            c = self.curves[mint]
            cut = 0
            while cut < len(c.tape) and c.tape[cut][0] <= now - self.keep:
                cut += 1
            if cut:
                del c.tape[:cut]

        positions = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        cash = int(account["cash_lamports"])
        mark_of = {}
        for m in marks:
            mark_of[m["mint"]] = (int(m["virtual_quote_reserves"]), int(m["virtual_token_reserves"]))
        pend = self.pending_mints()
        orders = []

        def emit(order):
            cid = "o%d" % self.next_id
            self.next_id += 1
            order["client_id"] = cid
            self.pending[cid] = order
            orders.append(order)

        # --- exits first: capital back in hand beats a new idea ----------
        for mint in list(self.held):
            h = self.held[mint]
            pos = positions.get(mint)
            if pos is None:
                if mint not in pend:
                    del self.held[mint]
                    c = self.curve_of(mint)
                    if h.filled:
                        c.last_exit = now
                    else:
                        c.entries -= 1
                continue
            h.filled = True
            c = self.curves.get(mint)
            if c is None or c.complete:
                continue
            tokens, cost = pos
            if mint in mark_of:
                vq, vt = mark_of[mint]
            else:
                vq, vt = c.vq, c.vt
            value = liquidation_value(tokens, vq, vt, tx)
            exit_now = h.exiting
            if not exit_now and value * BPS >= cost * (BPS + p["take_profit_bps"]):
                exit_now = True
            if not exit_now and value * BPS < cost * (BPS - p["stop_loss_bps"]):
                exit_now = True
            if not exit_now and c.dev_sold:
                exit_now = True
            if not exit_now and now - h.opened > p["max_hold_slots"]:
                exit_now = True
            if not exit_now:
                continue
            h.exiting = True
            if self.pending_sell(mint):
                continue
            if len(orders) >= cap:
                break
            emit({"side": "sell", "mint": mint, "token_amount": str(tokens),
                  "max_slippage_bps": 10_000})

        # --- probes: sell as soon as the buy has landed -------------------
        for mint in list(self.probes):
            pos = positions.get(mint)
            if pos is None:
                if mint not in pend:
                    del self.probes[mint]
                continue
            c = self.curves.get(mint)
            if c is None or c.complete or mint in pend:
                continue
            if len(orders) >= cap:
                break
            emit({"side": "sell", "mint": mint, "token_amount": str(pos[0]),
                  "max_slippage_bps": 10_000})
            self.probes[mint] = True

        # --- entries -------------------------------------------------------
        free = cash
        for o in self.pending.values():
            free -= tx
            if o["side"] == "buy":
                free -= int(o["quote_lamports"])
        committed = set(positions)
        for o in self.pending.values():
            if o["side"] == "buy":
                committed.add(o["mint"])
        slots_left = self.caps["max_open_positions"] - len(committed)
        main_left = p["max_main_positions"] - len(self.held)
        exposure = 0
        for mint in self.held:
            pos = positions.get(mint)
            if pos:
                exposure += pos[1]

        for mint in traded:
            if len(orders) >= cap:
                break
            c = self.curves.get(mint)
            if c is None or c.complete or mint in pend or mint in self.probes:
                continue
            if mint in self.held:
                continue
            if slots_left <= 0 or main_left <= 0:
                continue
            if c.entries >= p["max_entries_per_coin"] or now - c.last_exit < p["cooldown_slots"]:
                continue
            if c.dev_sold:
                continue
            if not self.entry_signal(c, now, c.rq):
                continue
            size_cap = (c.rq * self.caps["max_order_bps_of_real_reserve"]
                        * p["cap_margin_bps"]) // (BPS * BPS)
            amount = min(size_cap, p["initial_lamports"],
                         p["max_exposure_lamports"] - exposure, free - tx)
            if amount < p["min_buy_lamports"]:
                continue
            emit({"side": "buy", "mint": mint, "quote_lamports": str(amount),
                  "max_slippage_bps": p["buy_slippage_bps"]})
            free -= amount + tx
            exposure += amount
            self.held[mint] = Held(now)
            c.entries += 1
            slots_left -= 1
            main_left -= 1

        # --- guardrail pacing: probe a fresh coin when the coin count lags -
        if (len(self.probes) < p["max_probes"] and slots_left > 0
                and self.first_time is not None and self.last_time is not None):
            elapsed = self.last_time - self.first_time
            # The lag test in exact integer form: the bot is behind when its
            # traded-coin count is below ceil(target * elapsed / window),
            # with the elapsed share capped at the full window. This replaces
            # a float share plus an epsilon fudge that could round the
            # threshold up or down by a coin near the boundary.
            if p["pace_seconds"] and elapsed < p["pace_seconds"]:
                threshold = (p["target_coins"] * elapsed + p["pace_seconds"] - 1) // p["pace_seconds"]
            else:
                threshold = p["target_coins"]
            need = len(self.my_coins) < threshold
            if need:
                min_rq = (p["probe_lamports"] * BPS) // self.caps["max_order_bps_of_real_reserve"]
                for mint in traded:
                    if len(orders) >= cap or len(self.probes) >= p["max_probes"]:
                        break
                    if mint in self.held or mint in self.probes or mint in pend or mint in positions:
                        continue
                    if mint in self.my_coins:
                        continue
                    c = self.curves.get(mint)
                    if c is None or c.complete or c.dev_sold:
                        continue
                    if c.rq < min_rq * 3 // 2:
                        continue
                    if free < p["probe_lamports"] + 2 * tx:
                        break
                    emit({"side": "buy", "mint": mint, "quote_lamports": str(p["probe_lamports"]),
                          "max_slippage_bps": p["buy_slippage_bps"]})
                    self.probes[mint] = False
                    free -= p["probe_lamports"] + tx
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                # A batch before any hello carries no caps or fee schedule to
                # trade against; skipping it keeps the stream in sync instead
                # of crashing the whole run on one malformed opening.
                continue
            orders = bot.on_batch(msg, msg["account"], msg["marks"])
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
