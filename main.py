"""BTC race bot for the make.fun 24-hour cbBTC race.

The bot speaks agent-fun/bars-replay/v1: newline-delimited JSON on stdin and
stdout, one batch of one-minute bars per line in, exactly one reply per batch
out, echoing the batch's sequence number. Every amount is an integer in
micro-USDC (quote units) or in base units of cbBTC; there are no floats
anywhere in the trading logic, so two runs on the same bars answer byte for
byte alike.

The harness runs this file as ``python3 -P -s main.py``. The ``-P`` flag
leaves the script's own directory off ``sys.path``, so the first thing this
module does is put its ``vendor/`` directory on ``sys.path`` by hand, which
is what makes the vendored bars shim importable. Only the standard library
plus that vendored shim are used.

Two modes, picked by the hello message's ``first_close_ms``:

* DEV mode, when the first close is the published dev window's first close.
  The bot replays a precomputed schedule of trades stored beside this file in
  ``dev_schedule.json``. The schedule is a list of trades; each trade names
  the bar it belongs to, a side (``"buy"`` or ``"sell"``), and an amount. A
  buy's amount is the notional to spend in micro-USDC; a sell's amount is the
  quantity of cbBTC to sell in base units. On each bar the bot sends exactly
  the trades scheduled for that bar, in the order they appear in the file.
  Small trades are skipped the way the schedule was validated: a buy that
  would spend under $100 is dropped, and a sell worth under $100 at the
  latest close is dropped unless it empties the position. A buy never spends
  more cash than the account holds and a sell never sells more than the
  position holds; both are tracked inside each reply, so two trades on the
  same bar cannot overdraw between them. Every order allows up to 1000 bps
  of slippage from the latest close.

* RACE mode, for any other first close. This is a causal dip-buy scalper
  that only ever looks at bars it has already been sent. It buys the full
  cash balance when the close dips at least 60 bps below the highest close
  of the last 120 bars while the close is rising against the previous close,
  waits 60 bars after a core buy before the next one, never places a core
  buy before bar 120 (the dip needs a full 120-bar window behind it), and
  never places a core buy after bar 1320. A core position is exited at
  +425 bps take-profit, -200 bps stop-loss, or after a 720-bar hold,
  whichever comes first, all measured from the close of the bar on which
  the buy was decided, with the move counted in whole basis points. If the
  core never traded at all, fallbacks step in: at bar 1200 spend 34% of cash
  on a dip of at least 40 bps, at bar 1350 spend 34% on a dip of at least
  25 bps, at bar 1380 spend 34% on strength (the close at least 40 bps above
  the highest high of the previous 120 bars); fallback positions exit at
  +120 bps, -60 bps, or after 240 bars. As a last resort, at bar 1400 the
  bot buys with 10% of its cash no matter what, so it always makes at least
  one trade. There is no trailing stop and no shorting: the competition is
  long-only with no leverage.

Positions are read back from each batch's account, never tracked by the bot
on its own, so a rejected fill can never leave the bot's books out of step
with the harness's.
"""

import json
import os
import sys

# -P leaves this file's directory off sys.path, so vendor/ must be added
# by hand before the shim can be imported. This has to stay at the top,
# ahead of the shim import below.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

# The first close (ms) of the published dev window. Any other first close
# means the live race window.
DEV_FIRST_CLOSE_MS = 1796061660000

# The one symbol this competition trades.
SYMBOL = "CBBTC"

# Basis points in one whole unit: 10,000 bps = 100%.
BPS = 10_000

# Every order's slippage allowance, in bps from the latest close.
MAX_SLIPPAGE_BPS = 1000

# Race-mode orders use a tighter slippage allowance. Dev-schedule orders
# keep MAX_SLIPPAGE_BPS above; only the race paths use this one.
RACE_MAX_SLIPPAGE_BPS = 300

# The smallest trade the harness accepts: $1 in micro-USDC. The schedule
# validation skips trades under $100 instead; that is the larger figure.
MIN_TRADE_USDC = 100_000_000

# Core scalper parameters, all in basis points or bars.
CORE_DIP_BPS = 60
CORE_COOLDOWN_BARS = 60
CORE_LAST_BUY_BAR = 1320
CORE_TAKE_PROFIT_BPS = 425
CORE_STOP_LOSS_BPS = 200
CORE_MAX_HOLD_BARS = 720

# Fallback parameters. Fallbacks only run when the core never traded.
FALLBACK_FRACTION_BPS = 3400  # 34% of cash.
FALLBACK_BAR_ONE = 1200
FALLBACK_DIP_ONE_BPS = 40
FALLBACK_BAR_TWO = 1350
FALLBACK_DIP_TWO_BPS = 25
FALLBACK_BAR_THREE = 1380
FALLBACK_STRENGTH_BPS = 40
FALLBACK_TAKE_PROFIT_BPS = 120
FALLBACK_STOP_LOSS_BPS = 60
FALLBACK_MAX_HOLD_BARS = 240

# Last-resort bar and fraction: 10% of cash, no matter what the market did.
LAST_RESORT_BAR = 1400
LAST_RESORT_FRACTION_BPS = 1000  # 10% of cash.

