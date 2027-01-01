"""Opt-in, paper-only Hummingbot V2 spot arbitrage and maker/hedge strategy."""
import json
from dataclasses import asdict
from decimal import Decimal
from itertools import islice, permutations
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.core.data_type.common import OrderType
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase
from hummingbot.strategy_v2.arbitrage_journal import Journal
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
    journal_path: str = Field("smart-arbitrage.sqlite3", min_length=1)
    profile_path: str = ""
    profile_max_age: float = Field(86400, gt=0)
    daily_loss: Decimal = Field(D(50), gt=0)
    gross_limit: Decimal = Field(D(550), gt=0)
    record_depth: bool = False
    max_skew: float = Field(1, ge=0)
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
        self._init_audit()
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

    def _init_audit(self):
        self.audit = Journal(self.config.journal_path)
        self.audit.bind(self.config.pair, self.config.schedules)
        self.rules = {}
        self.volumes = {}
        self.refresh_at = 0
        self.checked = False
        self.opening = {}
        self.recovery_cost = D(0)

    def _balances(self):
        return {name: [c.get_balance(asset) for asset in self.config.pair.split("-")]
                for name, c in self.connectors.items()}

    def _check_start(self):
        outstanding = [o.order_id for c in self.connectors.values() for o in c.queued_orders]
        outstanding.extend(o.client_order_id for c in self.connectors.values() for o in c.limit_orders)
        if outstanding or self.audit.state("pending"):
            self.audit.record(self.current_timestamp, "restart", outstanding=outstanding,
                              balances=self._balances(), pending=self.audit.state("pending"))
            raise RuntimeError("Reconcile previous paper cycle and connector orders before restart")
        self.checked = True

    def _refresh(self):
        now, cfg = self.current_timestamp, self.config
        if now < self.refresh_at:
            return
        self.refresh_at = now + 60
        if cfg.profile_path:
            profile = json.loads(Path(cfg.profile_path).read_text(), parse_float=D)
            age = now - float(profile["timestamp"])
            if profile["pair"] != cfg.pair or not 0 <= age <= cfg.profile_max_age:
                raise ValueError("Stale or mismatched venue profile")
            self.refresh_at = min(self.refresh_at, now + cfg.profile_max_age - age)
            for name in cfg.schedules:
                row = profile["venues"][name]
                values = tuple(D(row[k]) for k in ("step", "tick", "min_base", "max_base", "min_quote"))
                if any(not x.is_finite() or x <= 0 for x in values) or values[2] > values[3]:
                    raise ValueError("Invalid venue rules")
                self.rules[name] = values
                self.volumes[name] = D(row["volume_30d_usd"])
        elif cfg.mode != "scan":
            raise ValueError("Paper execution requires a current venue profile")
        else:
            self.volumes = dict(cfg.volume_30d_usd)
            if cfg.pair.endswith("-USD"):
                for name in cfg.schedules:
                    if name not in self.volumes:
                        self.volumes[name] = self.audit.volume(now, name)

    def _eligible(self, name, quantity, value, maker=False):
        if name not in self.rules:
            return self.config.mode == "scan"
        step, tick, low, high, minimum = self.rules[name]
        return (low <= quantity <= high and quantity % step == 0 and value >= minimum
                and (not maker or value / quantity % tick == 0))

    def _halt(self, reason):
        self.halt_reason = reason or "Unknown paper failure"
        self.logger().error("Paper arbitrage halted: %s", reason)
        try:
            self.audit.record(self.current_timestamp, "halt", reason=self.halt_reason)
        finally:
            self._cancel_makers()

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
        fees = rates(self.config.schedules[name], self.volumes.get(name, D(0)))
        return Venue(name, bids, asks, connector.get_available_balance(quote),
                     connector.get_available_balance(base), *fees)

    def _quantize(self, venue, quantity):
        if venue in self.rules:
            quantity -= quantity % self.rules[venue][0]
        return self.connectors[venue].quantize_order_amount(self.config.pair, quantity)

    def _submit(self, venue, buying, amount, price=None):
        passive = price is not None
        kind = OrderType.LIMIT if passive else OrderType.MARKET
        place = self.buy if buying else self.sell
        self.audit.record(self.current_timestamp, "intent", venue=venue, buying=buying,
                          amount=amount, price=price, recovery=self.recovering)
        order_id = place(venue, self.config.pair, amount, kind, price if passive else D("NaN"))
        if not order_id or order_id in self.legs:
            raise RuntimeError("Missing or reused order ID")
        self.legs[order_id] = Leg(venue, buying, amount, self.current_timestamp, passive)
        self.audit.record(self.current_timestamp, "order", oid=order_id, venue=venue,
                          buying=buying, amount=amount, price=price)

    def _begin(self):
        self.gross_cash = D(0)
        self.opening = self._balances()
        self.recovery_cost = D(0)
        self.audit.record(self.current_timestamp, "begin", balances=self.opening, route=asdict(self.route))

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
            if worse or not self._eligible(route.maker, route.quantity, price * route.quantity, True):
                self.route = None
                return
            self._begin()
            self._submit(route.maker, buying, route.quantity, price)
        else:
            self._begin()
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
                self._halt("Order outcome unknown. Reconcile paper orders before restarting.")
                return
            if leg.passive and (age >= self.config.maker_timeout or leg.filled or not self._maker_valid(venues)):
                self._cancel_makers()

        # For paired orders, wait for both terminal events before repairing any difference.
        active = any(not leg.done for leg in self.legs.values())
        if active and not self.route.maker:
            return
        delta = exposure(self.legs.values(), include_pending=True)
        if not active:
            # PaperTradeExchange books all rows before emitting the first fill.
            # Reconcile only at terminal boundaries to include base and quote fees once.
            balances = self._balances()
            delta, realised = (sum(balances[k][i] - v[i] for k, v in self.opening.items()) for i in (0, 1))
            self.audit.record(now, "settlement", balances=balances, delta=delta,
                              base_fee=exposure(self.legs.values()) - delta, cash_flow=realised,
                              quote_fee=self.gross_cash - realised)
        if abs(delta) > D("1e-12"):
            buying = delta < 0
            venue = self.route.buy if buying else self.route.sell
            # Paper market fills are emitted from float book rows. Snap only
            # numerical noise back to the same 1e-7 lot grid used by the connector.
            rounded = abs(delta).quantize(D("1e-7"))
            amount = self._quantize(venue, rounded if abs(rounded - abs(delta)) <= D("1e-12") else abs(delta))
            if amount <= 0 or self.recovering:
                self._halt("Residual exposure after rounding or recovery")
                return
            # Once a full hedge has settled, a remaining base fee is also a
            # recovery. Never loop submitting fee-sized corrections.
            fee_residual = not active and abs(delta - exposure(self.legs.values())) > D("1e-12")
            emergency = not self.route.maker or (fee_residual and any(
                not leg.passive for leg in self.legs.values()
            )) or any(
                not leg.passive and leg.done and leg.quantity - leg.filled > D("1e-12")
                for leg in self.legs.values()
            )
            if emergency:
                if active:
                    return
                self.recovering = True
                reference = self.route.cost / self.route.quantity
                self.recovery_reserve += amount * reference * self.config.emergency_slippage_bps / BPS
            target = next((v for v in venues if v and v.name == venue), None)
            value = walk(target.asks if buying else target.bids, amount) if target else None
            if (not value or not self._eligible(venue, amount, value) or value > self.config.gross_limit
                    or (target.cash < value * (1 + target.taker / BPS) if buying else target.base < amount)):
                self._halt("Cannot safely hedge residual on available depth, rules or balances")
                return
            self._submit(venue, buying, amount)
        elif not active:
            self.audit.record(now, "close", realised=realised, delta=delta, recovery_cost=self.recovery_cost)
            self.last_result = f"Closed cycle, {len(self.legs)} orders, residual {delta}"
            self.legs.clear()
            self.route = None
            self.next_entry = now + self.config.cooldown
            if self.audit.daily_net(now) <= -self.config.daily_loss:
                self._halt("Daily realised loss limit")

    def on_tick(self):
        if self.halt_reason:
            return
        try:
            now = self.current_timestamp
            if not self.checked:
                self._check_start()
            if Path(self.config.journal_path + ".stop").exists() or self.audit.state("halt"):
                self._halt(self.audit.state("halt") or "Operator stop switch")
                return
            self._refresh()
            venues = [self._venue(name) for name in self.config.schedules]
            self.ranked = []
            if self.route and not all(c.ready for c in self.connectors.values()):
                self._halt("Connector disconnected with active cycle")
                return
            if all(venues):
                times = [self.books[v.name][1] for v in venues]
                if max(times) - min(times) > self.config.max_skew:
                    venues = [None, None]
                elif self.config.record_depth:
                    self.audit.record(now, "book", pair=self.config.pair, times=times,
                                      venues=[asdict(v) for v in venues])
            if all(venues):
                for buy, sell in permutations(venues):
                    for maker in (None, buy.name, sell.name):
                        if (maker and self.config.mode == "paired") or (not maker and self.config.mode == "xemm"):
                            continue
                        route = optimise(buy, sell, maker, self.config, self._quantize, self._eligible)
                        if route:
                            self.ranked.append(route)
                self.ranked.sort(key=lambda r: r.score, reverse=True)
                if self.ranked:
                    self.audit.record(now, "estimate", **asdict(self.ranked[0]))
            if self.route:
                self._manage(venues)
            elif self.ranked and self.config.mode != "scan" and self.current_timestamp >= self.next_entry:
                if self.audit.daily_net(now) <= -self.config.daily_loss:
                    self._halt("Daily realised loss limit")
                    return
                self._start(self.ranked[0])
        except Exception as exc:
            self._halt(str(exc) or type(exc).__name__)

    def did_fill_order(self, event):
        leg = self.legs.get(event.order_id)
        if leg:
            try:
                before = leg.filled
                leg.fill(event.exchange_trade_id, event.amount)
                if leg.filled != before:
                    fee = rates(self.config.schedules[leg.venue],
                                self.volumes.get(leg.venue, D(0)))[0 if leg.passive else 1]
                    self.gross_cash += event.price * event.amount * (-1 if leg.buying else 1)
                    self.model_net += event.price * event.amount * ((-1 if leg.buying else 1) - fee / BPS)
                    if self.recovering:
                        reference = (self.route.cost if leg.buying else self.route.proceeds) / self.route.quantity
                        self.recovery_cost += (event.price - reference) * event.amount * (1 if leg.buying else -1)
                    self.audit.record(self.current_timestamp, "fill", venue=leg.venue, oid=event.order_id,
                                      trade=event.exchange_trade_id, amount=event.amount, price=event.price,
                                      buying=leg.buying, delta=exposure(self.legs.values()), recovery=self.recovering)
            except Exception as exc:
                self._halt(str(exc))

    def _terminal(self, event):
        leg = self.legs.get(event.order_id)
        if leg:
            leg.done = True
            self.audit.record(self.current_timestamp, "terminal", oid=event.order_id, amount=leg.filled,
                              outcome=type(event).__name__)

    def did_complete_buy_order(self, event):
        leg = self.legs.get(event.order_id)
        if leg and not leg.filled:
            self._halt("Completion without fill data")
        self._terminal(event)

    did_complete_sell_order = did_complete_buy_order
    did_cancel_order = _terminal
    did_expire_order = _terminal

    def did_fail_order(self, event):
        if event.order_id in self.legs:
            self.logger().error("Paper order failed: %s", event.order_id)
        self._terminal(event)

    async def on_stop(self):
        self._cancel_makers()
        if self.legs:
            self.logger().warning("Stopping with tracked paper orders. Check balances before restart.")
        await super().on_stop()
        if not self.legs or all(leg.done for leg in self.legs.values()):
            self.audit.db.close()

    def format_status(self):
        lines = [f"Paper {self.config.mode} | {self.halt_reason or self.last_result}",
                 f"Base delta {exposure(self.legs.values())} | recovery reserve {self.recovery_reserve}",
                 f"Model cash flow after reserve {self.model_net - self.recovery_reserve:.6f}"]
        for name, schedule in self.config.schedules.items():
            maker, taker = rates(schedule, self.volumes.get(name, D(0)))
            lines.append(f"{name} maker/taker bps {maker}/{taker}")
        for route in self.ranked:
            lines.append(f"{route.buy} -> {route.sell} maker={route.maker or 'none'} "
                         f"qty={route.quantity} estimated net={route.net:.6f} score={route.score:.6f}")
        return "\n".join(lines)
