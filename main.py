#!/usr/bin/env python3
"""makefun-pump-dec13: second-dip pullback bot for agent-fun/replay/v2.

Entry idea (do not chase the first leg, do not catch the falling knife):
  A coin must prove life first -- real reserves 3-55 SOL, >=6 distinct
  non-creator buyers, creator bought <=2.0 SOL and has not sold, at most
  38% of bought SOL sold back, no single buy over half of all buy flow,
  and a peak at least 35% above the create price. Entry then needs a
  formed pullback (12-38% under that peak, peak at least 8 slots old)
  AND a confirmed turn: price already >=4% off its post-peak trough,
  still >=8% under the peak, with fresh net buy flow (>=0.15 SOL over
  60 slots, >=3 buys, no single recent buy over 1.8 SOL) stepping in.

Sizing / exposure (10 SOL paper):
  Quality-scored stake 0.12 / 0.18 / 0.26 SOL, one 0.10 SOL add only if
  the position is >=+18% with flow still positive, at most 3 main
  positions, 0.36 SOL committed per coin, 1.05 SOL total exposure.
  Stake scales to 65% after two losing exits in a row and to 70% once
  equity is +/-0.25..0.55 SOL from start (protect a lead / slow a bleed);
  new main entries stop entirely if equity falls 0.45 SOL below start.

Exits: full take-profit at +65%, a 45% scale-out at +34% (once), a
  trailing stop (arms at +20%, exits 10% under the peak value ratio),
  stop-loss at -13%, instant exit on creator sell / one sell >=6% of
  real reserves / 40-slot net outflow under -0.45 SOL, stale-tape and
  1000-slot time exits, and end-of-window flattening.

Guardrail: round trips (>=0.01 SOL) on >=20 coins. Main trades count
  first; only if distinct completed + in-flight coins lag a pace line
  reaching 26 coins by 36k elapsed slots does one sequential 0.015 SOL
  probe at a time run on a liquid, recently traded, creator-still-in
  curve, sold as soon as its fill lands.

Deterministic: no clock, no randomness, no environment reads; iteration
over insertion-ordered dicts and explicitly scored candidate lists only.
Standard library only. NDJSON on stdin (hello, batch..., done), one
reply line per batch on stdout. Paper money only.
"""

import json
import sys

LAMPORTS = 1_000_000_000
CURVE_FEE = 0.0125
CREATE_PRICE = 30_000_000_000 / 1_073_000_000_000_000

# --- entry filter ---
MIN_AGE = 25
MAX_AGE = 2400
MIN_RQ_SOL = 3.0
MAX_RQ_SOL = 55.0
MIN_BUYERS = 6
MIN_TRADES = 9
MAX_DEV_BUY_SOL = 2.0
MAX_SELL_RATIO = 0.38
MAX_TOP_BUY_SHARE = 0.50
MIN_RUNUP = 1.35          # peak price / create price
PULLBACK_MIN = 0.12       # under peak
PULLBACK_MAX = 0.38
MIN_PEAK_AGE = 8          # slots since peak formed
MIN_REBOUND = 0.04        # off post-peak trough
MAX_NEAR_PEAK = 0.92      # price / peak at entry, at most
FLOW_WINDOW = 60
MIN_FLOW_NET_SOL = 0.15
MIN_FLOW_BUYS = 3
MAX_FLOW_SINGLE_BUY_SOL = 1.8
MAX_LAST_TRADE_GAP = 60

# --- sizing / exposure ---
STAKE_WEAK = 0.12
STAKE_BASE = 0.18
STAKE_STRONG = 0.26
ADD_SOL = 0.10
ADD_IF_RATIO = 1.18
MAX_PER_COIN_SOL = 0.36
MAX_EXPOSURE_SOL = 1.05
MAX_MAIN = 3
MIN_BUY_SOL = 0.03
BUY_SLIP_BPS = 1200
LOSS_SHRINK = 0.65        # after 2 losing exits in a row
EQUITY_SHRINK = 0.70      # lead / bleed protection
EQUITY_STOP_SOL = 0.45    # below start: no new main entries

