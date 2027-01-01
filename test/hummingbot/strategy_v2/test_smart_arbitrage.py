import copy
import json
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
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
                       dict(controllers_config=["other.yml"]), dict(schedules={"live": [(0, 0, 0)], "b_paper_trade": [(0, 1, 1)]})):
            with self.assertRaises(ValueError):
                SmartArbitrageConfig(**kwargs)
        with self.assertRaises(ValueError):
            SmartArbitrage({k: object() for k in config.schedules}, config)

    def test_absolute_net_and_depth(self):
        cfg = SmartArbitrageConfig(slippage_bps=0, latency_bps=0, steps=10)
        a = Venue("a", ((D(99), D(1)),), ((D(100), D(1)), (D(110), D(2))), D(900), D(1), D(0), D(0))
        b = Venue("b", ((D(105), D(4)),), ((D(106), D(4)),), D(900), D(4), D(0), D(0))

        def quantize(_, q):
            return q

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
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = SmartArbitrageConfig(mode="paired", max_quote=100, journal_path=temp.name + "/test.db",
                                      profile_path=temp.name + "/venues.json")
        self.profile = dict(timestamp=0, pair=config.pair, venues={
            k: dict(step="0.0000001", tick="0.01", min_base="0.00001", max_base="10",
                    min_quote="1", volume_30d_usd=0) for k in config.schedules})
        Path(config.profile_path).write_text(json.dumps(self.profile))
        self.a, self.b = config.schedules
        self.books = {}
        connectors = {}
        for name, price in ((self.a, 100), (self.b, 105)):
            book = SimpleNamespace(snapshot_uid=1, last_diff_uid=0)
            book.bid_entries = lambda p=price: [SimpleNamespace(price=p - 1, amount=5)]
            book.ask_entries = lambda p=price: [SimpleNamespace(price=p, amount=5)]
            self.books[name] = book
            connectors[name] = SimpleNamespace(
                balances={"BTC": D(5), "USD": D(500)}, queued_orders=[], limit_orders=[],
                ready=True, get_order_book=lambda pair, b=book: b, get_available_balance=lambda _: D(500),
                quantize_order_amount=lambda pair, q: q, quantize_order_price=lambda pair, p: p,
                get_price=lambda pair, buying, p=price: D(p if buying else p - 1))
            connectors[name].get_balance = connectors[name].balances.__getitem__
        # Use a plain receiver so the tests need no Cython clock, scheduler or network.
        names = ("_init_audit", "_balances", "_check_start", "_refresh", "_begin", "_eligible", "_halt",
                 "_venue", "_quantize", "_submit", "_start", "_cancel_makers", "_manage", "_maker_valid",
                 "on_tick", "did_fill_order", "_terminal", "did_complete_buy_order", "format_status")
        cls = type("Receiver", (), {name: getattr(SmartArbitrage, name) for name in names})
        self.bot = cls()
        self.bot.__dict__.update(config=config, connectors=connectors, books={}, legs={}, route=None, ranked=[],
                                 halt_reason="", next_entry=0, current_timestamp=1, recovering=False,
                                 recovery_reserve=D(0), model_net=D(0), last_result="", logger=Mock(),
                                 buy=Mock(side_effect=["buy", "buy2"]), sell=Mock(side_effect=["sell", "sell2"]),
                                 cancel=Mock())
        self.bot._init_audit()
        self.addCleanup(self.bot.audit.db.close)
        self.bot.on_tick()
        self.assertFalse(self.bot.legs)
        for book in self.books.values():
            book.last_diff_uid = 1

    def fill(self, oid, amount, key="1"):
        leg = self.bot.legs[oid]
        if key and key not in leg.seen:
            balances = self.bot.connectors[leg.venue].balances
            signed = D(amount) if leg.buying else -D(amount)
            balances["BTC"] += signed
            balances["USD"] -= signed * 100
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

    def test_base_fee_uses_net_acquired_amount(self):
        bot = self.bot
        bot.on_tick()
        for oid in ("buy", "sell"):
            self.fill(oid, 1)
            bot._terminal(SimpleNamespace(order_id=oid))
        bot.connectors[self.a].balances["BTC"] -= D(".02")
        bot.on_tick()
        self.assertEqual(bot.legs["buy2"].quantity, D(".02"))
        self.fill("buy2", ".02")
        bot._terminal(SimpleNamespace(order_id="buy2"))
        bot.on_tick()
        self.assertEqual(bot.audit.daily_net(1), -2)
        self.assertEqual(bot.audit.volume(1, self.a), 102)
        self.assertFalse(bot.audit.state("pending"))
        prefix = self.bot.config.journal_path + "-report"
        bot.audit.export(prefix)
        self.assertIn("Realised -2", Path(prefix + ".html").read_text())
        self.assertIn("buy2", Path(prefix + ".csv").read_text())

    def test_loss_and_persistent_review(self):
        bot = self.bot
        bot.audit.record(0, "close", realised="-50", recovery_cost="0")
        bot.on_tick()
        self.assertIn("loss", bot.audit.state("halt"))
        bot.halt_reason = ""
        bot.on_tick()
        self.assertIn("loss", bot.halt_reason)
        self.assertEqual(bot.audit.daily_net(86400), 0)
        bot.audit.record(86400, "review", note="checked")
        self.assertFalse(bot.audit.state("halt"))
        bot.buy.assert_not_called()

    def test_profile_refresh_and_expiry(self):
        bot = self.bot
        self.profile["venues"][self.a]["volume_30d_usd"] = 15000
        self.profile["venues"][self.b]["min_quote"] = 200
        Path(bot.config.profile_path).write_text(json.dumps(self.profile))
        bot.current_timestamp = 62
        bot.on_tick()
        self.assertEqual(bot.volumes[self.a], 15000)
        self.assertFalse(bot.legs)
        bot.current_timestamp = 86401
        bot.on_tick()
        self.assertIn("Stale", bot.halt_reason)

    def test_gross_limit_and_switch(self):
        bot = self.bot
        bot.config.gross_limit = D(10)
        bot.on_tick()
        self.assertFalse(bot.legs)
        Path(bot.config.journal_path + ".stop").touch()
        bot.on_tick()
        self.assertIn("switch", bot.halt_reason)

    def test_disconnect_cancels(self):
        bot = self.bot
        bot.config.mode = "xemm"
        bot.on_tick()
        bot.connectors[self.b].ready = False
        bot.on_tick()
        bot.cancel.assert_called_once()
        self.assertIn("disconnected", bot.audit.state("halt"))
        self.assertTrue(bot.audit.state("pending"))

    def test_record_and_replay(self):
        from hummingbot.strategy_v2.arbitrage_replay import replay

        bot = self.bot
        bot.config.record_depth = True
        bot.config.mode = "scan"
        bot.on_tick()
        _, data = next(bot.audit.rows("book", 0, 1))
        bot.config.mode = "paired"
        thin = copy.deepcopy(data)
        thin["venues"][1]["bids"] = [["104", "0.4"]]
        result = replay([(1, data), (2, thin), (3, data)], bot.config)
        self.assertEqual(result["partials"], 1)
        self.assertEqual(result["closed"], 1)
        self.assertGreater(result["realised"], 0)
        result = replay([(1, data), (2, thin), (3, thin)], bot.config)
        self.assertEqual(result["state"], "unmatched inventory")
        self.assertEqual(result["realised"], 0)
        self.assertEqual(replay([(1, data), (12, data)], bot.config)["gaps"], 1)
        bot.config.mode = "xemm"
        cross = copy.deepcopy(data)
        cross["venues"][0]["asks"] = [["98", "1"]]
        cross["venues"][1]["bids"] = [["106", "1"]]
        rows = [(1, data), (2, cross), (3, data)]
        self.assertEqual(replay(rows, bot.config)["closed"], 0)
        self.assertEqual(replay(rows, bot.config, queue_fraction=D(".1"))["closed"], 1)

    def test_report_and_replay_commands(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch

        from hummingbot.strategy_v2 import arbitrage_journal, arbitrage_replay

        bot = self.bot
        bot.config.record_depth = True
        bot.config.mode = "scan"
        bot.on_tick()
        bot.current_timestamp = 2
        bot.on_tick()
        db = bot.config.journal_path
        cfg = db + ".yml"
        Path(cfg).write_text(bot.config.model_dump_json())
        stdout = StringIO()
        with patch("sys.argv", ["replay", cfg, "1970-01-01T00:00Z", "1970-01-02T00:00Z"]), redirect_stdout(stdout):
            arbitrage_replay.main()
        self.assertEqual(json.loads(stdout.getvalue())["samples"], 2)
        with patch("sys.argv", ["journal", db, "--export", db]):
            arbitrage_journal.main()
        self.assertTrue(Path(db + ".csv").is_file())
        with patch("sys.argv", ["journal", db, "--review", "reviewed balances"]):
            arbitrage_journal.main()
        with self.assertRaises(ValueError):
            bot.audit.bind("ETH-USD", bot.config.schedules)

    def test_skew_and_missing_rules(self):
        bot = self.bot
        bot.current_timestamp = 3
        bot.books[self.b] = ((1, 0), 1)
        self.books[self.b].last_diff_uid = 0
        bot.on_tick()
        self.assertFalse(bot.legs)
        bot.config.profile_path = ""
        bot.current_timestamp = 62
        bot.on_tick()
        self.assertIn("requires", bot.halt_reason)

    def test_six_month_synthetic_windows(self):
        """One synthetic three-second window per UTC day, never historical evidence."""
        from datetime import datetime, timezone

        from hummingbot.strategy_v2.arbitrage_replay import replay

        bot = self.bot
        bot.config.record_depth = True
        bot.config.mode = "scan"
        bot.on_tick()
        _, regular = next(bot.audit.rows("book", 0, 1))
        reverse = copy.deepcopy(regular)
        a, b = reverse["venues"]
        a["bids"], b["bids"] = b["bids"], a["bids"]
        a["asks"], b["asks"] = b["asks"], a["asks"]
        first = int(datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp())
        end = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())
        bot.config.mode = "paired"
        rows = ((day + tick, reverse if i % 2 else regular)
                for i, day in enumerate(range(first, end, 86400)) for tick in range(3))
        result = replay(rows, bot.config)
        self.assertEqual(result["samples"], 552)
        self.assertEqual(result["gaps"], 183)
        self.assertEqual(result["closed"], 184)
        self.assertEqual(result["residual"], 0)
        self.assertTrue(all(min(wallet) >= 0 for wallet in result["balances"].values()))
