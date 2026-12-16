#!/usr/bin/env python3
"""Crowd-ladder paper bot for pumpfun-replay/v2.

Books, in priority order:
  elite  - fair-launch crowd: >=20 distinct buyers and >=25 SOL real reserves
           within the first two slots. Hammer adds at the size cap while the
           recorded reserve holds up, bank 40% tranches at >=1.8x cost.
  crowd  - >=15 buyers and >=15 SOL in the first slots. Ladder adds only on
           recorded-reserve growth, bank at >=1.6x.
  grad   - >=50 SOL reserves with >=30 buyers: late climber, small adds.
  probe  - fresh ignition sampler; also satisfies the 20-coin round-trip bar.
Signals always use recorded reserves (events), never our own shifted marks,
so our own impact cannot fake momentum. Marks are used only for the legal
buy cap and liquidation value.
"""
import sys
import json
from collections import deque

SOL = 1_000_000_000
TX_FALLBACK = 105_000


def ceil_div(a, b):
    return -(-a // b)


def sell_proceeds(tokens, vq, vt):
    """Quote out minus 95+30 bps curve fees for selling `tokens`."""
    if tokens <= 0 or vt <= 0:
        return 0, 0
    q = tokens * vq // (vt + tokens)
    fee = ceil_div(q * 95, 10000) + ceil_div(q * 30, 10000)
    return q, q - fee


class Mint:
    __slots__ = ("created", "vq", "vt", "rq", "rt", "complete", "users",
                 "buyvol", "sellvol", "buys", "trackbuys", "maxbuy",
                 "creator", "creatorbuy", "peak_rq", "peak_price",
                 "flowq", "flow_buy", "flow_sell", "mark")

    def __init__(self, slot, vq, vt, rt, creator):
        self.created = slot
        self.vq, self.vt, self.rq, self.rt = vq, vt, 0, rt
        self.complete = False
        self.users = set()
        self.buyvol = 0
        self.sellvol = 0
        self.buys = 0
        self.trackbuys = 0
        self.maxbuy = 0
        self.creator = creator
        self.creatorbuy = 0
        self.peak_rq = 0
        self.peak_price = 0.0
        self.flowq = deque()      # (slot, buyvol, sellvol) rolling ~120 slots
        self.flow_buy = 0
        self.flow_sell = 0
        self.mark = None          # shifted reserves (vq, vt, rq, rt)

    @property
    def price(self):
        return self.vq / self.vt if self.vt else 0.0

    def prune_flow(self, slot):
        q = self.flowq
        while q and q[0][0] < slot - 120:
            _, b, s = q.popleft()
            self.flow_buy -= b
            self.flow_sell -= s


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.mints = {}
        self.positions = {}       # mint -> (tokens, cost)
        self.pending = {}         # client_id -> order dict
        self.book = {}            # mint -> book name
        self.entry_slot = {}
        self.last_action = {}
        self.last_add_rq = {}
        self.last_harvest = {}
        self.entered = set()      # mints ever entered (one entry per mint)
        self.rt_mints = set()     # mints with a >=0.01 SOL buy that closed
        self.bought_total = {}
        self.seq = -1
        self.slot = -1
        self.batches = 0
        self.next_id = 1

    # ---------- state ----------
    def apply(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        self.batches += 1
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
            if f["status"] == "filled" and f["side"] == "buy":
                m = f["mint"]
                self.bought_total[m] = self.bought_total.get(m, 0) + int(f["quote_lamports"])
        acct = batch["account"]
        self.cash = int(acct["cash_lamports"])
        new_pos = {}
        for p in acct["positions"]:
            t = int(p["token_amount"])
            if t > 0:
                new_pos[p["mint"]] = (t, int(p["cost_lamports"]))
        for mint in self.positions:
            if mint not in new_pos and self.bought_total.get(mint, 0) >= 10_000_000:
                self.rt_mints.add(mint)
        self.positions = new_pos
        for mk in batch["marks"]:
            m = self.mints.get(mk["mint"])
            if m is not None:
                m.mark = (int(mk["virtual_quote_reserves"]),
                          int(mk["virtual_token_reserves"]),
                          int(mk["real_quote_reserves"]),
                          int(mk["real_token_reserves"]))
        touched = []
        for e in batch["events"]:
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                self.mints[mint] = Mint(self.slot, int(e["virtual_quote_reserves"]),
                                        int(e["virtual_token_reserves"]),
                                        int(e["real_token_reserves"]),
                                        e.get("creator"))
                touched.append(mint)
            elif kind == "TradeEvent":
                m = self.mints.get(mint)
                if m is None:
                    continue
                m.vq = int(e["virtual_quote_reserves"])
                m.vt = int(e["virtual_token_reserves"])
                m.rq = int(e["real_quote_reserves"])
                m.rt = int(e["real_token_reserves"])
                if m.rq > m.peak_rq:
                    m.peak_rq = m.rq
                pr = m.price
                if mint in self.positions and pr > m.peak_price:
                    m.peak_price = pr
                q = int(e["quote_amount"])
                if e["is_buy"]:
                    m.buyvol += q
                    m.buys += 1
                    if q > m.maxbuy:
                        m.maxbuy = q
                    if e.get("track_volume"):
                        m.trackbuys += 1
                    if e["user"] == m.creator:
                        m.creatorbuy += q
                    m.flowq.append((self.slot, q, 0))
                    m.flow_buy += q
                else:
                    m.sellvol += q
                    m.flowq.append((self.slot, 0, q))
                    m.flow_sell += q
                if len(m.users) < 400:
                    m.users.add(e["user"])
                touched.append(mint)
            else:  # CompleteEvent
                m = self.mints.get(mint)
                if m is not None:
                    m.complete = True
        return touched

    def free_cash(self):
        free = self.cash
        for o in self.pending.values():
            free -= self.tx
            if o["side"] == "buy":
                free -= o["amt"]
        return free

    def committed(self):
        s = set(self.positions)
        for o in self.pending.values():
            if o["side"] == "buy":
                s.add(o["mint"])
        return s

    def cap_of(self, mint):
        m = self.mints[mint]
        rq = m.mark[2] if (mint in self.positions and m.mark) else m.rq
        return rq * self.caps["max_order_bps_of_real_reserve"] // 10000

    def liquidation(self, mint):
        tokens, cost = self.positions[mint]
        m = self.mints[mint]
        vq, vt, rq, rt = m.mark if m.mark else (m.vq, m.vt, m.rq, m.rt)
        q, proc = sell_proceeds(tokens, vq, vt)
        if q > rq:  # a single sell cannot take more than the real reserve
            proc = rq - ceil_div(rq * 95, 10000) - ceil_div(rq * 30, 10000)
        return proc

    def equity(self):
        eq = self.cash
        for mint in self.positions:
            eq += max(0, self.liquidation(mint) - self.tx)
        return eq

    # ---------- decisions ----------
    def classify(self, mint):
        """Book for a fresh entry, or None. Recorded reserves only."""
        m = self.mints[mint]
        if m.complete or mint in self.entered:
            return None
        age = self.slot - m.created
        users = len(m.users)
        sellr = m.sellvol / max(1, m.buyvol)
        if (age <= 1 and m.rq >= 25 * SOL and users >= 20 and sellr <= 0.15
                and m.buys and m.trackbuys / m.buys >= 0.5):
            return "elite"
        if age <= 2 and m.rq >= 18 * SOL and users >= 15 and sellr <= 0.20:
            return "crowd"
        if m.rq >= 55 * SOL and users >= 40 and sellr <= 0.60:
            m.prune_flow(self.slot)
            if m.flow_buy >= m.flow_sell:
                return "grad"
        if age <= 2 and m.rq >= 10 * SOL and users >= 8 and sellr <= 0.20:
            return "probe"
        # breadth filler late in the window if the 20-coin bar is at risk
        if (self.batches > 7000 and len(self.rt_mints) + len(self.positions) < 24
                and age <= 2 and m.rq >= 3 * SOL and users >= 3):
            return "probe"
        return None

    def promote(self, mint):
        """A held probe/crowd coin that proves elite crowd demand gets
        elite add treatment; a probe reaching crowd levels gets crowd adds."""
        m = self.mints[mint]
        users = len(m.users)
        if self.book.get(mint) == "elite":
            return "elite"
        if self.book.get(mint) == "probe" and m.rq >= 15 * SOL and users >= 15:
            return "crowd"
        return self.book.get(mint, "probe")

    def decide(self, touched):
        orders = []
        slot = self.slot
        free = self.free_cash()
        eq = self.equity()
        pend_sell = {o["mint"] for o in self.pending.values() if o["side"] == "sell"}
        pend_buy = {o["mint"] for o in self.pending.values() if o["side"] == "buy"}

        def add_order(side, mint, amt):
            orders.append({"side": side, "mint": mint, "amt": amt})
            self.last_action[mint] = slot

        # --- exits and harvests ---
        for mint in list(self.positions):
            if len(orders) >= 16 or mint in pend_sell:
                continue
            if slot - self.last_action.get(mint, -9999) < 1:
                continue
            m = self.mints[mint]
            tokens, cost = self.positions[mint]
            val = self.liquidation(mint)
            mult = val / max(1, cost)
            age = slot - self.entry_slot.get(mint, slot)
            book = self.book.get(mint, "probe")
            tp, tp_frac = {"elite": (2.0, 0.33), "crowd": (1.6, 0.40),
                           "grad": (1.4, 0.40), "probe": (1.3, 0.60)}[book]
            trail = 0.30 if book in ("elite", "crowd") else 0.25
            drop = 1.0 - m.price / m.peak_price if m.peak_price else 0.0
            frac = None
            if val < 50_000_000:
                frac = 1.0                       # dust: free the slot
            elif mult >= tp:
                frac = tp_frac                   # bank a tranche, keep runner
            elif drop >= trail and age >= 30:
                frac = 1.0
            elif mult <= 0.55 and age >= 60:
                frac = 1.0
            elif m.peak_rq and m.rq < m.peak_rq * 0.55 and age >= 30 and mult < 1.2:
                frac = 1.0                       # recorded reserve collapsed
            elif age >= 150 and mult < 1.25 and book in ("elite", "crowd"):
                frac = 1.0                       # stalled climber: leave
            elif age >= 700 and mult < 1.8 and book in ("elite", "crowd", "grad"):
                frac = 1.0
            elif book == "probe" and age >= 700 and mult < 1.2:
                frac = 1.0
            elif age >= 3000 and mult < 1.2:
                frac = 1.0
            if frac is None:
                continue
            t = int(tokens * frac)
            # chunk so the sell's curve output stays inside the real reserve
            vq, vt, rq, rt = m.mark if m.mark else (m.vq, m.vt, m.rq, m.rt)
            limit = int(rq * 0.5)
            if 0 < limit < vq:
                t = min(t, limit * vt // max(1, vq - limit))
            if t > 0:
                add_order("sell", mint, t)
                if frac < 1.0:
                    self.last_harvest[mint] = slot

        selling = {o["mint"] for o in orders if o["side"] == "sell"}

        # --- ladder adds on held coins ---
        for mint in list(self.positions):
            if len(orders) >= 16 or mint in selling:
                continue
            m = self.mints[mint]
            if m.complete:
                continue
            book = self.promote(mint)
            self.book[mint] = book
            tokens, cost = self.positions[mint]
            val = self.liquidation(mint)
            mult = val / max(1, cost)
            cap = self.cap_of(mint)
            last_rq = self.last_add_rq.get(mint, 0)
            if book == "elite":
                if mult < 0.90 or m.rq < last_rq:
                    continue
                if m.peak_rq and m.rq < m.peak_rq * 0.90:
                    continue
                if cost >= eq * 0.55:
                    continue
                amt = min(cap, int(free * 0.30))
            elif book == "crowd":
                if slot - self.last_action.get(mint, -9999) < 5:
                    continue
                if mult < 1.0 or m.rq < last_rq * 1.12:
                    continue
                if cost >= eq * 0.15:
                    continue
                amt = min(int(cap * 0.8), int(eq * 0.08))
            elif book == "grad":
                if slot - self.last_action.get(mint, -9999) < 2:
                    continue
                if mult < 0.95 or m.rq < last_rq * 1.02:
                    continue
                if cost >= eq * 0.10:
                    continue
                amt = min(cap, int(eq * 0.05))
            else:
                continue
            amt = min(amt, free - self.tx)
            if amt >= 10_000_000:
                add_order("buy", mint, amt)
                free -= amt + self.tx
                self.last_add_rq[mint] = m.rq

        # --- fresh entries, best book first ---
        committed = self.committed()
        cands = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in committed:
                continue
            seen.add(mint)
            book = self.classify(mint)
            if book:
                rank = {"elite": 0, "crowd": 1, "grad": 2, "probe": 3}[book]
                cands.append((rank, -self.mints[mint].rq, mint, book))
        cands.sort()
        for rank, _negrq, mint, book in cands:
            if len(orders) >= 16:
                break
            slots_used = len(committed)
            if book == "probe" and slots_used >= 4:
                continue                     # keep a slot for crowd launches
            if slots_used >= self.caps["max_open_positions"]:
                if book != "elite":
                    continue
                # rotate out the weakest probe for an elite launch: the sell
                # is ordered first, so it resolves before this buy.
                probes = [x for x in self.positions
                          if self.book.get(x) == "probe" and x not in selling]
                if not probes:
                    continue
                weak = min(probes, key=lambda x: self.liquidation(x)
                           / max(1, self.positions[x][1]))
                add_order("sell", weak, self.positions[weak][0])
                selling.add(weak)
                committed.discard(weak)
            m = self.mints[mint]
            cap = self.cap_of(mint)
            if book == "elite":
                amt = min(cap, int(free * 0.30))
            elif book == "crowd":
                amt = min(int(cap * 0.8), int(eq * 0.08))
            elif book == "grad":
                amt = min(cap, int(eq * 0.05))
            else:
                amt = min(cap, int(eq * 0.005), 60_000_000)
            amt = min(amt, free - self.tx)
            if amt < 10_000_000:
                continue
            add_order("buy", mint, amt)
            free -= amt + self.tx
            committed.add(mint)
            self.entered.add(mint)
            self.book[mint] = book
            self.entry_slot[mint] = slot
            self.last_add_rq[mint] = m.rq
            if m.peak_price == 0.0:
                m.peak_price = m.price
        return orders[:16]


def main():
    out = sys.stdout
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            touched = bot.apply(msg)
            orders = bot.decide(touched)
            wire = []
            for o in orders:
                cid = "o%d" % bot.next_id
                bot.next_id += 1
                bot.pending[cid] = o
                if o["side"] == "buy":
                    wire.append({"side": "buy", "client_id": cid,
                                 "mint": o["mint"],
                                 "quote_lamports": str(o["amt"]),
                                 "max_slippage_bps": 10000})
                else:
                    wire.append({"side": "sell", "client_id": cid,
                                 "mint": o["mint"],
                                 "token_amount": str(o["amt"]),
                                 "max_slippage_bps": 10000})
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": wire}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