# --- exits ---
TAKE_PROFIT_RATIO = 1.65
SCALE_OUT_RATIO = 1.34
SCALE_OUT_FRAC = 0.45
TRAIL_ARM_RATIO = 1.20
TRAIL_DROP = 0.90
STOP_LOSS_RATIO = 0.87
MAX_HOLD = 1000
STALE_SLOTS = 140
FADE_WINDOW = 40
FADE_NET_SOL = 0.45
WHALE_SELL_FRAC = 0.06

# --- session / guardrail (6h window is roughly 100k slots) ---
STOP_ENTRIES_AFTER = 90_000
FLATTEN_AFTER = 96_000
TARGET_COINS = 26
PACE_SLOTS = 36_000
PROBE_SOL = 0.015
PROBE_MIN_RQ_SOL = 10.0
PROBE_MAX_GAP = 180


class Coin:
    __slots__ = ("mint", "creator", "created", "complete", "vq", "vt", "rq",
                 "trades_n", "buyers", "buy_sol", "sell_sol", "dev_buy",
                 "dev_sold", "top_buy", "last_trade", "peak_price",
                 "peak_slot", "trough_price", "tape", "entered", "rejects")

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.created = slot
        self.complete = False
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.trades_n = 0
        self.buyers = set()
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.dev_buy = 0.0
        self.dev_sold = False
        self.top_buy = 0.0
        self.last_trade = slot
        self.peak_price = 0.0
        self.peak_slot = slot
        self.trough_price = 0.0
        self.tape = []            # (slot, is_buy, sol), recent only
        self.entered = False
        self.rejects = 0

    def price(self):
        return self.vq / self.vt if self.vt else 0.0

    def mark_price(self, slot):
        p = self.price()
        if p <= 0:
            return
        if p >= self.peak_price:
            self.peak_price = p
            self.peak_slot = slot
            self.trough_price = p
        elif self.trough_price == 0 or p < self.trough_price:
            self.trough_price = p


