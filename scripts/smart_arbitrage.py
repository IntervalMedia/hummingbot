"""Opt-in, paper-only Hummingbot V2 spot arbitrage and maker/hedge strategy."""
from decimal import Decimal
from itertools import islice, permutations
from typing import Literal

from pydantic import Field, model_validator

from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.core.data_type.common import OrderType
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase
from hummingbot.strategy_v2.smart_arbitrage import BPS, Leg, Venue, exposure, optimise, rates, walk

D = Decimal


class SmartArbitrageConfig(StrategyV2ConfigBase):
    script_file_name: str = "smart_arbitrage.py"
    pair: str = Field("BTC-USD", pattern=r"^[A-Z0-9]+-[A-Z0-9]+$")
    mode: Literal["scan", "paired", "xemm", "auto"] = "scan"
    # Illustrative schedules only. Each value is a list of (USD threshold, maker bps, taker bps).
    schedules: dict[str, list[tuple[Decimal, Decimal, Decimal]]] = Field(
        default={
            "coinbase_advanced_trade_paper_trade": [(0, 40, 60), (10000, 25, 40), (50000, 15, 25)],
            "kraken_paper_trade": [(0, 25, 40), (10000, 20, 35), (50000, 14, 24)],
        }, validate_default=True)
    volume_30d_usd: dict[str, Decimal] = Field(default_factory=dict)
    min_quote: Decimal = Field(D(25), gt=0)
    max_quote: Decimal = Field(D(250), gt=0)
    steps: int = Field(24, ge=1, le=100)
    min_edge_bps: Decimal = Field(D(15), ge=0)
    xemm_edge_bps: Decimal = Field(D(8), ge=0)
    latency_bps: Decimal = Field(D(4), ge=0)
    slippage_bps: Decimal = Field(D(8), ge=0)
    hedge_slippage_bps: Decimal = Field(D(3), ge=0)
    emergency_slippage_bps: Decimal = Field(D(15), ge=0)
    fill_probability: Decimal = Field(D("0.35"), gt=0, le=1)
    book_timeout: float = Field(2.5, gt=0)
    maker_timeout: float = Field(10, gt=0)
    order_timeout: float = Field(15, gt=5)
    cooldown: float = Field(10, ge=0)

    @model_validator(mode="after")
    def validate_routes(self):
        if self.controllers_config or self.min_quote > self.max_quote or len(self.schedules) != 2:
            raise ValueError("Use two paper venues, ordered quote limits and no controllers")
        if self.volume_30d_usd.keys() - self.schedules.keys():
            raise ValueError("Unknown fee volume venue")
        for name, schedule in self.schedules.items():
            if not name.endswith("_paper_trade"):
                raise ValueError("Paper venues required")
            rates(schedule, self.volume_30d_usd.get(name, D(0)))
        return self

    def update_markets(self, markets):
        for name in self.schedules:
            markets.setdefault(name, set()).add(self.pair)
        return markets


