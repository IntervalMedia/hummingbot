# Smart arbitrage for Hummingbot V2

The [script](../scripts/smart_arbitrage.py) uses the Hummingbot clock, spot paper connectors, order books, buy/sell/cancel methods and order callbacks. The [pricing module](../hummingbot/strategy_v2/smart_arbitrage.py) uses Decimal arithmetic. Existing controllers and executors are unchanged.

## Start in scan mode

Use the fork's compiled Hummingbot environment. In the client paper trade settings, include both `coinbase_advanced_trade` and `kraken` in `paper_trade_exchanges`. Add simulated USD and BTC balances to `paper_trade_account_balance`, for example 5000 USD and 0.05 BTC. The stock defaults omit Coinbase and USD. Verify that both paper connectors load and publish the selected pair before interpreting a blank list.

Save the following as `conf/scripts/conf_smart_arbitrage.yml`.

```yaml
script_file_name: smart_arbitrage.py
controllers_config: []
mode: scan
pair: BTC-USD
min_quote: 25
max_quote: 250
volume_30d_usd:
  coinbase_advanced_trade_paper_trade: 0
  kraken_paper_trade: 0
schedules:
  coinbase_advanced_trade_paper_trade: [[0, 40, 60], [10000, 25, 40], [50000, 15, 25]]
  kraken_paper_trade: [[0, 25, 40], [10000, 20, 35], [50000, 14, 24]]
```

Run `hbot start conf_smart_arbitrage.yml`, inspect `hbot status` and `hbot logs`, then run `hbot stop`. Stop before editing the YAML and restart to apply changes. Use only paper balances. The script checks the connector classes and rejects attached controllers.

| Mode | Behaviour |
| --- | --- |
| scan | Rank all routes without submitting orders. |
| paired | Send two paper market orders for the best eligible taker pair. |
| xemm | Rest a paper limit at the maker bid or ask. Hedge observed fills on subsequent ticks. |
| auto | Select the highest scoring paired or XEMM route. |

## Reading the estimates

Each fee row gives the minimum 30-day USD volume, maker bps and taker bps. These are illustrative inputs. Update the schedules and volume manually. Native paper accounting uses its own fees. The model reports signed quote cash flow from gross fill quantities at configured fees, less an emergency reserve. Open exposure, base-denominated fees and inventory valuation can make this differ from account P&L.

Two venues share one spot pair. Candidate sizes include depth boundaries, the affordable size and a 24-step grid. Both connectors must accept the same quantity. The quote cap applies to estimated entry cost before fees. Each route must clear the configured minimum after fees, latency and slippage allowances. XEMM scores multiply estimated net by an assumed fill probability of 0.35. This is a ranking heuristic. Maker pricing assumes a fill at the displayed best price with no queue model.

The strategy waits for a change in each book's update IDs. Its 2.5-second freshness check measures local observations. A quiet book can therefore be skipped. Paper limit orders have a crossing check but no exchange-enforced post-only guarantee. Hummingbot delays paper market orders by five seconds. The 15-second timeout stops new submissions on unknown outcomes. Neither setting represents live latency.

Only one cycle runs at a time. Pending market quantities count toward the hedge. Partial maker fills trigger cancellation of the remaining maker quantity. After terminal events, a mismatch permits one emergency market order and a separate 15 bps model reserve. Unresolved exposure halts the script. Inspect orders and balances before restarting. State is in memory and shutdown cannot guarantee pending market orders settle.

## Tests

In a built checkout run `python -m unittest test.hummingbot.strategy_v2.test_smart_arbitrage -v`. The tests use synthetic books and events. See [TODO.md](../TODO.md) for integration checks.
