from decimal import Decimal as D
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from hummingbot.core.data_type.common import OrderType
from hummingbot.strategy_v2.smart_arbitrage import Leg, Venue, exposure, optimise, rates
from scripts.smart_arbitrage import SmartArbitrage, SmartArbitrageConfig


class PricingTests(TestCase):
    def test_tiers(self):
        rows = [(D(1000), D(-1), D(5)), (D(0), D(10), D(20))]
        self.assertEqual(rates(rows, D(999)), (10, 20))
        self.assertEqual(rates(rows, D(1000)), (-1, 5))
        for invalid in ([], rows[:1], rows + rows):
            with self.assertRaises(ValueError):
                rates(invalid, D(1))

    def test_configuration(self):
        config = SmartArbitrageConfig()
        self.assertEqual(config.mode, "scan")
        self.assertEqual(config.update_markets({}), {k: {"BTC-USD"} for k in config.schedules})
        for kwargs in (dict(mode="live"), dict(min_quote=500), dict(fill_probability=2),
                       dict(controllers_config=["other.yml"]), dict(schedules={"live": [(0, 0, 0)],
                                                                             "b_paper_trade": [(0, 1, 1)]})):
            with self.assertRaises(ValueError):
                SmartArbitrageConfig(**kwargs)
        with self.assertRaises(ValueError):
            SmartArbitrage({k: object() for k in config.schedules}, config)

    def test_absolute_net_and_depth(self):
        cfg = SmartArbitrageConfig(slippage_bps=0, latency_bps=0, steps=10)
        a = Venue("a", ((D(99), D(1)),), ((D(100), D(1)), (D(110), D(2))), D(900), D(1), D(0), D(0))
        b = Venue("b", ((D(105), D(4)),), ((D(106), D(4)),), D(900), D(4), D(0), D(0))
        quantize = lambda _, q: q
        result = optimise(a, b, None, cfg, quantize)
        self.assertEqual((result.quantity, result.net), (1, 5))
        self.assertIsNone(optimise(b, a, None, cfg, quantize))
        self.assertIsNone(optimise(a, b, None, cfg, lambda _, q: D(0)))
        self.assertIsNone(optimise(a, b, None, SmartArbitrageConfig(min_edge_bps=600), quantize))
        for maker in ("a", "b"):
            r = optimise(a, b, maker, cfg, quantize)
            self.assertEqual(r.score, r.net * D("0.35"))
            self.assertLessEqual(r.cost, cfg.max_quote)

    def test_fill_reservations(self):
        leg = Leg("a", True, D(1), 0)
        leg.fill("1", D(".5"))
        leg.fill("1", D(".5"))
        with self.assertRaises(ValueError):
            leg.fill("2", D(".6"))
        self.assertEqual(exposure([leg]), D(".5"))
        self.assertEqual(exposure([leg], True), 1)