class SmartArbitrage(StrategyV2Base):
    def __init__(self, connectors, config: SmartArbitrageConfig):
        if set(connectors) != set(config.schedules) or not all(
            isinstance(c, PaperTradeExchange) for c in connectors.values()
        ):
            raise ValueError("Only native PaperTradeExchange instances are permitted")
        super().__init__(connectors, config)
        self.books = {}
        self.legs = {}
        self.route = None
        self.ranked = []
        self.halt_reason = ""
        self.next_entry = 0
        self.recovering = False
        self.recovery_reserve = D(0)
        self.model_net = D(0)
        self.last_result = "No closed cycles"

    def _venue(self, name):
        connector = self.connectors[name]
        if not connector.ready:
            self.books.pop(name, None)
            return None
        pair = self.config.pair
        book = connector.get_order_book(pair)
        version = (book.snapshot_uid, book.last_diff_uid)
        previous, updated = self.books.get(name, (None, None))
        if previous is not None and version != previous:
            updated = self.current_timestamp
        self.books[name] = (version, updated)
        if updated is None or self.current_timestamp - updated > self.config.book_timeout:
            return None

        def levels(rows):
            return tuple((D(str(r.price)), D(str(r.amount))) for r in islice(rows, 25))

        bids, asks = levels(book.bid_entries()), levels(book.ask_entries())
        if not bids or not asks or any(
            not x.is_finite() or x <= 0 for row in bids + asks for x in row
        ) or bids[0][0] >= asks[0][0]:
            return None
        base, quote = pair.split("-")
        fees = rates(self.config.schedules[name], self.config.volume_30d_usd.get(name, D(0)))
        return Venue(name, bids, asks, connector.get_available_balance(quote),
                     connector.get_available_balance(base), *fees)

    def _quantize(self, venue, quantity):
        return self.connectors[venue].quantize_order_amount(self.config.pair, quantity)

    def _submit(self, venue, buying, amount, price=None):
        passive = price is not None
        kind = OrderType.LIMIT if passive else OrderType.MARKET
        place = self.buy if buying else self.sell
        order_id = place(venue, self.config.pair, amount, kind, price if passive else D("NaN"))
        if not order_id or order_id in self.legs:
            raise RuntimeError("Missing or reused order ID")
        self.legs[order_id] = Leg(venue, buying, amount, self.current_timestamp, passive)

    def _start(self, route):
        self.route = route
        self.recovering = False
        if route.maker:
            buying = route.maker == route.buy
            price = (route.cost if buying else route.proceeds) / route.quantity
            connector = self.connectors[route.maker]
            price = connector.quantize_order_price(self.config.pair, price)
            opposite = connector.get_price(self.config.pair, buying)
            if not price.is_finite() or price <= 0 or not opposite.is_finite() or (price >= opposite if buying else price <= opposite):
                self.route = None
                return
            worse = price * route.quantity > route.cost if buying else price * route.quantity < route.proceeds
            if worse:
                self.route = None
                return
            self._submit(route.maker, buying, route.quantity, price)
        else:
            self._submit(route.buy, True, route.quantity)
            self._submit(route.sell, False, route.quantity)

    def _cancel_makers(self):
        for oid, leg in list(self.legs.items()):
            if leg.passive and not leg.done and not leg.cancelling:
                leg.cancelling = True
                self.cancel(leg.venue, self.config.pair, oid)

    def _maker_valid(self, venues):
        route = self.route
        if not all(venues):
            return False
        by_name = {v.name: v for v in venues}
        buy, sell = by_name[route.buy], by_name[route.sell]
        maker_buy = route.maker == buy.name
        cost = route.cost if maker_buy else walk(buy.asks, route.quantity)
        proceeds = walk(sell.bids, route.quantity) if maker_buy else route.proceeds
        if cost is None or proceeds is None:
            return False
        buy_fee = buy.maker if maker_buy else buy.taker
        sell_fee = sell.taker if maker_buy else sell.maker
        required = self.config.xemm_edge_bps + self.config.latency_bps + self.config.hedge_slippage_bps
        return (proceeds - cost) * BPS >= cost * (buy_fee + required) + proceeds * sell_fee

    def _manage(self, venues):
        now = self.current_timestamp
        for leg in list(self.legs.values()):
            if leg.done:
                continue
            age = now - leg.started
            if age > self.config.order_timeout + (self.config.maker_timeout if leg.passive else 0):
                self.halt_reason = "Order outcome unknown. Reconcile paper orders before restarting."
                self._cancel_makers()
                return
            if leg.passive and (age >= self.config.maker_timeout or leg.filled or not self._maker_valid(venues)):
                self._cancel_makers()

        # For paired orders, wait for both terminal events before repairing any difference.
        active = any(not leg.done for leg in self.legs.values())
        if active and not self.route.maker:
            return
        delta = exposure(self.legs.values(), include_pending=True)
        if abs(delta) > D("1e-12"):
            buying = delta < 0
            venue = self.route.buy if buying else self.route.sell
            # Paper market fills are emitted from float book rows. Snap only
            # numerical noise back to the same 1e-7 lot grid used by the connector.
            rounded = abs(delta).quantize(D("1e-7"))
            amount = self._quantize(venue, rounded if abs(rounded - abs(delta)) <= D("1e-12") else abs(delta))
            if amount <= 0 or self.recovering:
                self.halt_reason = "Residual exposure after rounding or recovery"
                self._cancel_makers()
                return
            emergency = not self.route.maker or any(
                not leg.passive and leg.done and leg.quantity - leg.filled > D("1e-12")
                for leg in self.legs.values()
            )
            if emergency:
                if active:
                    return
                self.recovering = True
                reference = self.route.cost / self.route.quantity
                self.recovery_reserve += amount * reference * self.config.emergency_slippage_bps / BPS
            self._submit(venue, buying, amount)
        elif not active:
            self.last_result = f"Closed cycle, {len(self.legs)} orders, residual {delta}"
            self.legs.clear()
            self.route = None
            self.next_entry = now + self.config.cooldown

    def on_tick(self):
        if self.halt_reason:
            return
        try:
            venues = [self._venue(name) for name in self.config.schedules]
            self.ranked = []
            if all(venues):
                for buy, sell in permutations(venues):
                    for maker in (None, buy.name, sell.name):
                        if (maker and self.config.mode == "paired") or (not maker and self.config.mode == "xemm"):
                            continue
                        route = optimise(buy, sell, maker, self.config, self._quantize)
                        if route:
                            self.ranked.append(route)
                self.ranked.sort(key=lambda r: r.score, reverse=True)
            if self.route:
                self._manage(venues)
            elif self.ranked and self.config.mode != "scan" and self.current_timestamp >= self.next_entry:
                self._start(self.ranked[0])
        except Exception as exc:
            self.halt_reason = str(exc) or type(exc).__name__
            self.logger().exception("Paper route halted")
            self._cancel_makers()

    def did_fill_order(self, event):
        leg = self.legs.get(event.order_id)
        if leg:
            try:
                before = leg.filled
                leg.fill(event.exchange_trade_id, event.amount)
                if leg.filled != before:
                    fee = rates(self.config.schedules[leg.venue],
                                self.config.volume_30d_usd.get(leg.venue, D(0)))[0 if leg.passive else 1]
                    self.model_net += event.price * event.amount * ((-1 if leg.buying else 1) - fee / BPS)
            except ValueError as exc:
                self.halt_reason = str(exc)
                self._cancel_makers()

    def _terminal(self, event):
        leg = self.legs.get(event.order_id)
        if leg:
            leg.done = True

    def did_complete_buy_order(self, event):
        leg = self.legs.get(event.order_id)
        if leg and not leg.filled:
            self.halt_reason = "Completion without fill data"
        self._terminal(event)

    did_complete_sell_order = did_complete_buy_order
    did_cancel_order = _terminal
    did_fail_order = _terminal
    did_expire_order = _terminal

    async def on_stop(self):
        self._cancel_makers()
        if self.legs:
            self.logger().warning("Stopping with tracked paper orders. Check balances before restart.")
        await super().on_stop()

    def format_status(self):
        lines = [f"Paper {self.config.mode} | {self.halt_reason or self.last_result}",
                 f"Base delta {exposure(self.legs.values())} | recovery reserve {self.recovery_reserve}",
                 f"Model cash flow after reserve {self.model_net - self.recovery_reserve:.6f}"]
        for name, schedule in self.config.schedules.items():
            maker, taker = rates(schedule, self.config.volume_30d_usd.get(name, D(0)))
            lines.append(f"{name} maker/taker bps {maker}/{taker}")
        for route in self.ranked:
            lines.append(f"{route.buy} -> {route.sell} maker={route.maker or 'none'} "
                         f"qty={route.quantity} estimated net={route.net:.6f} score={route.score:.6f}")
        return "\n".join(lines)
