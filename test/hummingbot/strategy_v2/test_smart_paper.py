"""Compiled paper connectors running under a deterministic, network-free clock."""
import asyncio
import json
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import yaml

from hummingbot.connector.test_support.mock_paper_exchange import MockPaperExchange
from hummingbot.core.clock import Clock, ClockMode
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.data_type.trade_fee import TradeFeeSchema
from scripts.smart_arbitrage import SmartArbitrage, SmartArbitrageConfig


class SwitchableExchange(MockPaperExchange):
    connected = True

    @property
    def ready(self):
        return self.connected


class PaperCycles(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        doc = Path(__file__).resolve().parents[3] / "docs/smart-arbitrage.md"
        example = doc.read_text().split("```yaml")[1].split("```")[0]
        cfg = self.cfg = SmartArbitrageConfig(**yaml.safe_load(example))
        cfg.journal_path = folder.name + "/journal.db"
        cfg.profile_path = folder.name + "/profile.json"
        cfg.record_depth = True
        rule = dict(step="0.0000001", tick="0.01", min_base="0.00001", max_base="10",
                    min_quote="1", volume_30d_usd=0)
        Path(cfg.profile_path).write_text(json.dumps(dict(
            timestamp=1000, pair=cfg.pair, venues=dict.fromkeys(cfg.schedules, rule))))
        self.clock = Clock(ClockMode.BACKTEST, 1, 1000, 1100)
        schema = TradeFeeSchema(maker_percent_fee_decimal=D(".001"), taker_percent_fee_decimal=D(".001"))
        self.cs = {k: SwitchableExchange(schema) for k in cfg.schedules}
        for c in self.cs.values():
            c.new_empty_order_book(cfg.pair)
            c.set_balance("BTC", D(5))
            c.set_balance("USD", D(1000))
            self.clock.add_iterator(c)
        self.enterContext(patch("hummingbot.connector.markets_recorder.MarketsRecorder.get_instance"))
        self.enterContext(patch("hummingbot.client.hummingbot_application.HummingbotApplication.main_application")).return_value._mqtt = None
        self.bot = SmartArbitrage(self.cs, cfg)
        self.addCleanup(self.bot.audit.db.close)
        self.clock.add_iterator(self.bot)
        self.addAsyncCleanup(asyncio.sleep, 0)
        self.enterContext(self.clock)
        self.addAsyncCleanup(self.bot.on_stop)

    async def advance(self, start, end, cross=False):
        for i in range(start, end + 1):
            for j, (name, c) in enumerate(self.cs.items()):
                p = 100 + j * 5
                if cross and i == 5 and self.bot.route.maker == name:
                    p += -2 if self.bot.route.buy == name else 2
                c.get_order_book(self.cfg.pair).apply_snapshot(
                    [OrderBookRow(p - 1, 5, i)], [OrderBookRow(p, 5, i)], i)
            self.clock.backtest_til(1000 + i)
            await asyncio.sleep(0)
        self.assertFalse(self.bot.halt_reason, self.bot.halt_reason)

    def events(self, kind):
        return list(self.bot.audit.rows(kind, 1000, 1100))

    def check_closed(self):
        self.assertFalse(self.bot.legs)
        self.assertEqual(len(self.events("fill")), 2)
        (_, close), = self.events("close")
        self.assertEqual(D(close["delta"]), 0)
        self.assertEqual(sum(c.get_balance("BTC") for c in self.cs.values()), 10)
        self.assertAlmostEqual(D(close["realised"]), sum(c.get_balance("USD") for c in self.cs.values()) - 2000)

    async def test_scan(self):
        self.cfg.profile_path = ""
        await self.advance(1, 10)
        self.assertGreater(len(self.events("book")), 5)
        self.assertTrue(self.events("estimate"))
        self.assertFalse(self.events("intent"))

    async def test_paired(self):
        self.cfg.mode = "paired"
        await self.advance(1, 7)
        self.assertEqual(sum(len(c.queued_orders) for c in self.cs.values()), 2)
        self.assertFalse(self.events("fill"))
        await self.advance(8, 9)
        self.check_closed()
        # The native paper budget checker debits the sell fee only for this schema.
        self.assertAlmostEqual(D(self.events("settlement")[0][1]["quote_fee"]), D(".26"))
        self.assertAlmostEqual(D(self.events("close")[0][1]["realised"]), D("9.74"))

    async def test_maker_hedge(self):
        self.cfg.mode = "xemm"
        await self.advance(1, 11, cross=True)
        self.check_closed()

    async def test_cancel(self):
        self.cfg.mode = "xemm"
        await self.advance(1, 4)
        self.assertEqual(sum(len(c.limit_orders) for c in self.cs.values()), 1)
        await self.advance(5, 15)
        self.assertFalse(self.events("fill"))
        self.assertFalse(self.bot.legs)
        self.assertFalse(any(c.limit_orders for c in self.cs.values()))

    async def test_restart(self):
        self.cfg.mode = "paired"
        await self.advance(1, 4)
        second = SmartArbitrage(self.cs, self.cfg)
        self.addCleanup(second.audit.db.close)
        self.addAsyncCleanup(second.on_stop)
        self.clock.add_iterator(second)
        self.clock.backtest_til(1006)
        self.assertIn("Reconcile", second.halt_reason)
        self.assertEqual(len(self.events("restart")[0][1]["outstanding"]), 2)
        self.assertFalse(second.legs)

    async def test_disconnect(self):
        self.cfg.mode = "xemm"
        await self.advance(1, 4)
        self.cs[self.bot.route.maker].connected = False
        self.clock.backtest_til(1005)
        self.assertIn("disconnected", self.bot.halt_reason)
        self.assertFalse(any(c.limit_orders for c in self.cs.values()))
        self.assertTrue(self.bot.audit.state("pending"))
        self.assertEqual(len(self.events("intent")), 1)