class StrategyTests(TestCase):
    """Exercise the actual script methods against deterministic connector doubles."""
    def setUp(self):
        config = SmartArbitrageConfig(mode="paired", max_quote=100)
        self.a, self.b = config.schedules
        self.books = {}
        connectors = {}
        for name, price in ((self.a, 100), (self.b, 105)):
            book = SimpleNamespace(snapshot_uid=1, last_diff_uid=0)
            book.bid_entries = lambda p=price: [SimpleNamespace(price=p-1, amount=5)]
            book.ask_entries = lambda p=price: [SimpleNamespace(price=p, amount=5)]
            self.books[name] = book
            connectors[name] = SimpleNamespace(
                ready=True, get_order_book=lambda pair, b=book: b, get_available_balance=lambda _: D(500),
                quantize_order_amount=lambda pair, q: q, quantize_order_price=lambda pair, p: p,
                get_price=lambda pair, buying, p=price: D(p if buying else p-1))
        # Use a plain receiver so the tests need no Cython clock, scheduler or network.
        names = ("_venue", "_quantize", "_submit", "_start", "_cancel_makers", "_manage", "_maker_valid",
                 "on_tick", "did_fill_order", "_terminal", "did_complete_buy_order", "format_status")
        cls = type("Receiver", (), {name: getattr(SmartArbitrage, name) for name in names})
        self.bot = cls()
        self.bot.__dict__.update(config=config, connectors=connectors, books={}, legs={}, route=None, ranked=[],
                                 halt_reason="", next_entry=0, current_timestamp=1, recovering=False,
                                 recovery_reserve=D(0), model_net=D(0), last_result="", logger=Mock(),
                                 buy=Mock(side_effect=["buy", "buy2"]), sell=Mock(side_effect=["sell", "sell2"]),
                                 cancel=Mock())
        self.bot.on_tick()
        self.assertFalse(self.bot.legs)
        for book in self.books.values():
            book.last_diff_uid = 1

    def fill(self, oid, amount, key="1"):
        self.bot.did_fill_order(SimpleNamespace(order_id=oid, amount=D(amount), price=D(100), exchange_trade_id=key))

    def test_scan_and_stale(self):
        self.bot.config.mode = "scan"
        self.bot.on_tick()
        self.assertTrue(self.bot.ranked)
        self.assertFalse(self.bot.legs)
        self.bot.current_timestamp = 5
        self.bot.on_tick()
        self.assertFalse(self.bot.ranked)

    def test_paired_recovery(self):
        bot = self.bot
        bot.on_tick()
        self.assertEqual(len(bot.legs), 2, bot.halt_reason)
        self.fill("buy", 1)
        bot.did_complete_buy_order(SimpleNamespace(order_id="buy"))
        self.fill("sell", ".4")
        bot._terminal(SimpleNamespace(order_id="sell"))
        bot.on_tick()
        self.assertEqual(bot.legs["sell2"].quantity, D(".6"))
        self.assertEqual(bot.recovery_reserve, D(".09"))
        bot.on_tick()
        self.assertEqual(bot.sell.call_count, 2)
        self.fill("sell2", ".6")
        bot._terminal(SimpleNamespace(order_id="sell2"))
        bot.on_tick()
        self.assertFalse(bot.legs)
        self.assertIn("Closed cycle", bot.format_status())

    def test_zero_fill_and_failed_recovery(self):
        bot = self.bot
        bot.on_tick()
        self.fill("sell", 1)
        for oid in ("buy", "sell"):
            bot._terminal(SimpleNamespace(order_id=oid))
        bot.on_tick()
        self.assertEqual(bot.legs["buy2"].quantity, 1)
        bot._terminal(SimpleNamespace(order_id="buy2"))
        bot.on_tick()
        self.assertIn("Residual", bot.halt_reason)

    def test_maker_partial_and_cancel_race(self):
        bot = self.bot
        bot.config.mode = "xemm"
        bot.on_tick()
        oid, = bot.legs
        self.assertTrue(bot.legs[oid].passive)
        self.assertEqual((bot.buy if oid == "buy" else bot.sell).call_args.args[3], OrderType.LIMIT)
        hedge = "sell" if oid == "buy" else "buy"
        self.fill(oid, ".3")
        cash = bot.model_net
        self.fill(oid, ".3")
        self.assertEqual(bot.model_net, cash)
        bot.on_tick()
        bot.cancel.assert_called_once()
        self.assertEqual(bot.legs[hedge].quantity, D(".3"))
        self.fill(oid, ".1", "2")
        bot._terminal(SimpleNamespace(order_id=oid))
        bot.on_tick()
        self.assertEqual(bot.legs[hedge + "2"].quantity, D(".1"))
        bot.on_tick()
        self.assertEqual(len(bot.legs), 3)

    def test_unknown_outcome(self):
        self.bot.on_tick()
        self.bot.current_timestamp = 20
        self.bot.on_tick()
        self.assertIn("unknown", self.bot.halt_reason)
        self.assertEqual(len(self.bot.legs), 2)

    def test_unprofitable_hedge_cancels_maker(self):
        bot = self.bot
        bot.config.mode = "xemm"
        bot.on_tick()
        bot.on_tick()
        bot.cancel.assert_not_called()
        for book in self.books.values():
            book.bid_entries = lambda: [SimpleNamespace(price=98, amount=5)]
            book.ask_entries = lambda: [SimpleNamespace(price=105, amount=5)]
        bot.on_tick()
        bot.cancel.assert_called_once()

    def test_insufficient_inventory(self):
        for venue in self.bot.connectors.values():
            venue.get_available_balance = lambda _: D(0)
        self.bot.on_tick()
        self.assertFalse(self.bot.legs)

    def test_fill_without_id_halts(self):
        self.bot.on_tick()
        self.fill("buy", ".1", "")
        self.assertIn("Unidentifiable", self.bot.halt_reason)

    def test_matched_fills_cooldown(self):
        bot = self.bot
        bot.on_tick()
        for oid in ("buy", "sell"):
            self.fill(oid, 1)
            bot._terminal(SimpleNamespace(order_id=oid))
        bot.on_tick()
        bot.on_tick()
        self.assertFalse(bot.legs)
        self.assertEqual(bot.model_net, D(-1))