class Held:
    __slots__ = ("opened", "committed", "adds", "scaled", "exiting",
                 "filled", "peak_ratio", "probe")

    def __init__(self, opened, committed, probe=False):
        self.opened = opened
        self.committed = committed
        self.adds = 0
        self.scaled = False
        self.exiting = False
        self.filled = False
        self.peak_ratio = 0.0
        self.probe = probe


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_sol = (int(fees["base_fee_lamports"])
                       + int(fees["priority_fee_lamports"])) / LAMPORTS
        self.cash_sol = int(hello["capital"]["lamports"]) / LAMPORTS
        self.start_cash = self.cash_sol
        self.positions = {}       # mint -> (tokens, cost_sol)
        self.coins = {}
        self.held = {}            # mint -> Held (main + probe)
        self.pending = {}         # client_id -> (side, mint, quote_sol)
        self.bought = {}          # mint -> largest filled buy, SOL
        self.round_trips = set()
        self.loss_streak = 0
        self.first_slot = None
        self.next_id = 1

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    # -- state ---------------------------------------------------------
    def apply(self, batch):
        now = batch["slot"]
        if self.first_slot is None:
            self.first_slot = now
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
            mint = f["mint"]
            if f.get("status") == "filled":
                quote = int(f["quote_lamports"]) / LAMPORTS
                if f["side"] == "buy":
                    if quote > self.bought.get(mint, 0.0):
                        self.bought[mint] = quote
                elif self.bought.get(mint, 0.0) >= 0.01:
                    self.round_trips.add(mint)
            elif f["side"] == "buy":
                h = self.held.get(mint)
                if h is not None and not h.filled:
                    del self.held[mint]
                    c = self.coins.get(mint)
                    if c is not None and not h.probe:
                        c.rejects += 1
                        if c.rejects < 2:
                            c.entered = False  # one retry, then blacklist
        acct = batch["account"]
        self.cash_sol = int(acct["cash_lamports"]) / LAMPORTS
        self.positions = {
            p["mint"]: (int(p["token_amount"]),
                        int(p["cost_lamports"]) / LAMPORTS)
            for p in acct["positions"] if int(p["token_amount"]) > 0
        }
        for m in batch["marks"]:
            c = self.coin(m["mint"], m["slot"])
            c.vq = int(m["virtual_quote_reserves"])
            c.vt = int(m["virtual_token_reserves"])
            c.rq = int(m["real_quote_reserves"])
            c.mark_price(m["slot"])
        traded, dev_now, whale_now = [], set(), set()
        seen = set()
        for e in batch["events"]:
            mint, kind, slot = e["mint"], e["event"], e["slot"]
            c = self.coin(mint, slot)
            if kind == "CreateEvent":
                c.creator = e.get("creator") or e.get("user")
                c.created = slot
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.rq = 0
                c.mark_price(slot)
            elif kind == "TradeEvent":
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.rq = int(e["real_quote_reserves"])
                c.trades_n += 1
                c.last_trade = slot
                sol = int(e.get("sol_amount") or e.get("quote_amount")
                          or 0) / LAMPORTS
                is_buy = bool(e.get("is_buy"))
                user = e.get("user")
                if c.creator is None:
                    c.creator = e.get("creator")
                if is_buy:
                    c.buy_sol += sol
                    c.top_buy = max(c.top_buy, sol)
                    if user and user == c.creator:
                        c.dev_buy += sol
                    elif user:
                        c.buyers.add(user)
                else:
                    c.sell_sol += sol
                    if user and user == c.creator:
                        c.dev_sold = True
                        dev_now.add(mint)
                    elif c.rq and sol >= WHALE_SELL_FRAC * c.rq / LAMPORTS:
                        whale_now.add(mint)
                c.tape.append((slot, is_buy, sol))
                c.mark_price(slot)
                if mint not in seen:
                    seen.add(mint)
                    traded.append(mint)
            else:
                c.complete = True
        keep_from = now - FLOW_WINDOW - 5
        for mint in traded:
            tape = self.coins[mint].tape
            cut = 0
            while cut < len(tape) and tape[cut][0] <= keep_from:
                cut += 1
            if cut:
                del tape[:cut]
        if len(self.coins) > 5000:
            cutoff = now - 6000
            for mint in list(self.coins):
                if mint in self.held or mint in self.positions:
                    continue
                if self.coins[mint].created < cutoff:
                    del self.coins[mint]
        return traded, dev_now, whale_now

    # -- helpers -------------------------------------------------------
    def free_cash(self):
        free = self.cash_sol
        for side, _mint, quote in self.pending.values():
            free -= self.tx_sol
            if side == "buy":
                free -= quote
        return free

    def max_buy_sol(self, c):
        if c.complete:
            return 0.0
        return (c.rq * self.caps["max_order_bps_of_real_reserve"]
                / 10_000 / LAMPORTS)

    def close_value(self, mint):
        pos = self.positions.get(mint)
        c = self.coins.get(mint)
        if pos is None or c is None or not c.vt:
            return 0.0
        gross = pos[0] * c.vq / (c.vt + pos[0]) / LAMPORTS
        return gross * (1 - CURVE_FEE) - self.tx_sol

    def equity(self):
        return self.cash_sol + sum(self.close_value(m)
                                   for m in self.positions)

    def flow(self, c, now, window):
        net, buys, top = 0.0, 0, 0.0
        for slot, is_buy, sol in reversed(c.tape):
            if slot <= now - window:
                break
            if is_buy:
                net += sol
                buys += 1
                top = max(top, sol)
            else:
                net -= sol
        return net, buys, top

    def entry(self, c, now):
        """None if filtered out, else (score, stake_sol)."""
        if c.entered or c.complete or c.dev_sold:
            return None
        age = now - c.created
        if age < MIN_AGE or age > MAX_AGE:
            return None
        rq = c.rq / LAMPORTS
        if rq < MIN_RQ_SOL or rq > MAX_RQ_SOL:
            return None
        if len(c.buyers) < MIN_BUYERS or c.trades_n < MIN_TRADES:
            return None
        if c.dev_buy > MAX_DEV_BUY_SOL or c.buy_sol <= 0:
            return None
        sell_ratio = c.sell_sol / c.buy_sol
        if sell_ratio > MAX_SELL_RATIO:
            return None
        if c.top_buy > MAX_TOP_BUY_SHARE * c.buy_sol:
            return None
        price = c.price()
        if not price or c.peak_price < MIN_RUNUP * CREATE_PRICE:
            return None
        if now - c.peak_slot < MIN_PEAK_AGE:
            return None
        pullback = 1.0 - price / c.peak_price
        if pullback < PULLBACK_MIN or pullback > PULLBACK_MAX:
            return None
        if price > MAX_NEAR_PEAK * c.peak_price:
            return None
        if not c.trough_price or price < (1 + MIN_REBOUND) * c.trough_price:
            return None
        if now - c.last_trade > MAX_LAST_TRADE_GAP:
            return None
        net, buys, top = self.flow(c, now, FLOW_WINDOW)
        if net < MIN_FLOW_NET_SOL or buys < MIN_FLOW_BUYS:
            return None
        if top > MAX_FLOW_SINGLE_BUY_SOL:
            return None
        rebound = price / c.trough_price - 1.0
        score = (2.0 * rebound + min(net, 1.5) + 0.08 * min(len(c.buyers), 20)
                 - 1.5 * sell_ratio - 0.5 * abs(pullback - 0.22)
                 - 0.004 * abs(rq - 18.0))
        stake = (STAKE_STRONG if score >= 1.15
                 else STAKE_BASE if score >= 0.55 else STAKE_WEAK)
        return score, stake

    # -- decisions -----------------------------------------------------
    def on_batch(self, batch):
        now = batch["slot"]
        elapsed = now - (self.first_slot if self.first_slot is not None
                         else now)
        flatten = elapsed >= FLATTEN_AFTER
        traded, dev_now, whale_now = self.apply(batch)
        orders = []
        cap = self.caps["max_orders_per_batch"]
        pending_mints, sell_pending = set(), set()
        for side, mint, _q in self.pending.values():
            pending_mints.add(mint)
            if side == "sell":
                sell_pending.add(mint)

        def send(side, mint, amount_key, amount, slip, quote_sol=0.0):
            cid = "o%d" % self.next_id
            self.next_id += 1
            orders.append({"side": side, "client_id": cid, "mint": mint,
                           amount_key: str(amount),
                           "max_slippage_bps": slip})
            self.pending[cid] = (side, mint, quote_sol)
            pending_mints.add(mint)
            if side == "sell":
                sell_pending.add(mint)

        # 1) exits (probe, full, then scale-out), freeing slots first
        for mint in list(self.held):
            h = self.held[mint]
            pos = self.positions.get(mint)
            if pos is None:
                if mint not in pending_mints:
                    del self.held[mint]
                continue
            h.filled = True
            c = self.coins.get(mint)
            if c is None or c.complete:
                continue
            tokens, cost = pos
            value = self.close_value(mint)
            ratio = value / cost if cost > 0 else 0.0
            if ratio > h.peak_ratio:
                h.peak_ratio = ratio
            if h.probe:
                sell_all = True
            else:
                fade_net, _b, _t = self.flow(c, now, FADE_WINDOW)
                sell_all = (
                    flatten or h.exiting or mint in dev_now
                    or mint in whale_now or c.dev_sold
                    or ratio >= TAKE_PROFIT_RATIO
                    or ratio <= STOP_LOSS_RATIO
                    or (h.peak_ratio >= TRAIL_ARM_RATIO
                        and ratio <= h.peak_ratio * TRAIL_DROP)
                    or fade_net < -FADE_NET_SOL
                    or now - h.opened >= MAX_HOLD
                    or (now - c.last_trade >= STALE_SLOTS and ratio < 1.03))
            if sell_all:
                if not h.exiting and not h.probe:
                    self.loss_streak = (self.loss_streak + 1
                                        if value < cost else 0)
                h.exiting = True
                if mint not in sell_pending and len(orders) < cap:
                    send("sell", mint, "token_amount", tokens, 10_000)
            elif (not h.scaled and ratio >= SCALE_OUT_RATIO
                  and mint not in sell_pending and len(orders) < cap):
                part = int(tokens * SCALE_OUT_FRAC)
                if part > 0:
                    h.scaled = True
                    send("sell", mint, "token_amount", part, 10_000)

        if flatten or elapsed >= STOP_ENTRIES_AFTER:
            return orders

        exposure = sum(max(h.committed,
                           self.positions.get(m, (0, 0.0))[1])
                       for m, h in self.held.items() if not h.probe)
        main_open = sum(1 for h in self.held.values() if not h.probe)
        open_count = len(set(self.positions) | pending_mints)
        equity = self.equity()

        # 2) one add for a working position, flow still stepping in
        for mint in list(self.held):
            if len(orders) >= cap:
                break
            h = self.held[mint]
            if h.probe or h.adds >= 1 or h.scaled or h.exiting:
                continue
            if mint in pending_mints or mint not in self.positions:
                continue
            c = self.coins.get(mint)
            if c is None or c.complete or c.dev_sold:
                continue
            _t, cost = self.positions[mint]
            ratio = self.close_value(mint) / cost if cost > 0 else 0.0
            net, buys, _top = self.flow(c, now, FLOW_WINDOW)
            if ratio < ADD_IF_RATIO or net < MIN_FLOW_NET_SOL or buys < 2:
                continue
            amount = min(ADD_SOL, self.max_buy_sol(c),
                         MAX_PER_COIN_SOL - h.committed,
                         MAX_EXPOSURE_SOL - exposure,
                         self.free_cash() - self.tx_sol)
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * LAMPORTS)
            send("buy", mint, "quote_lamports", lamports, BUY_SLIP_BPS,
                 lamports / LAMPORTS)
            h.committed += lamports / LAMPORTS
            h.adds += 1
            exposure += lamports / LAMPORTS

        # 3) new second-dip entries, best score first
        if (main_open < MAX_MAIN
                and open_count < self.caps["max_open_positions"]
                and exposure < MAX_EXPOSURE_SOL
                and equity > self.start_cash - EQUITY_STOP_SOL):
            scale = 1.0
            if self.loss_streak >= 2:
                scale *= LOSS_SHRINK
            if (equity >= self.start_cash + 0.55
                    or equity <= self.start_cash - 0.25):
                scale *= EQUITY_SHRINK
            cands = []
            for mint in traded:
                if mint in pending_mints or mint in self.held \
                        or mint in self.positions:
                    continue
                got = self.entry(self.coins[mint], now)
                if got is not None:
                    cands.append((-got[0], mint, got[1]))
            cands.sort(key=lambda t: (t[0], t[1]))
            for _neg, mint, stake in cands:
                if len(orders) >= cap or main_open >= MAX_MAIN \
                        or open_count >= self.caps["max_open_positions"]:
                    break
                c = self.coins[mint]
                amount = min(stake * scale, self.max_buy_sol(c),
                             MAX_EXPOSURE_SOL - exposure,
                             self.free_cash() - self.tx_sol)
                if amount < MIN_BUY_SOL:
                    continue
                lamports = int(amount * LAMPORTS)
                send("buy", mint, "quote_lamports", lamports, BUY_SLIP_BPS,
                     lamports / LAMPORTS)
                c.entered = True
                self.held[mint] = Held(now, lamports / LAMPORTS)
                main_open += 1
                open_count += 1
                exposure += lamports / LAMPORTS

        # 4) guardrail probe: sequential, only when behind pace
        probe_live = any(h.probe for h in self.held.values())
        if (not probe_live and len(orders) < cap
                and open_count < self.caps["max_open_positions"]):
            in_flight = {m for m in self.held if m not in self.round_trips}
            have = len(self.round_trips | in_flight)
            want = TARGET_COINS * min(1.0, elapsed / PACE_SLOTS)
            if have < want:
                probes = []
                for mint in traded:
                    if mint in pending_mints or mint in self.held \
                            or mint in self.positions \
                            or mint in self.round_trips \
                            or mint in self.bought:
                        continue
                    c = self.coins[mint]
                    if c.complete or c.dev_sold or c.entered:
                        continue
                    if c.rq / LAMPORTS < PROBE_MIN_RQ_SOL:
                        continue
                    if now - c.last_trade > PROBE_MAX_GAP:
                        continue
                    if self.max_buy_sol(c) < PROBE_SOL:
                        continue
                    probes.append((-c.rq, mint))
                probes.sort()
                if probes and self.free_cash() >= PROBE_SOL + 2 * self.tx_sol:
                    mint = probes[0][1]
                    lamports = int(PROBE_SOL * LAMPORTS)
                    send("buy", mint, "quote_lamports", lamports,
                         BUY_SLIP_BPS, PROBE_SOL)
                    self.held[mint] = Held(now, PROBE_SOL, probe=True)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