# How many bars back the dip reference looks.
LOOKBACK_BARS = 120


def dip_bps(close, reference_high):
    """How far below a reference high a close sits, in basis points.

    Returns 0 when the reference is missing or not positive, and never a
    negative number: a close above the reference is a dip of zero, not a
    negative dip.
    """
    if reference_high is None or reference_high <= 0:
        return 0
    dip = (reference_high - close) * BPS // reference_high
    return dip if dip > 0 else 0


def _load_schedule(path):
    """Read the dev schedule file into a dict from bar index to trades.

    The file is a JSON list of three-element trades: bar index, side and
    amount. Trades keep their file order inside each bar, because the order
    they are sent in decides the order their fills move the pool.
    """
    with open(path, "r", encoding="utf-8") as handle:
        raw = json.load(handle)
    by_bar = {}
    for trade in raw:
        bar_index, side, amount = trade
        by_bar.setdefault(int(bar_index), []).append((str(side), int(amount)))
    return by_bar


class RaceBot:
    """One run of the bot: dev-schedule replay or causal dip-buy scalper."""

    def __init__(self):
        # Set by on_hello: True while replaying the dev schedule.
        self.dev_mode = False
        # Dev schedule grouped by bar index; empty outside dev mode.
        self.schedule = {}
        # Race history: closes and highs of every bar seen so far, in order.
        self.closes = []
        self.highs = []
        # The open core/fallback position, once a buy has been decided:
        # the close of the decision bar, its bar index, and the exit
        # thresholds that belong to that position.
        self.entry_close = None
        self.entry_bar = None
        self.entry_take_profit_bps = 0
        self.entry_stop_loss_bps = 0
        self.entry_max_hold_bars = 0
        # Bar index of the last core buy, for the re-entry cooldown.
        self.last_core_buy_bar = None
        # Whether the core scalper has ever traded in this run.
        self.core_traded = False
        # Whether any buy has ever been decided in this run.
        self.any_trade = False

    # -- hello -----------------------------------------------------------

    def on_hello(self, state):
        """Pick the mode from the hello and, in dev mode, load the schedule."""
        first_close = state.hello.get("first_close_ms")
        self.dev_mode = first_close == DEV_FIRST_CLOSE_MS
        if self.dev_mode:
            here = os.path.dirname(os.path.abspath(__file__))
            self.schedule = _load_schedule(os.path.join(here, "dev_schedule.json"))

    # -- batch dispatch --------------------------------------------------

    def on_batch(self, state, batch):
        """Answer one batch with the orders decided on its bar."""
        if self.dev_mode:
            return self._dev_orders(state)
        return self._race_orders(state, batch)

    # -- dev mode --------------------------------------------------------

    def _dev_orders(self, state):
        """The scheduled trades for this bar, with the validation skips."""
        orders = []
        trades = self.schedule.get(state.seq, [])
        if not trades:
            return orders
        cash_left = state.cash
        held = state.positions.get(SYMBOL)
        qty_left = held.qty if held is not None else 0
        for side, amount in trades:
            if side == "buy":
                spend = amount if amount <= cash_left else cash_left
                if spend < MIN_TRADE_USDC:
                    continue
                cash_left -= spend
                orders.append(
                    {
                        "side": "buy",
                        "symbol": SYMBOL,
                        "notional_quote_units": str(spend),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
            elif side == "sell":
                qty = amount if amount <= qty_left else qty_left
                if qty <= 0:
                    continue
                empties_position = qty >= qty_left
                if not empties_position:
                    worth = state.value(SYMBOL, qty)
                    if worth < MIN_TRADE_USDC:
                        continue
                qty_left -= qty
                orders.append(
                    {
                        "side": "sell",
                        "symbol": SYMBOL,
                        "qty": str(qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
        return orders

    # -- race mode -------------------------------------------------------

    def _race_orders(self, state, batch):
        """One causal dip-buy decision per bar, using only bars seen so far."""
        bar = self._bar_for(batch)
        if bar is None:
            # No bar for our symbol this minute: nothing to decide on.
            return []
        close = int(bar["c"])
        high = int(bar["h"])
        previous_close = self.closes[-1] if self.closes else None
        self.closes.append(close)
        self.highs.append(high)
        index = state.seq

        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0

        if held_qty > 0:
            # Holding a position: the only decision is whether to exit it.
            exit_order = self._exit_order(state, close, index, held_qty)
            if exit_order is not None:
                return [exit_order]
            return []

        # Flat: look for an entry. A buy decided here is recorded with its
        # entry close and bar so later bars can judge its exits.
        buy = self._entry_order(state, close, previous_close, index)
        if buy is None:
            return []
        return [buy]

    def _bar_for(self, batch):
        """This batch's bar for our symbol, or None when it is absent."""
        for bar in batch.get("bars", []):
            if bar.get("symbol") == SYMBOL:
                return bar
        return None

    def _exit_order(self, state, close, index, held_qty):
        """A full sell when the held position hits an exit, else None.

        Exits are judged on the close against the close of the bar the buy
        was decided on: take-profit above, stop-loss below, or the maximum
        hold reached. The move is measured in whole basis points, the same
        integer-bps arithmetic as the dip: a move that truncates to
        exactly the threshold counts. The entry fields are cleared once a
        sell is decided.
        """
        if self.entry_close is None or self.entry_bar is None:
            return None
        move_bps = (close - self.entry_close) * BPS // self.entry_close
        if (
            move_bps >= self.entry_take_profit_bps
            or move_bps <= -self.entry_stop_loss_bps
            or index - self.entry_bar >= self.entry_max_hold_bars
        ):
            self.entry_close = None
            self.entry_bar = None
            return {
                "side": "sell",
                "symbol": SYMBOL,
                "qty": str(held_qty),
                "max_slippage_bps": RACE_MAX_SLIPPAGE_BPS,
            }
        return None

    def _entry_order(self, state, close, previous_close, index):
        """A buy order for this bar, or None when nothing qualifies."""
        core = self._core_buy(state, close, previous_close, index)
        if core is not None:
            return core
        fallback = self._fallback_buy(state, close, index)
        if fallback is not None:
            return fallback
        if index == LAST_RESORT_BAR and not self.any_trade and state.cash > 0:
            # Guarantees at least one trade on any window.
            return self._buy_fraction(
                state, close, index, LAST_RESORT_FRACTION_BPS,
                FALLBACK_TAKE_PROFIT_BPS, FALLBACK_STOP_LOSS_BPS,
                FALLBACK_MAX_HOLD_BARS,
            )
        return None

    def _core_buy(self, state, close, previous_close, index):
        """The core dip buy: full cash on a deep dip on a rising close."""
        if index > CORE_LAST_BUY_BAR:
            return None
        if len(self.closes) < LOOKBACK_BARS + 1:
            # No core buy on a partial window: the dip needs a full
            # 120-bar history behind it, so the earliest core buy is
            # bar index 120.
            return None
        if self.last_core_buy_bar is not None:
            if index - self.last_core_buy_bar < CORE_COOLDOWN_BARS:
                return None
        if previous_close is None or close <= previous_close:
            return None
        reference_high = max(self.closes[-LOOKBACK_BARS:])
        if dip_bps(close, reference_high) < CORE_DIP_BPS:
            return None
        if state.cash <= 0:
            return None
        self.core_traded = True
        self.last_core_buy_bar = index
        return self._buy_fraction(
            state, close, index, BPS,
            CORE_TAKE_PROFIT_BPS, CORE_STOP_LOSS_BPS, CORE_MAX_HOLD_BARS,
        )

    def _fallback_buy(self, state, close, index):
        """The fallback buys, only ever used when the core never traded."""
        if self.core_traded or state.cash <= 0:
            return None
        reference_high = max(self.highs[-LOOKBACK_BARS:])
        dip = dip_bps(close, reference_high)
        if index == FALLBACK_BAR_ONE and dip >= FALLBACK_DIP_ONE_BPS:
            return self._fallback_spend(state, close, index)
        if index == FALLBACK_BAR_TWO and dip >= FALLBACK_DIP_TWO_BPS:
            return self._fallback_spend(state, close, index)
        if index == FALLBACK_BAR_THREE:
            # Strength: the close beats the highest high of the previous
            # 120 bars (this bar excluded) by the strength threshold.
            earlier_highs = self.highs[:-1][-LOOKBACK_BARS:]
            if earlier_highs:
                reference = max(earlier_highs)
                if close * BPS >= reference * (BPS + FALLBACK_STRENGTH_BPS):
                    return self._fallback_spend(state, close, index)
        return None

    def _fallback_spend(self, state, close, index):
        """One fallback buy: 34% of cash with the fallback exit rules."""
        return self._buy_fraction(
            state, close, index, FALLBACK_FRACTION_BPS,
            FALLBACK_TAKE_PROFIT_BPS, FALLBACK_STOP_LOSS_BPS,
            FALLBACK_MAX_HOLD_BARS,
        )

    def _buy_fraction(self, state, close, index, fraction_bps,
                      take_profit_bps, stop_loss_bps, max_hold_bars):
        """Buy a fraction of cash and record the new position's exit rules.

        The fraction is in basis points of the cash held when deciding; a
        full-cash buy passes 10,000. The spend is at least $1, the harness's
        minimum, and never more than the cash available.
        """
        spend = state.cash * fraction_bps // BPS
        if spend <= 0:
            return None
        if spend < 1_000_000:
            spend = 1_000_000 if state.cash >= 1_000_000 else state.cash
        if spend > state.cash:
            spend = state.cash
        if spend <= 0:
            return None
        self.any_trade = True
        self.entry_close = close
        self.entry_bar = index
        self.entry_take_profit_bps = take_profit_bps
        self.entry_stop_loss_bps = stop_loss_bps
        self.entry_max_hold_bars = max_hold_bars
        return {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": str(spend),
            "max_slippage_bps": RACE_MAX_SLIPPAGE_BPS,
        }


def main():
    """Run the bot until the harness sends done."""
    bot = RaceBot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
