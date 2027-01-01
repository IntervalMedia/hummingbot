"""Decimal pricing and fill accounting for the two-venue paper strategy."""
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import accumulate
from typing import Callable

D = Decimal
BPS = D(10000)
Levels = tuple[tuple[Decimal, Decimal], ...]


@dataclass(frozen=True)
class Venue:
    name: str
    bids: Levels
    asks: Levels
    cash: Decimal
    base: Decimal
    maker: Decimal
    taker: Decimal


def rates(schedule, volume):
    """Rows are (minimum trailing USD volume, maker bps, taker bps)."""
    if not volume.is_finite() or volume < 0 or not schedule:
        raise ValueError("Invalid volume or empty fee schedule")
    rows = sorted(schedule)
    if rows[0][0] != 0 or len({row[0] for row in rows}) != len(rows):
        raise ValueError("Fee thresholds must be unique and start at zero")
    for threshold, maker, taker in rows:
        if not all(x.is_finite() for x in (threshold, maker, taker)) or not (
            -BPS < maker < BPS and 0 <= taker < BPS
        ):
            raise ValueError("Invalid fee tier")
    return next((m, t) for v, m, t in reversed(rows) if v <= volume)


def walk(levels, quantity):
    total = D(0)
    for price, size in levels:
        take = min(size, quantity)
        total += price * take
        quantity -= take
        if quantity == 0:
            return total
    return None


@dataclass(frozen=True)
class Route:
    buy: str
    sell: str
    maker: str | None
    quantity: Decimal
    cost: Decimal
    proceeds: Decimal
    net: Decimal
    probability: Decimal

    @property
    def score(self):
        return self.net * self.probability


def optimise(buy: Venue, sell: Venue, maker: str | None, config, quantize: Callable, eligible=None):
    """Search depth boundaries and a notional grid, subject to both balances."""
    passive_buy = maker == buy.name
    passive_sell = maker == sell.name
    bid = buy.bids[0][0] if passive_buy else buy.asks[0][0]
    buy_rate = buy.maker if passive_buy else buy.taker
    sell_rate = sell.maker if passive_sell else sell.taker
    buffer = config.latency_bps + (config.hedge_slippage_bps if maker else config.slippage_bps)
    budget = min(config.max_quote, buy.cash / (1 + (max(buy_rate, 0) + buffer) / BPS))
    cap = min(budget / bid, sell.base)
    if cap <= 0:
        return None
    asks = ((bid, cap),) if passive_buy else buy.asks
    bids = ((sell.asks[0][0], cap),) if passive_sell else sell.bids
    candidates = {cap * i / config.steps for i in range(1, config.steps + 1)}
    for side in (asks, bids):
        candidates.update(accumulate(q for _, q in side))
    remaining, affordable = budget, D(0)
    for price, size in asks:
        take = min(size, remaining / price)
        affordable += take
        remaining -= take * price
        if remaining <= 0:
            break
    candidates.add(affordable)
    best = None
    for raw in sorted(candidates):
        if not 0 < raw <= cap:
            continue
        q = min(quantize(v.name, raw) for v in (buy, sell))
        if q <= 0 or any(quantize(v.name, q) != q for v in (buy, sell)):
            continue
        cost, proceeds = walk(asks, q), walk(bids, q)
        if cost is None or proceeds is None or not config.min_quote <= cost <= budget:
            continue
        if cost + proceeds > config.gross_limit:
            continue
        if eligible and not (eligible(buy.name, q, cost, passive_buy)
                             and eligible(sell.name, q, proceeds, passive_sell)):
            continue
        net = proceeds - cost - (cost * (buy_rate + buffer) + proceeds * sell_rate) / BPS
        minimum = config.xemm_edge_bps if maker else config.min_edge_bps
        if net <= 0 or net * BPS < minimum * cost:
            continue
        if best is None or net > best.net:
            best = Route(buy.name, sell.name, maker, q, cost, proceeds, net,
                         config.fill_probability if maker else D(1))
    return best


@dataclass
class Leg:
    venue: str
    buying: bool
    quantity: Decimal
    started: float
    passive: bool = False
    filled: Decimal = D(0)
    done: bool = False
    cancelling: bool = False
    seen: set[str] = field(default_factory=set)

    def fill(self, trade_id, amount):
        if trade_id and trade_id in self.seen:
            return
        if self.done or not trade_id or not amount.is_finite() or amount <= 0:
            raise ValueError("Unidentifiable or late fill")
        if self.filled + amount > self.quantity + D("1e-12"):
            raise ValueError("Overfill")
        self.seen.add(trade_id)
        self.filled += amount


def exposure(legs, include_pending=False):
    """Signed base balance change. Pending market orders reserve hedge quantity."""
    return sum((1 if leg.buying else -1) * (
        leg.quantity if include_pending and not leg.done and not leg.passive else leg.filled
    ) for leg in legs)
