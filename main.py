"""Six-Hour Pump.fun Paper Trading Sprint: proven-demand scalp rider.

Idea: do not snipe fresh launches (the house sniper loses -0.49 SOL on the
dev tape). Buy only coins that have ALREADY proven real demand in a recent
90-slot window -- big buy flow, mostly buys, many distinct wallets, price
climbing but not parabolic -- then bank a quick gain, cut a small loss, and
leave the moment the creator sells. One buy per coin, small fixed stake.

Wire: the harness speaks agent-fun/replay/v2 over stdio. Each hello opens
the run (capital, caps, fees, seed); each batch carries the slot's events,
marks and fills; our reply is the orders decided on that batch. No clock,
no randomness, no I/O beyond stdio, so the two graded executions agree.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing ---------------------------------------------------------------
STAKE = 300_000_000            # 0.30 SOL per coin (proven size from the earlier sprints)
MIN_BUY = 50_000_000           # skip a buy smaller than 0.05 SOL (fees eat it)
MAX_OPEN = 3                   # positions at once (cap allows 5)

# --- entry: proven demand over the last WINDOW slots ----------------------
WINDOW = 90                    # slots of recent tape to judge
MIN_REAL_RESERVE = 8 * SOL     # curve must already hold >= 8 SOL
MIN_WINDOW_BUYS = 3_000_000_000
MIN_BUY_SHARE = 0.75           # buys / (buys + sells) in the window
MIN_BUYERS = 15
MIN_WINDOW_TRADES = 10
RUNUP_LO = 1.04
RUNUP_HI = 1.30
NEAR_HIGH = 0.92               # ... and within 8% of the window high

# --- exits ----------------------------------------------------------------
TAKE_PROFIT = 1.10
STOP_LOSS = 0.92
TRAIL_ARM = 1.06
TRAIL_DROP = 0.97
MAX_HOLD = 7200
STALE_SLOTS = 900              # no trade for this long: leave
SLIPPAGE_BPS = 500             # 5% allowed on fills


class Coin:
    """Everything we remember about one mint, in first-seen order."""

    __slots__ = (
        "mint", "creator", "created_slot", "first_price", "decided",
        "creator_sold", "last_trade_slot", "peak_price", "window",
    )

    def __init__(self, mint, creator, slot, price):
        self.mint = mint
        self.creator = creator
        self.created_slot = slot
        self.first_price = price
        self.decided = False          # bought once: never again
        self.creator_sold = False
        self.last_trade_slot = slot
        self.peak_price = price
        # window entries: (slot, is_buy, sol_lamports, user, price_after)
        self.window = []

    def prune(self, slot):
        cut = slot - WINDOW
        w = self.window
        i = 0
        while i < len(w) and w[i][0] <= cut:
            i += 1
        if i:
            del w[:i]

    def stats(self):
        """(buy_sol, sell_sol, distinct_buyers, trades) over the window."""
        buy = 0
        sell = 0
        buyers = set()
        for _slot, is_buy, sol, user, _price in self.window:
            if is_buy:
                buy += sol
                if user != self.creator:
                    buyers.add(user)
            else:
                sell += sol
        return buy, sell, len(buyers), len(self.window)

    def window_prices(self):
        """(price at window start, highest price in the window)."""
        if not self.window:
            return self.first_price, self.first_price
        start = self.window[0][4]
        high = start
        for entry in self.window:
            if entry[4] > high:
                high = entry[4]
        return start, high


class Rider:
    """The strategy. Pure function of the batches: no clock, no random."""

    def __init__(self):
        self.coins = {}            # mint -> Coin, first-seen order
        self.held = {}             # mint -> {"peak": value, "slot": buy slot}
        self.bought = set()        # mints with a buy decided (pending or held)

    # -- tape ---------------------------------------------------------------
    def note_create(self, e):
        mint = e["mint"]
        if mint in self.coins:
            return
        price = self.price_of(e)
        self.coins[mint] = Coin(mint, e.get("creator") or e.get("user"), int(e["slot"]), price)

    def note_trade(self, e):
        mint = e["mint"]
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, e.get("creator") or e.get("user"), int(e["slot"]), self.price_of(e))
            self.coins[mint] = coin
        slot = int(e["slot"])
        is_buy = bool(e["is_buy"])
        sol = int(e["sol_amount"])
        user = e["user"]
        price = self.price_of(e)
        coin.window.append((slot, is_buy, sol, user, price))
        coin.last_trade_slot = slot
        if price > coin.peak_price:
            coin.peak_price = price
        if not is_buy and user == coin.creator:
            coin.creator_sold = True

    @staticmethod
    def price_of(e):
        vt = int(e["virtual_token_reserves"])
        vq = int(e["virtual_quote_reserves"])
        if vt <= 0:
            return 0.0
        return vq / vt

    # -- decisions ----------------------------------------------------------
    def exits(self, state, batch):
        orders = []
        slot = batch["slot"]
        for mint, holding in list(state.positions.items()):
            curve = state.curves.get(mint)
            if curve is None:
                continue
            coin = self.coins.get(mint)
            price = self.curve_price(curve)
            if price <= 0:
                continue
            value = holding.token_amount * price
            cost = holding.cost_lamports
            if cost <= 0:
                continue
            rec = self.held.get(mint)
            if rec is None:
                rec = {"peak": value, "slot": slot}
                self.held[mint] = rec
            if value > rec["peak"]:
                rec["peak"] = value
            reason = None
            if value >= cost * TAKE_PROFIT:
                reason = "tp"
            elif value <= cost * STOP_LOSS:
                reason = "sl"
            elif rec["peak"] >= cost * TRAIL_ARM and value <= rec["peak"] * TRAIL_DROP:
                reason = "trail"
            elif coin is not None and coin.creator_sold:
                reason = "dev-sold"
            elif coin is not None and slot - coin.last_trade_slot > STALE_SLOTS:
                reason = "stale"
            elif slot - rec["slot"] > MAX_HOLD:
                reason = "hold"
            if reason is not None:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                self.held.pop(mint, None)
                self.bought.discard(mint)
        return orders

    def entries(self, state, batch, orders):
        slot = batch["slot"]
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        open_slots = MAX_OPEN - state.committed_position_count()
        if open_slots <= 0:
            return
        for e in batch["events"]:
            if len(orders) >= caps["max_orders_per_batch"] or open_slots <= 0:
                return
            mint = e["mint"]
            if mint in self.bought or mint in state.positions:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.decided or coin.creator_sold:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < MIN_REAL_RESERVE:
                continue
            coin.prune(slot)
            buy, sell, buyers, trades = coin.stats()
            if trades < MIN_WINDOW_TRADES:
                continue
            if buy < MIN_WINDOW_BUYS:
                continue
            if buy + sell <= 0 or buy / (buy + sell) < MIN_BUY_SHARE:
                continue
            if buyers < MIN_BUYERS:
                continue
            price = self.curve_price(curve)
            if price <= 0:
                continue
            start_price, window_high = coin.window_prices()
            if start_price <= 0:
                continue
            runup = price / start_price
            if runup < RUNUP_LO or runup > RUNUP_HI:
                continue
            if price < window_high * NEAR_HIGH:
                continue
            cap = state.max_buy_lamports(mint)
            amount = min(STAKE, cap)
            if amount < MIN_BUY:
                continue
            if free < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            self.bought.add(mint)
            coin.decided = True
            free -= amount + tx
            open_slots -= 1

    @staticmethod
    def curve_price(curve):
        vt = curve.virtual_token_reserves
        vq = curve.virtual_quote_reserves
        if vt <= 0:
            return 0.0
        return vq / vt


RIDER = Rider()


def on_batch(state, batch):
    for e in batch["events"]:
        if e["event"] == "CreateEvent":
            RIDER.note_create(e)
        elif e["event"] == "TradeEvent":
            RIDER.note_trade(e)
        else:  # CompleteEvent
            coin = RIDER.coins.get(e["mint"])
            if coin is not None:
                coin.decided = True
    orders = RIDER.exits(state, batch)
    RIDER.entries(state, batch, orders)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
